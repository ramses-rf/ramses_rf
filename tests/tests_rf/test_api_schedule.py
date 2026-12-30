#!/usr/bin/env python3
"""RAMSES RF - Check get/set of zone/DHW schedules."""

import asyncio
from typing import Any

import pytest

from ramses_rf import Gateway
from ramses_rf.gateway import GatewayConfig
from ramses_rf.schemas import load_schema
from ramses_rf.systems import Evohome, Zone
from ramses_rf.typing import WeeklySchedule
from ramses_tx.address import HGI_DEVICE_ID, Address
from ramses_tx.protocol import PortProtocol
from ramses_tx.typing import DeviceIdT

from .virtual_rf import VirtualRf

TST_ID_ = Address("18:123456").id  # the id of the test HGI80-compatible device
TRV_ID = Address("04:111111").id  # the version is asked as this TRV


# ### FIXTURES #########################################################################

pytestmark = pytest.mark.asyncio()


@pytest.fixture()
def gwy_config() -> dict[str, Any]:
    return {
        "config": GatewayConfig(
            disable_discovery=True,
        ),
        "disable_qos": False,  # QoS is required for this test
        "enforce_known_list": False,
        "known_list": {
            HGI_DEVICE_ID: {}
        },  # req'd to thwart foreign HGI blacklisting
    }


@pytest.fixture()
def gwy_dev_id() -> DeviceIdT:
    return TST_ID_


#######################################################################################


def _load_tcs(gwy: Gateway, ctl_id: DeviceIdT, index: str) -> Evohome:
    """Load a controller with one zone, that has a TRV."""

    load_schema(
        gwy,
        main_tcs=ctl_id,
        **{ctl_id: {"zones": {index: {"actuators": [TRV_ID]}}}},
    )

    tcs: Evohome | None = gwy.tcs
    assert isinstance(tcs, Evohome)  # mypy
    return tcs


@pytest.mark.xdist_group(name="virt_serial")
async def _test_get_schedule(
    gwy: Gateway, ctl_id: DeviceIdT, index: str
) -> None:
    """Test obtaining the version and schedule."""

    assert gwy._engine._loop is asyncio.get_running_loop()  # scope BUG is here
    assert isinstance(gwy._engine._protocol, PortProtocol)  # mypy
    assert (
        gwy._engine._protocol._disable_qos is False
    )  # QoS is required for this test

    tcs = _load_tcs(gwy, ctl_id, index)

    global_ver, did_io = await tcs._schedule_version()
    assert isinstance(global_ver, int) and did_io

    zon: Zone = tcs.get_htg_zone(index)
    schedule: WeeklySchedule | None = await zon.get_schedule()

    assert schedule is not None
    assert len(schedule) == 7  # days of week


#######################################################################################

# 2021-10-24T15:26:06.084723 023 RQ --- 18:013393 01:145038 --:------ 0404 007 01200008000100
# 2021-10-24T15:26:06.144750 046 RP --- 01:145038 18:013393 --:------ 0404 048 0120000829010368816DCCB10D80300C0551DB710C03515052310303300B73320A440111E0527D9D9C2722A252DF768E
# 2021-10-24T15:26:06.303681 023 RQ --- 18:013393 01:145038 --:------ 0404 007 01200008000203
# 2021-10-24T15:26:06.347579 046 RP --- 01:145038 18:013393 --:------ 0404 048 01200008290203A1AFFB6EFB39FAEEDD46FFDFCD59648AA729780A9E82A7E01978069E8167E025F0127809BC049E83E7
# 2021-10-24T15:26:06.381601 023 RQ --- 18:013393 01:145038 --:------ 0404 007 01200008000303
# 2021-10-24T15:26:06.417568 045 RP --- 01:145038 18:013393 --:------ 0404 038 012000081F0303E039780E5EBEFEB677A52DF66F5FAFB4F5E30578015E80178D77006F8713D1


TEST_SUITE = {
    r"RQ.* 04:111111 01:.* 0006 001 00": "RP --- 01:145038 04:111111 --:------ 0006 004 00050135",
    r"RQ.* 04:111111 01:.* 0006 001 01": "RP --- 01:145038 04:111111 --:------ 0006 004 01050135",
    r"RQ.* 18:.* 01:.* 0404 007 01200008000100": "RP --- 01:145038 18:013393 --:------ 0404 048 0120000829010368816DCCB10D80300C0551DB710C03515052310303300B73320A440111E0527D9D9C2722A252DF768E",
    r"RQ.* 18:.* 01:.* 0404 007 01200008000203": "RP --- 01:145038 18:013393 --:------ 0404 048 01200008290203A1AFFB6EFB39FAEEDD46FFDFCD59648AA729780A9E82A7E01978069E8167E025F0127809BC049E83E7",
    r"RQ.* 18:.* 01:.* 0404 007 01200008000303": "RP --- 01:145038 18:013393 --:------ 0404 038 012000081F0303E039780E5EBEFEB677A52DF66F5FAFB4F5E30578015E80178D77006F8713D1",
}


