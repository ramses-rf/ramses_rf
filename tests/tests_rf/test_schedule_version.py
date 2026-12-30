#!/usr/bin/env python3
"""RAMSES RF - Test obtaining the schedule version of a zone (0006).

Some controllers only answer an RQ|0006 of a device that is bound to
them, and then with a version for one zone, whereas they do answer an
RQ|0404 of the gateway.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Callable
from datetime import datetime as dt, timedelta as td
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from ramses_rf import Gateway, exceptions as exc
from ramses_rf.const import SZ_SCHEDULE, SZ_ZONE_INDEX
from ramses_rf.gateway import GatewayConfig
from ramses_rf.schemas import load_schema
from ramses_rf.systems import Evohome
from ramses_rf.systems.schedule import Schedule, full_schedule_to_fragments
from ramses_rf.typing import SwitchPointZon, WeeklySchedule
from ramses_tx import I_, RP, W_, Code, Packet
from ramses_tx.dtos import CommandDTO
from ramses_tx.exceptions import ProtocolSendFailed

CTL = "01:145038"
HGI = "18:000730"
TRV_0 = "04:000010"  # zone 00
TRV_1 = "04:000011"  # zone 01
NO_VERSION = 0

pytestmark = pytest.mark.asyncio()


def _week(setpoint: float) -> WeeklySchedule:
    """Return a schedule with one setpoint a day."""
    return [
        {
            "day_of_week": day,
            "switchpoints": [
                {"time_of_day": "06:30", "heat_setpoint": setpoint}
            ],
        }
        for day in range(7)
    ]


class FakeController:
    """A controller that answers the RQs that a gateway sends."""

    def __init__(self, gwy: Gateway) -> None:
        self.gwy = gwy
        self.sent: list[str] = []
        self.answers_to: tuple[str, ...] = ("04:",)  # an RQ|0006
        self.transport_active = True
        self.versions = {"00": 1, "01": 1, "02": 1}
        self.schedules = {idx: _week(18.0) for idx in self.versions}
        self.on_fragment: Callable[[], None] = lambda: None

    def change(self, idx: str, setpoint: float) -> None:
        """Change a schedule at the controller itself."""
        self.schedules[idx] = _week(setpoint)
        self.versions[idx] += 1

    def take(self) -> list[str]:
        """Return the frames sent since the previous call."""
        sent, self.sent = self.sent, []
        return sent

    async def send_dto(self, dto: CommandDTO, **kwargs: Any) -> Packet:
        """Take the place of Gateway._async_send_dto()."""
        if not self.transport_active:
            raise ProtocolSendFailed("Transport is not connected")

        self.sent.append(f"{dto.addr1} {dto.verb} {dto.code} {dto.payload}")
        frame = (
            f"000 {dto.verb} --- {dto.addr1} {dto.addr2} {dto.addr3}"
            f" {dto.code} {len(dto.payload) // 2:03d} {dto.payload}"
        )
        echo = Packet.from_port(dt.now(), frame, is_echo=True)
        await self.gwy._msg_handler(echo.to_dto())

        if reply := self._reply(dto):
            packet = Packet.from_port(
                dt.now(),
                f"045 {reply[0]} --- {CTL} {dto.addr1} --:------"
                f" {dto.code} {len(reply[1]) // 2:03d} {reply[1]}",
            )
            asyncio.get_running_loop().call_soon(
                lambda: asyncio.ensure_future(
                    self.gwy._msg_handler(packet.to_dto())
                )
            )
        return echo

    def _reply(self, dto: CommandDTO) -> tuple[str, str] | None:
        idx = dto.payload[:2]
        if dto.code == Code._0006:
            if not dto.addr1.startswith(self.answers_to):
                return None
            return RP, f"{idx}05{self.versions[idx]:04X}"

        assert dto.code == Code._0404
        if dto.verb == W_:
            return (
                I_,
                f"{idx}200008{dto.payload[8:10]}{dto.payload[10:12]}00",
            )

        self.on_fragment()
        frags = full_schedule_to_fragments(
            {SZ_ZONE_INDEX: idx, SZ_SCHEDULE: self.schedules[idx]}
        )
        num = int(dto.payload[10:12], 16)
        frag = frags[num - 1]
        return RP, (
            f"{idx}200008{len(frag) // 2:02X}{num:02X}{len(frags):02X}{frag}"
        )


@pytest.fixture()
async def ctl(
    monkeypatch: pytest.MonkeyPatch,
) -> AsyncGenerator[FakeController]:
    """Return a controller of three zones; zone 02 has no TRV."""
    gwy = Gateway("/dev/null", config=GatewayConfig(disable_discovery=True))
    controller = FakeController(gwy)
    monkeypatch.setattr(gwy, "_async_send_dto", controller.send_dto)
    gwy.conversation_manager._send_func = controller.send_dto  # retries
    gwy.conversation_manager.default_timeout = 0.02  # per attempt

    load_schema(
        gwy,
        main_tcs=CTL,
        **{
            CTL: {
                "zones": {
                    "00": {"actuators": [TRV_0]},
                    "01": {"sensor": TRV_1, "actuators": [TRV_1]},
                    "02": {"actuators": ["13:000012"]},
                },
                "stored_hotwater": {"sensor": "07:000020"},
            }
        },
    )
    yield controller
    await gwy.stop()


def _tcs(ctl: FakeController) -> Evohome:
    tcs = ctl.gwy.tcs
    assert isinstance(tcs, Evohome)
    return tcs


def _expire(tcs: Evohome) -> None:
    """Make the last answer of the controller older than 3 minutes."""
    assert tcs._msg_0006 is not None
    tcs._msg_0006.dtm -= td(minutes=3)


def _versions(sent: list[str]) -> list[str]:
    return [f for f in sent if f" {Code._0006} " in f]


def _setpoint(schedule: WeeklySchedule | None) -> float:
    assert schedule is not None and len(schedule) == 7
    return cast(SwitchPointZon, schedule[0]["switchpoints"][0])[
        "heat_setpoint"
    ]


async def test_version_is_asked_as_the_trv_of_the_zone(
    ctl: FakeController,
) -> None:
    """The gateway only asks for the schedule itself."""
    schedule = await _tcs(ctl).get_htg_zone("01").get_schedule()

    sent = ctl.take()
    assert _setpoint(schedule) == 18.0
    assert _versions(sent) == [f"{TRV_1} RQ 0006 01"]
    assert all(f.startswith(HGI) for f in sent if " 0404 " in f)


@pytest.mark.parametrize("idx", ["00", "01", "07"])
async def test_version_packets_of_a_zone_are_valid(
    ctl: FakeController, caplog: pytest.LogCaptureFixture, idx: str
) -> None:
    """Neither the RQ of a TRV nor the RP to it is rejected."""
    for frame in (
        f"045 RQ --- {TRV_0} {CTL} --:------ 0006 001 {idx}",
        f"045 RP --- {CTL} {TRV_0} --:------ 0006 004 {idx}050001",
    ):
        await ctl.gwy._msg_handler(Packet.from_port(dt.now(), frame).to_dto())

    assert "PacketInvalid" not in caplog.text
    assert "expecting no index" not in caplog.text


@pytest.mark.parametrize("force_io", [False, True])
async def test_zone_without_a_trv_is_not_read(
    ctl: FakeController, force_io: bool
) -> None:
    """Nothing is sent, not even as the TRV of another zone."""
    zone = _tcs(ctl).get_htg_zone("02")

    with pytest.raises(exc.ScheduleError, match="no TRV"):
        await zone.get_schedule(force_io=force_io)

    assert ctl.take() == []


async def test_write_to_a_zone_without_a_trv(ctl: FakeController) -> None:
    """The new version is asked as the TRV of another zone."""
    zone = _tcs(ctl).get_htg_zone("02")

    assert _setpoint(await zone.set_schedule(_week(20.0))) == 20.0
    assert _versions(ctl.take()) == [f"{TRV_0} RQ 0006 02"]


async def test_refresh_skips_a_zone_without_a_trv(ctl: FakeController) -> None:
    """The other zones are still read."""
    tcs = _tcs(ctl)
    read = []
    for zone in tcs.zones:
        zone.get_schedule = AsyncMock(  # type: ignore[method-assign]
            side_effect=lambda idx=zone.index, **_: read.append(idx)
        )

    tcs._refresh_schedules()
    await asyncio.sleep(0)

    assert read == ["00", "01"]


async def test_trv_without_an_answer_is_not_used_again(
    ctl: FakeController,
) -> None:
    """E.g. it is in the schema, but is no longer bound."""
    ctl.answers_to = (TRV_0,)
    tcs = _tcs(ctl)
    zone = tcs.get_htg_zone("01")
    await zone.get_schedule()
    ctl.take()
    _expire(tcs)

    schedule = await zone.get_schedule()

    assert _setpoint(schedule) == 18.0
    assert _versions(ctl.take()) == [f"{TRV_0} RQ 0006 01"]


async def test_every_source_is_tried_again_in_the_end(
    ctl: FakeController,
) -> None:
    """A controller that was out of reach is not given up on."""
    ctl.answers_to = ("--",)
    zone = _tcs(ctl).get_htg_zone("01")
    for _ in range(2):
        await zone.get_schedule()
    ctl.answers_to = ("04:",)
    ctl.take()

    await zone.get_schedule()

    assert _versions(ctl.take()) == [f"{TRV_1} RQ 0006 01"]


async def test_gateway_is_never_asked_for_the_version(
    ctl: FakeController,
) -> None:
    """The version is only asked as a TRV, never as the gateway."""
    ctl.answers_to = ("18:",)
    tcs = _tcs(ctl)

    for idx in ("00", "01"):
        schedule = await tcs.get_htg_zone(idx).get_schedule()
        assert _setpoint(schedule) == 18.0

    assert not [v for v in _versions(ctl.take()) if v.startswith(HGI)]


async def test_dhw_without_any_trv_is_still_read(
    ctl: FakeController, monkeypatch: pytest.MonkeyPatch
) -> None:
    """There is no TRV to ask as, so it is read without a version."""
    tcs = _tcs(ctl)
    assert tcs.dhw is not None
    monkeypatch.setattr(tcs, "zones", [tcs.get_htg_zone("02")])
    fetch = AsyncMock()
    monkeypatch.setattr(
        tcs.dhw._schedule, "_fetch_schedule_without_version", fetch
    )

    await tcs.dhw.get_schedule()

    fetch.assert_awaited_once()
    assert ctl.take() == []


async def test_change_by_someone_else_is_noticed(ctl: FakeController) -> None:
    """Only the zone with a new version is fetched again."""
    tcs = _tcs(ctl)
    zones = [tcs.get_htg_zone(idx) for idx in ("00", "01")]
    for zone in zones:
        await zone.get_schedule()
    ctl.change("01", 21.0)
    ctl.take()

    assert _setpoint(await zones[0].get_schedule()) == 18.0
    assert ctl.take() == [f"{TRV_0} RQ 0006 00"]

    assert _setpoint(await zones[1].get_schedule()) == 21.0
    sent = ctl.take()
    assert _versions(sent) == [f"{TRV_1} RQ 0006 01"]
    assert any(" 0404 " in f for f in sent)


async def test_answer_is_used_for_3_minutes(ctl: FakeController) -> None:
    """A change is noticed once the last answer is too old."""
    tcs = _tcs(ctl)
    zone = tcs.get_htg_zone("01")
    await zone.get_schedule()
    ctl.change("01", 21.0)
    ctl.take()

    assert _setpoint(await zone.get_schedule()) == 18.0
    assert ctl.take() == []

    _expire(tcs)
    assert _setpoint(await zone.get_schedule()) == 21.0


async def test_answer_is_not_used_for_another_zone(
    ctl: FakeController,
) -> None:
    """The version is asked per zone."""
    tcs = _tcs(ctl)
    ctl.versions["01"] = 7
    zones = [tcs.get_htg_zone(idx) for idx in ("00", "01")]

    versions = [(await tcs._schedule_version(zone=z))[0] for z in zones]

    assert versions == [1, 7]


async def test_lower_version_is_a_change_too(ctl: FakeController) -> None:
    """E.g. the controller was reset."""
    ctl.versions["01"] = 9
    zone = _tcs(ctl).get_htg_zone("01")
    await zone.get_schedule()

    ctl.versions["01"] = 0
    ctl.change("01", 21.0)
    _expire(_tcs(ctl))

    assert _setpoint(await zone.get_schedule()) == 21.0


async def test_change_during_a_forced_read_is_noticed(
    ctl: FakeController,
) -> None:
    """The version of the zone is asked again before publishing."""
    ctl.on_fragment = lambda: ctl.change("01", 21.0)

    with pytest.raises(exc.ScheduleFlowError, match="version changed"):
        await _tcs(ctl).get_htg_zone("01").get_schedule(force_io=True)


@pytest.mark.parametrize("force_io", [False, True])
async def test_no_version_at_all_still_reads_the_schedule(
    ctl: FakeController, force_io: bool
) -> None:
    """Without a version, the schedule is fetched at every call."""
    ctl.answers_to = ("--",)
    zone = _tcs(ctl).get_htg_zone("01")

    assert _setpoint(await zone.get_schedule(force_io=force_io)) == 18.0

    # few enough attempts to leave time for the schedule, 1 sec each
    assert len(_versions(ctl.take())) <= 8

    ctl.change("01", 21.0)
    assert _setpoint(await zone.get_schedule(force_io=force_io)) == 21.0


async def test_dhw_is_asked_as_a_trv_with_index_00(
    ctl: FakeController,
) -> None:
    """The DHW has no zone index, so 00 is used."""
    tcs = _tcs(ctl)

    await tcs._schedule_version(zone=tcs.dhw)

    assert _versions(ctl.take()) == [f"{TRV_0} RQ 0006 00"]


async def test_accepted_write_does_not_need_a_version(
    ctl: FakeController,
) -> None:
    """A schedule that was stored must not be reported as failed."""
    ctl.answers_to = ("--",)
    zone = _tcs(ctl).get_htg_zone("01")

    assert _setpoint(await zone.set_schedule(_week(20.0))) == 20.0
    assert zone._schedule._schedule_version == NO_VERSION


async def test_write_uses_the_version_of_the_zone(ctl: FakeController) -> None:
    """The new version is that of the zone that was written."""
    zone = _tcs(ctl).get_htg_zone("01")
    ctl.versions["01"] = 7

    await zone.set_schedule(_week(20.0))

    assert isinstance(zone._schedule, Schedule)
    assert zone._schedule._schedule_version == 7


async def test_inactive_transport_does_not_try_a_trv(
    ctl: FakeController,
) -> None:
    """Only a missing reply is a reason to ask as another device."""
    ctl.transport_active = False
    zone = _tcs(ctl).get_htg_zone("01")

    assert await zone.get_schedule() is None
    with pytest.raises(ProtocolSendFailed, match="not connected"):
        await zone.get_schedule(force_io=True)

    assert _tcs(ctl)._unanswered_0006 == set()


async def test_asking_as_a_trv_is_not_a_sign_of_life(
    ctl: FakeController,
) -> None:
    """Our own RQ must not make a silent TRV look alive."""
    await _tcs(ctl).get_htg_zone("01").get_schedule()
    trv = ctl.gwy.device_registry.device_by_id[cast(Any, TRV_1)]
    assert f"{TRV_1} RQ 0006 01" in ctl.take()
    assert trv._last_msg_dtm is None
    assert ctl.gwy.rssi_tracker.last_seen(cast(Any, TRV_1)) is None

    packet = Packet.from_port(
        dt.now(), f"045  I --- {TRV_1} --:------ {CTL} 3150 002 0100"
    )
    await ctl.gwy._msg_handler(packet.to_dto())

    assert trv._last_msg_dtm is not None
