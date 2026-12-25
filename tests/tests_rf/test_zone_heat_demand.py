"""Tests for multi-TRV zone heat demand aggregation (ramses-rf issue 1413).

A radiator zone's heat demand is the transformed maximum TRV pin
position.  The flattened single-field storage made the result depend on
whichever TRV reported last.
"""

from __future__ import annotations

import dataclasses
from unittest.mock import MagicMock

import pytest

from ramses_rf.const import SZ_HEAT_DEMAND, SZ_ZONE_INDEX
from ramses_rf.devices import Controller
from ramses_rf.devices.heat_thermostats import TrvActuator
from ramses_rf.pipeline.ingestion import StateProjector
from ramses_rf.systems.tcs import Evohome
from ramses_rf.systems.zones import Zone
from ramses_tx.address import Address
from ramses_tx.const import Code, Verb


def _make_mock_system(
    ctl_id: str = "01:068717",
) -> tuple[MagicMock, Evohome, Controller]:
    """Assemble a mock Gateway, Evohome TCS and controller."""
    gateway = MagicMock()
    gateway.config.known_list = {}
    gateway.config.block_list = {}
    gateway.config.max_zones = 16
    gateway.device_registry.system_by_id = {}
    gateway.device_registry.device_by_id = {}
    gateway.device_registry._cqrs_actuators = {}
    gateway.engine = gateway._engine
    gateway.engine.enforce_known_list = False
    gateway.engine.include_list = []
    gateway._engine._enforce_known_list = False
    gateway._engine._exclude = []
    gateway._engine._include = []

    controller = Controller(gateway, Address(ctl_id))
    tcs = Evohome(controller)
    controller.tcs = tcs
    tcs._max_zones = 16
    tcs.zone_by_index = {}
    tcs.child_by_id = {}
    tcs.childs = []
    gateway.tcs = tcs
    gateway.device_registry.system_by_id[controller.id] = tcs
    gateway.device_registry.device_by_id[controller.id] = controller
    gateway.device_registry.systems = [tcs]
    gateway.device_registry.devices = [controller]

    return gateway, tcs, controller


def _add_trv(
    gateway: MagicMock, tcs: Evohome, zone: Zone, trv_id: str
) -> TrvActuator:
    """Create a TRV device, register it and bind it as zone actuator."""
    trv = TrvActuator(gateway, Address(trv_id))
    trv.tcs = tcs
    gateway.device_registry.device_by_id[trv.id] = trv
    gateway.device_registry.devices.append(trv)
    zone.actuators.append(trv)
    zone.actuator_by_id[trv.id] = trv
    return trv


def _make_msg(
    code: Code, src: str, dst: str, verb: Verb = Verb.I_
) -> MagicMock:
    """Create a mock packet message."""
    msg = MagicMock()
    msg.code = code
    msg.verb = verb
    msg.src = Address(src)
    msg.dst = Address(dst)
    msg._has_array = False
    msg.dtm = None
    msg.timestamp = None
    return msg


@pytest.mark.asyncio
async def test_zone_heat_demand_is_max_not_last_writer() -> None:
    """Two TRVs in one zone: heat demand is max, not last-writer-wins.

    Frame order is deliberate: the HIGH report first, the LOW report
    second.  Last-writer-wins returns LOW; correct aggregation returns
    HIGH.  Mirrors the reporter's zone 0B (three divergent TRVs).
    """
    gateway, tcs, controller = _make_mock_system()
    zone = Zone(tcs, "0B")
    tcs.zone_by_index["0B"] = zone
    _add_trv(gateway, tcs, zone, "04:009582")
    _add_trv(gateway, tcs, zone, "04:177793")

    projector = StateProjector(gateway, MagicMock())

    msg_high = _make_msg(Code._3150, src="04:009582", dst="01:068717")
    msg_high.payload = {SZ_ZONE_INDEX: "0B", SZ_HEAT_DEMAND: 0.60}
    projector.process_message_state(msg_high)

    msg_low = _make_msg(Code._3150, src="04:177793", dst="01:068717")
    msg_low.payload = {SZ_ZONE_INDEX: "0B", SZ_HEAT_DEMAND: 0.10}
    projector.process_message_state(msg_low)

    assert await zone.heat_demand() == 0.23


