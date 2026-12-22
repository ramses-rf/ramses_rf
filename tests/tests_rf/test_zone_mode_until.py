"""Tests for zone-mode ``until`` expiry lifecycle (ramses-rf issue 1419).

A ``2349`` zone-mode payload that asserts a mode whose semantics exclude
a datetime expiry (follow/permanent/advanced/countdown) and carries no
``until`` must clear any previously stored expiry.  Otherwise a stale
``until`` survives mode transitions — e.g. a temporary override followed
by an early return-to-schedule leaves the old expiry in HA attributes
forever.
"""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ramses_rf.const import SZ_MODE, SZ_SETPOINT, SZ_UNTIL, SZ_ZONE_INDEX

# --- test harness (mirrors test_zone_heat_demand scaffolding; dedupe on merge)
from ramses_rf.devices import Controller
from ramses_rf.models import ZoneState
from ramses_rf.pipeline.ingestion import StateProjector
from ramses_rf.state_projector import _update_zone_state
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


def _make_msg(
    code: Code, src: str, dst: str, verb: Verb | None = None
) -> MagicMock:
    """Create a mock packet message."""
    msg = MagicMock()
    msg.code = code
    msg.verb = verb or Verb.I_
    msg.src = Address(src)
    msg.dst = Address(dst)
    msg._has_array = False
    msg.dtm = None
    msg.timestamp = None
    return msg


UNTIL_STR = "2026-01-01T12:05:00"


def _zone_with_temporary_override(idx: str = "01") -> SimpleNamespace:
    """A zone stand-in holding an active timed override (reproducer style)."""
    zone = SimpleNamespace(id=f"synthetic-{idx}")
    zone.zone_state = ZoneState(
        mode="temporary_override", setpoint=21.5, until=UNTIL_STR
    )
    zone.apply_state_update = lambda event: setattr(
        zone, "zone_state", event.state
    )
    return zone


def _apply(
    zone: SimpleNamespace, payload: dict, code: Code = Code._2349
) -> None:
    """Run one payload through the state_projector reducer copy."""
    _update_zone_state(zone, payload, SimpleNamespace(code=code, dtm=None))


# ---------------------------------------------------------------------------
# state_projector._update_zone_state (dispatcher copy)
# ---------------------------------------------------------------------------


def test_projector_follow_schedule_clears_until() -> None:
    """The reported defect: 7-byte follow_schedule must clear the expiry."""
    zone = _zone_with_temporary_override()
    _apply(zone, {SZ_MODE: "follow_schedule", SZ_SETPOINT: 21.0})
    assert zone.zone_state.mode == "follow_schedule"
    assert zone.zone_state.setpoint == 21.0
    assert zone.zone_state.until is None


def test_projector_permanent_override_clears_until() -> None:
    """Permanent override has no expiry either — same dead-metadata case."""
    zone = _zone_with_temporary_override()
    _apply(zone, {SZ_MODE: "permanent_override", SZ_SETPOINT: 5.0})
    assert zone.zone_state.until is None


def test_projector_advanced_and_countdown_clear_until() -> None:
    """Advanced/countdown carry no datetime expiry; a stale one is wrong."""
    for mode in ("advanced_override", "countdown_override"):
        zone = _zone_with_temporary_override()
        _apply(zone, {SZ_MODE: mode, SZ_SETPOINT: 21.0})
        assert zone.zone_state.until is None, mode


def test_projector_explicit_until_preserved() -> None:
    """A 13-byte temporary override carrying its expiry sets it normally."""
    zone = _zone_with_temporary_override()
    new_until = "2026-06-01T18:30:00"
    _apply(
        zone,
        {
            SZ_MODE: "temporary_override",
            SZ_SETPOINT: 22.0,
            SZ_UNTIL: new_until,
        },
    )
    assert zone.zone_state.mode == "temporary_override"
    assert zone.zone_state.until == new_until


def test_projector_setpoint_only_preserves_until() -> None:
    """2309 setpoint broadcasts during an override must not clear expiry."""
    zone = _zone_with_temporary_override()
    _apply(zone, {SZ_SETPOINT: 19.5}, code=Code._2309)
    assert zone.zone_state.until == UNTIL_STR
    assert zone.zone_state.mode == "temporary_override"


def test_projector_temporary_mode_without_until_keeps_state() -> None:
    """Malformed/short temporary_override without until: merge semantics
    unchanged — no invented clearing for the one mode that owns until."""
    zone = _zone_with_temporary_override()
    _apply(zone, {SZ_MODE: "temporary_override", SZ_SETPOINT: 21.0})
    assert zone.zone_state.until == UNTIL_STR


# ---------------------------------------------------------------------------
# pipeline.ingestion._update_zone_state (CQRS copy, via StateProjector)
# ---------------------------------------------------------------------------


def _ingest_zone_system() -> tuple[MagicMock, Zone, StateProjector]:
    """A live Zone wired to a StateProjector for end-to-end ingestion."""
    gateway, tcs, _ctl = _make_mock_system()
    zone = Zone(tcs, "01")
    tcs.zone_by_index["01"] = zone
    projector = StateProjector(gateway, MagicMock())
    return gateway, zone, projector


def _send_2349(
    projector: StateProjector, zone_idx: str, payload: dict
) -> None:
    msg = _make_msg(Code._2349, src="01:068717", dst="01:068717")
    msg.payload = {SZ_ZONE_INDEX: zone_idx, **payload}
    projector.process_message_state(msg)


@pytest.mark.asyncio
async def test_ingestion_follow_schedule_clears_until() -> None:
    """End-to-end through the CQRS pipeline: the expiry must not survive."""
    _, zone, projector = _ingest_zone_system()

    _send_2349(
        projector,
        "01",
        {
            SZ_MODE: "temporary_override",
            SZ_SETPOINT: 21.5,
            SZ_UNTIL: UNTIL_STR,
        },
    )
    state = await zone.mode()
    assert state is not None and state["until"] == UNTIL_STR

    _send_2349(
        projector, "01", {SZ_MODE: "follow_schedule", SZ_SETPOINT: 21.0}
    )
    state = await zone.mode()
    assert state is not None
    assert state["mode"] == "follow_schedule"
    assert state["until"] is None


@pytest.mark.asyncio
async def test_ingestion_setpoint_only_preserves_until() -> None:
    """Control: a mid-override 2309 setpoint update keeps the expiry."""
    _, zone, projector = _ingest_zone_system()

    _send_2349(
        projector,
        "01",
        {
            SZ_MODE: "temporary_override",
            SZ_SETPOINT: 21.5,
            SZ_UNTIL: UNTIL_STR,
        },
    )

    msg = _make_msg(Code._2309, src="01:068717", dst="01:068717")
    msg.payload = {SZ_ZONE_INDEX: "01", SZ_SETPOINT: 19.5}
    projector.process_message_state(msg)

    state = await zone.mode()
    assert state is not None and state["until"] == UNTIL_STR