async def test_get_schedule_fake(fake_evofw3: Gateway) -> None:
    """Test obtaining the schedule from a faked controller via Virtual RF."""

    assert fake_evofw3._engine._transport  # mypy

    # Prime the virtual RF with the expected replies...
    rf: VirtualRf = fake_evofw3._engine._transport.get_extra_info("virtual_rf")
    for k, v in TEST_SUITE.items():
        rf.add_reply_for_cmd(k, v)

    await _test_get_schedule(fake_evofw3, "01:145038", "01")


async def test_get_schedule_force_io_refetches_all_fragments(
    fake_evofw3: Gateway,
) -> None:
    """Verify force_io re-fetches every fragment through the full stack."""

    assert fake_evofw3._engine._transport  # mypy

    rf: VirtualRf = fake_evofw3._engine._transport.get_extra_info("virtual_rf")
    for k, v in TEST_SUITE.items():
        rf.add_reply_for_cmd(k, v)

    await _test_get_schedule(fake_evofw3, "01:145038", "01")

    tcs: Evohome | None = fake_evofw3.tcs
    assert isinstance(tcs, Evohome)  # mypy
    zon: Zone = tcs.get_htg_zone("01")

    rf._log.clear()
    schedule = await zon.get_schedule(force_io=True)

    fragment_requests = [
        data
        for _, direction, data in rf._log
        if direction == "SENT" and b" 0404 007 " in data
    ]
    version_requests = [
        data
        for _, direction, data in rf._log
        if direction == "SENT" and b" 0006 001 " in data
    ]
    assert schedule is not None
    assert len(fragment_requests) == 3
    assert len(version_requests) == 2


@pytest.mark.xdist_group(name="real_serial")
async def _test_get_schedule_mqtt(mqtt_evofw3: Gateway) -> None:
    """Test obtaining the schedule from a real controller via MQTT."""

    await _test_get_schedule(mqtt_evofw3, "01:145038", "01")


@pytest.mark.xdist_group(name="real_serial")
async def _test_get_schedule_real(real_evofw3: Gateway) -> None:
    """Test obtaining the schedule from a real controller via RF."""

    await _test_get_schedule(real_evofw3, "01:145038", "01")


# #####################################################################################
# Write-path tests: the controller's final ack carries a write verdict in the byte
# parsed as total_frags — 0x00 accept, non-zero (e.g. 0xFF) reject.
# See https://github.com/ramses-rf/ramses_cc/issues/1427
# #####################################################################################

# A minimal one-fragment zone 01 schedule; the compressed blob is deterministic
WRITE_SUITE = {
    r"RQ.* 04:111111 01:.* 0006 001 00": "RP --- 01:145038 04:111111 --:------ 0006 004 00050135",
    r"RQ.* 04:111111 01:.* 0006 001 01": "RP --- 01:145038 04:111111 --:------ 0006 004 01050135",
}
VERDICT_ACCEPT = " I --- 01:145038 18:013393 --:------ 0404 007 01200008160100"
VERDICT_REJECT = " I --- 01:145038 18:013393 --:------ 0404 007 012000081601FF"

WRITE_SCHEDULE: WeeklySchedule = [
    {
        "day_of_week": 0,
        "switchpoints": [{"time_of_day": "06:30", "heat_setpoint": 21.0}],
    }
]


async def _test_set_schedule(
    gwy: Gateway, ctl_id: DeviceIdT, index: str, verdict: str
) -> WeeklySchedule | None:
    """Prime the virtual RF and write a schedule through the full stack."""

    rf: VirtualRf = gwy._engine._transport.get_extra_info("virtual_rf")  # type: ignore[union-attr]
    for k, v in WRITE_SUITE.items():
        rf.add_reply_for_cmd(k, v)
    rf.add_reply_for_cmd(r" W --- 18:.* 01:.* 0404 .*", verdict)

    tcs = _load_tcs(gwy, ctl_id, index)

    zon: Zone = tcs.get_htg_zone(index)
    return await zon.set_schedule(WRITE_SCHEDULE)


async def test_set_schedule_accepted(fake_evofw3: Gateway) -> None:
    """A 00-verdict final ack means the write was stored by the controller."""

    result = await _test_set_schedule(
        fake_evofw3, "01:145038", "01", VERDICT_ACCEPT
    )
    assert result is not None
    assert len(result) == 1  # days of week in the written schedule


async def test_set_schedule_rejected(fake_evofw3: Gateway) -> None:
    """A non-00 verdict final ack must surface as a write failure."""

    from ramses_rf import exceptions as exc

    with pytest.raises(exc.ScheduleFlowError, match="rejected"):
        await _test_set_schedule(
            fake_evofw3, "01:145038", "01", VERDICT_REJECT
        )