@pytest.mark.asyncio
async def test_zone_heat_demand_single_trv_is_transformed() -> None:
    """Single-TRV zone: pin position transforms to displayed demand."""
    gateway, tcs, controller = _make_mock_system()
    zone = Zone(tcs, "07")
    tcs.zone_by_index["07"] = zone
    _add_trv(gateway, tcs, zone, "04:009576")

    projector = StateProjector(gateway, MagicMock())
    msg = _make_msg(Code._3150, src="04:009576", dst="01:068717")
    msg.payload = {SZ_ZONE_INDEX: "07", SZ_HEAT_DEMAND: 0.42}
    projector.process_message_state(msg)

    assert await zone.heat_demand() == 0.09


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("pin_position", "expected_demand"),
    [(0.30, 0.0), (0.31, 0.01), (0.54, 0.18)],
)
async def test_zone_heat_demand_uses_controller_demand_curve(
    pin_position: float, expected_demand: float
) -> None:
    """TRV pin position uses the controller's non-linear demand curve."""
    gateway, tcs, controller = _make_mock_system()
    zone = Zone(tcs, "07")
    tcs.zone_by_index["07"] = zone
    _add_trv(gateway, tcs, zone, "04:009576")

    projector = StateProjector(gateway, MagicMock())
    msg = _make_msg(Code._3150, src="04:009576", dst="01:068717")
    msg.payload = {SZ_ZONE_INDEX: "07", SZ_HEAT_DEMAND: pin_position}
    projector.process_message_state(msg)

    assert await zone.heat_demand() == expected_demand


@pytest.mark.asyncio
async def test_zone_heat_demand_covers_actuator_not_in_registry() -> None:
    """A frame from a TRV missing from actuators still counts.

    The flattened zone-level value is always the freshest report of some
    actuator; including it as a candidate keeps the max correct while
    the actuator registry is incomplete.
    """
    gateway, tcs, controller = _make_mock_system()
    zone = Zone(tcs, "00")
    tcs.zone_by_index["00"] = zone
    _add_trv(gateway, tcs, zone, "04:088989")
    # 04:088729 is bound to the zone in reality but not in our registry

    projector = StateProjector(gateway, MagicMock())

    msg_reg = _make_msg(Code._3150, src="04:088989", dst="01:068717")
    msg_reg.payload = {SZ_ZONE_INDEX: "00", SZ_HEAT_DEMAND: 0.20}
    projector.process_message_state(msg_reg)

    msg_unreg = _make_msg(Code._3150, src="04:088729", dst="01:068717")
    msg_unreg.payload = {SZ_ZONE_INDEX: "00", SZ_HEAT_DEMAND: 0.50}
    projector.process_message_state(msg_unreg)

    assert await zone.heat_demand() == 0.15


@pytest.mark.asyncio
async def test_zone_heat_demand_relay_fallback_preserved() -> None:
    """No 3150 at all: relay demand fallback (issue 1395) still applies."""
    gateway, tcs, controller = _make_mock_system()
    zone = Zone(tcs, "00")
    tcs.zone_by_index["00"] = zone

    zone.demand_state = dataclasses.replace(
        zone.demand_state, relay_demand=0.35
    )

    assert await zone.heat_demand() == 0.35


@pytest.mark.asyncio
async def test_zone_heat_demand_none_when_no_evidence() -> None:
    """No 3150 and no 0008: still None — the unknown distinction survives."""
    gateway, tcs, controller = _make_mock_system()
    zone = Zone(tcs, "00")
    tcs.zone_by_index["00"] = zone

    assert await zone.heat_demand() is None
