import asyncio
import contextlib
from datetime import UTC, datetime as dt, timedelta as td
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

from ramses_rf.config import GatewayConfig, strip_and_map_traits
from ramses_rf.const import FC, FF, Code, DevType, Verb
from ramses_rf.devices.dev_base import BatteryState, DeviceBase
from ramses_rf.exceptions import RamsesException
from ramses_rf.gateway import Gateway
from ramses_rf.models import DeviceTraits
from ramses_rf.pipeline.polling import (
    DEFAULT_POLLING_SCHEDULES,
    INTERVAL_DAILY,
    INTERVAL_FAN_KEEP_ALIVE,
    INTERVAL_FAN_KEEP_ALIVE_RETRY,
    INTERVAL_STARTUP_2E04,
    INTERVAL_STARTUP_POLL,
    POLL_REPLY_TIMEOUT,
    PollingManager,
)
from ramses_rf.protocol.opentherm import (
    OPENTHERM_PARAMS_DATA_IDS,
    OPENTHERM_POLL_DATA_IDS,
    OPENTHERM_STATUS_DATA_IDS,
    encode_opentherm_payload,
)
from ramses_rf.schemas import SCH_GLOBAL_CONFIG
from ramses_rf.typing import DeviceIdT
from ramses_tx import CommandDTO


class MockDevice(DeviceBase):
    """Mock device subclass for unit testing PollingManager schedule resolution."""

    def __init__(
        self,
        gwy: Any,
        device_id: str,
        slug: str = "DEFAULT",
        traits: DeviceTraits | None = None,
    ) -> None:
        mock_addr = MagicMock()
        mock_addr.id = device_id
        mock_addr.type = device_id[:2]
        super().__init__(gwy, mock_addr, traits=traits)
        self._SLUG = slug


class MockBatteryDevice(BatteryState):
    """Mock battery-powered device subclass for unit testing."""

    def __init__(
        self,
        gwy: Any,
        device_id: str,
        traits: DeviceTraits | None = None,
    ) -> None:
        mock_addr = MagicMock()
        mock_addr.id = device_id
        mock_addr.type = device_id[:2]
        super().__init__(gwy, mock_addr, traits=traits)
        self._SLUG = "TRV"


@pytest.fixture
def mock_gateway() -> MagicMock:
    """Create a mock gateway instance with mock device registry and config."""
    gwy = MagicMock()
    gwy.config = GatewayConfig()
    gwy.device_registry.devices = []
    gwy._async_send_dto = AsyncMock()
    gwy.add_task = MagicMock()
    return gwy


def test_polling_manager_schedule_resolution_defaults(
    mock_gateway: MagicMock,
) -> None:
    # ARRANGE
    poller = PollingManager(mock_gateway, shadow_mode=True)

    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")
    bdr_dev = MockDevice(mock_gateway, "13:222222", slug="BDR")
    fan_dev = MockDevice(mock_gateway, "32:333333", slug="FAN")

    # ACT
    ctl_schedule = poller.resolve_schedule_for_device(ctl_dev)
    bdr_schedule = poller.resolve_schedule_for_device(bdr_dev)
    fan_schedule = poller.resolve_schedule_for_device(fan_dev)

    # ASSERT
    assert ctl_schedule == DEFAULT_POLLING_SCHEDULES["CTL"]
    assert bdr_schedule == DEFAULT_POLLING_SCHEDULES["BDR"]
    assert fan_schedule == DEFAULT_POLLING_SCHEDULES["FAN"]


def test_polling_manager_fan_keepalive_roles(
    mock_gateway: MagicMock,
) -> None:
    """FAN keep-alive swaps from 10E0 to 10D0 once support is confirmed.

    Until supports_10d0 is confirmed, the universally-answered 10E0 keeps
    the device alive at keep-alive rate and 10D0 only re-probes daily.
    Once confirmed, 10D0 replies carry liveness + filter data, so 10E0
    drops back to daily (issue 1288).
    """
    poller = PollingManager(mock_gateway, shadow_mode=True)

    unconfirmed_fan = MockDevice(mock_gateway, "32:333333", slug="FAN")
    schedule = poller.resolve_schedule_for_device(unconfirmed_fan)
    assert schedule[Code._10E0] == INTERVAL_FAN_KEEP_ALIVE
    assert schedule[Code._10D0] == INTERVAL_DAILY

    supported_fan = MockDevice(mock_gateway, "32:444444", slug="FAN")
    supported_fan.supports_10d0 = True  # set by 10D0 RP ingestion
    schedule = poller.resolve_schedule_for_device(supported_fan)
    assert schedule[Code._10E0] == INTERVAL_DAILY
    assert schedule[Code._10D0] == INTERVAL_FAN_KEEP_ALIVE


def test_polling_manager_fan_keepalive_user_override(
    mock_gateway: MagicMock,
) -> None:
    """An explicit polling_interval trait wins over the keep-alive roles."""
    traits = DeviceTraits(polling_interval={Code._10E0: 3600, Code._10D0: 300})
    fan_dev = MockDevice(mock_gateway, "32:555555", slug="FAN", traits=traits)
    fan_dev.supports_10d0 = True
    poller = PollingManager(mock_gateway, shadow_mode=True)

    schedule = poller.resolve_schedule_for_device(fan_dev)
    assert schedule[Code._10E0] == 3600
    assert schedule[Code._10D0] == 300


def test_polling_manager_interval_change_reschedules_next_due(
    mock_gateway: MagicMock,
) -> None:
    """A changed interval must recompute next_due, not wait for the old one.

    Without this, the 10E0/10D0 keep-alive swap (when supports_10d0 is
    confirmed) and user polling_interval overrides would only take
    effect at the previously-scheduled time — up to a day away
    (issue 1288).
    """
    poller = PollingManager(mock_gateway, shadow_mode=True)
    fan_dev = MockDevice(mock_gateway, "32:333333", slug="FAN")
    mock_gateway.device_registry.devices = [fan_dev]

    poller.update_device_tasks(fan_dev)
    dkey = ("32:333333", Code._10D0)
    task = poller._tasks[dkey]
    assert task.interval == INTERVAL_DAILY
    first_due = task.next_due
    # first due is the early startup poll (INTERVAL_STARTUP_POLL), not the
    # full daily interval (ramses-rf/ramses_cc#1335)
    assert first_due <= dt.now(UTC) + td(seconds=INTERVAL_STARTUP_POLL + 5)

    # supports_10d0 confirmed by an RP|10D0 → 10D0 becomes keep-alive
    fan_dev.supports_10d0 = True
    poller.update_device_tasks(fan_dev)

    assert task.interval == INTERVAL_FAN_KEEP_ALIVE
    # the new cadence is rescheduled from now — not left at the old due
    assert task.next_due >= dt.now(UTC) + td(
        seconds=INTERVAL_FAN_KEEP_ALIVE - 5
    )
    assert task.next_due <= dt.now(UTC) + td(
        seconds=INTERVAL_FAN_KEEP_ALIVE + 5
    )


def test_polling_manager_custom_trait_override(
    mock_gateway: MagicMock,
) -> None:
    # ARRANGE
    custom_traits = DeviceTraits(
        polling_interval={Code._1F41: 1800, Code._10E0: 43200}
    )
    ctl_dev = MockDevice(
        mock_gateway, "01:111111", slug="CTL", traits=custom_traits
    )
    poller = PollingManager(mock_gateway, shadow_mode=True)

    # ACT
    schedule = poller.resolve_schedule_for_device(ctl_dev)

    # ASSERT
    assert schedule[Code._1F41] == 1800
    assert schedule[Code._10E0] == 43200
    assert schedule[Code._313F] == DEFAULT_POLLING_SCHEDULES["CTL"][Code._313F]


@pytest.mark.parametrize("device_id", ["18:130140", "18:072981"])
def test_polling_manager_hgi_device_zero_polling(
    mock_gateway: MagicMock, device_id: str
) -> None:
    hgi = MockDevice(
        mock_gateway,
        device_id,
        slug=DevType.HGI,
        traits=DeviceTraits(polling_interval={Code._10E0: 60}),
    )
    poller = PollingManager(mock_gateway, shadow_mode=False)

    assert poller.resolve_schedule_for_device(hgi) == {}
    assert poller.update_device_tasks(hgi) == set()
    assert poller.get_scheduled_cmds() == []


def test_polling_manager_battery_device_zero_polling(
    mock_gateway: MagicMock,
) -> None:
    # ARRANGE
    battery_dev = MockBatteryDevice(mock_gateway, "04:222222")
    explicit_battery_dev = MockDevice(
        mock_gateway,
        "04:333333",
        slug="TRV",
        traits=DeviceTraits(is_battery=True),
    )
    poller = PollingManager(mock_gateway, shadow_mode=True)

    # ACT
    battery_schedule = poller.resolve_schedule_for_device(battery_dev)
    explicit_schedule = poller.resolve_schedule_for_device(
        explicit_battery_dev
    )

    # ASSERT
    # Battery devices sleep and do not listen to RF commands; schedule must be empty
    assert battery_schedule == {}
    assert explicit_schedule == {}


def test_polling_manager_faked_device_zero_polling(
    mock_gateway: MagicMock,
) -> None:
    """Faked devices are virtual and must never be polled.

    A faked REM (e.g. 37:999999 created via ramses_cc's add_faked_rem
    service) does not exist on the RF network.  Polling it with 10E0
    generates a 20s timeout and log spam (issue 1067).
    """
    # ARRANGE — a CTL that would normally get a 10E0 poll, but is faked
    faked_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")
    faked_dev._binding_manager = MagicMock()  # is_faked → True

    # A faked HVAC device with no explicit class (DeviceHvac, HVC slug)
    # — this is the scenario where a faked REM's class trait was lost
    # during schema migration, leaving it as a generic DeviceHvac.
    faked_hvc_dev = MockDevice(mock_gateway, "37:999999", slug="HVC")
    faked_hvc_dev._binding_manager = MagicMock()  # is_faked → True

    poller = PollingManager(mock_gateway, shadow_mode=False)

    # ACT
    faked_schedule = poller.resolve_schedule_for_device(faked_dev)
    faked_hvc_schedule = poller.resolve_schedule_for_device(faked_hvc_dev)

    # ASSERT — faked devices get zero polling regardless of their slug
    assert faked_schedule == {}
    assert faked_hvc_schedule == {}

    # No tasks should be created for faked devices
    assert poller.update_device_tasks(faked_dev) == set()
    assert poller.update_device_tasks(faked_hvc_dev) == set()


@pytest.mark.asyncio
async def test_polling_manager_shadow_execution_parity(
    mock_gateway: MagicMock,
) -> None:
    # ARRANGE
    poller = PollingManager(mock_gateway, shadow_mode=True)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")
    mock_gateway.device_registry.devices = [ctl_dev]

    poller.update_device_tasks(ctl_dev)

    # Fast-forward next_due to trigger due commands
    past = dt.now(UTC) - td(seconds=10)
    for task in poller.get_scheduled_cmds():
        task.next_due = past

    # ACT
    processed_count = await poller.poll_due_commands()

    # ASSERT
    # 000C produces no task for a zoneless CTL (per-zone expansion only)
    assert processed_count == len(poller.get_scheduled_cmds())
    # Crucial Shadow Mode Guarantee: Zero RF network transmissions
    mock_gateway._async_send_dto.assert_not_called()


@pytest.mark.asyncio
async def test_polling_manager_disabled_config_parity(
    mock_gateway: MagicMock,
) -> None:
    # ARRANGE
    mock_gateway.config.disable_polling = True
    poller = PollingManager(mock_gateway, shadow_mode=True)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")
    mock_gateway.device_registry.devices = [ctl_dev]

    # ACT
    processed_count = await poller.poll_due_commands()

    # ASSERT
    assert processed_count == 0
    mock_gateway._async_send_dto.assert_not_called()


@pytest.mark.asyncio
async def test_polling_manager_stale_task_pruning(
    mock_gateway: MagicMock,
) -> None:
    # ARRANGE
    poller = PollingManager(mock_gateway, shadow_mode=True)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")
    mock_gateway.device_registry.devices = [ctl_dev]

    # ACT
    await poller.poll_due_commands()
    initial_count = len(poller.get_scheduled_cmds())

    mock_gateway.device_registry.devices = []
    await poller.poll_due_commands()
    pruned_count = len(poller.get_scheduled_cmds())

    # ASSERT
    assert initial_count > 0
    assert pruned_count == 0


@pytest.mark.asyncio
async def test_polling_manager_send_cmd_exception_handling(
    mock_gateway: MagicMock,
) -> None:
    # ARRANGE
    poller = PollingManager(mock_gateway, shadow_mode=False)
    bdr_dev = MockDevice(mock_gateway, "13:222222", slug="BDR")
    mock_gateway.device_registry.devices = [bdr_dev]
    mock_gateway._async_send_dto.side_effect = RamsesException(
        "Transmission failure"
    )

    poller.update_device_tasks(bdr_dev)
    past = dt.now(UTC) - td(seconds=10)
    for task in poller.get_scheduled_cmds():
        task.next_due = past

    # ACT
    processed_count = await poller.poll_due_commands()

    # ASSERT
    assert processed_count == 1
    mock_gateway._async_send_dto.assert_called_once()


@pytest.mark.asyncio
async def test_polling_manager_rate_limiting(
    mock_gateway: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ARRANGE
    poller = PollingManager(mock_gateway, shadow_mode=False)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")
    mock_gateway.device_registry.devices = [ctl_dev]

    poller.update_device_tasks(ctl_dev)
    past = dt.now(UTC) - td(seconds=10)
    tasks = poller.get_scheduled_cmds()
    for task in tasks:
        task.next_due = past

    sleep_calls: list[float] = []

    async def fake_sleep(secs: float) -> None:
        sleep_calls.append(secs)

    monkeypatch.setattr("asyncio.sleep", fake_sleep)

    # ACT
    processed_count = await poller.poll_due_commands()

    # ASSERT
    assert processed_count == len(tasks)
    assert len(sleep_calls) == len(tasks) - 1
    assert all(s == 0.5 for s in sleep_calls)


@pytest.mark.asyncio
async def test_polling_manager_live_dispatch_cutover(
    mock_gateway: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ARRANGE
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    poller = PollingManager(mock_gateway, shadow_mode=False)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")
    mock_gateway.device_registry.devices = [ctl_dev]

    poller.update_device_tasks(ctl_dev)
    past = dt.now(UTC) - td(seconds=10)
    for task in poller.get_scheduled_cmds():
        task.next_due = past

    # ACT
    processed_count = await poller.poll_due_commands()

    # ASSERT
    # 000C produces no task for a zoneless CTL (per-zone expansion only)
    assert processed_count == len(poller.get_scheduled_cmds())
    assert mock_gateway._async_send_dto.call_count == processed_count

    call_args = mock_gateway._async_send_dto.call_args_list[0][0]
    sent_dto: CommandDTO = call_args[0]
    assert sent_dto.verb == Verb.RQ
    assert sent_dto.addr1 == "18:000730"
    assert sent_dto.addr2 == "01:111111"


def test_polling_manager_ctl_without_tcs_creates_device_level_0004(
    mock_gateway: MagicMock,
) -> None:
    """CTL without a TCS (no zones) gets a single device-level 0004 task.

    The MockDevice has no .tcs attribute, so 0004, 2349, and 30C9 are not
    expanded into per-zone tasks.  This verifies the fallback path.
    """
    # ARRANGE
    poller = PollingManager(mock_gateway, shadow_mode=True)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")

    # ACT
    active_keys = poller.update_device_tasks(ctl_dev)

    # ASSERT
    # 8 device-level tasks: 10E0, 1F41, 2E04, 313F, 1100, 0004, 2349, 30C9
    assert len(active_keys) == 8
    assert ("01:111111", Code._0004) in active_keys
    assert ("01:111111", Code._2349) in active_keys
    assert ("01:111111", Code._30C9) in active_keys
    assert ("01:111111", Code._1100) in active_keys
    # No zone-level keys (3-tuples)
    assert all(len(k) == 2 for k in active_keys)


def test_polling_manager_ctl_with_zones_expands_0004_2349_and_30C9_per_zone(
    mock_gateway: MagicMock,
) -> None:
    """CTL with a TCS and zones gets per-zone 0004, 000C, 2349, 30C9 tasks.

    0004 (zone name) is expanded for all zones (issue 947).
    2349 (zone mode) is expanded for all zones — the CTL does not
    broadcast 2349, so polling is the only way to get zone mode.
    30C9 (zone temperature) is expanded for zones without a sensor
    (issue 1013).  In this test, the mock zones have no sensor, so all
    zones get 30C9 tasks.
    000C (zone devices) is expanded for zones without a sensor — the
    role-04 binding reply declares the zone's authoritative sensor
    (ramses-rf/ramses_cc#1334, ramses-rf/ramses_cc#1344).
    """
    # ARRANGE
    poller = PollingManager(mock_gateway, shadow_mode=True)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")

    # Mock a TCS with zones (no sensor → 30C9 will be polled)
    zone_03 = MagicMock()
    zone_03.index = "03"
    zone_03.sensor = None
    zone_07 = MagicMock()
    zone_07.index = "07"
    zone_07.sensor = None
    mock_tcs = MagicMock()
    mock_tcs.zones = [zone_03, zone_07]
    mock_tcs.zone_by_index = {"03": zone_03, "07": zone_07}
    ctl_dev.tcs = mock_tcs

    # ACT
    active_keys = poller.update_device_tasks(ctl_dev)

    # ASSERT
    # 5 device-level tasks (10E0, 1F41, 2E04, 313F, 1100)
    # + 2 zone-level 0004 tasks + 2 zone-level 000C tasks
    # + 2 zone-level 2349 tasks + 2 zone-level 30C9 tasks
    device_level = {k for k in active_keys if len(k) == 2}
    zone_level = {k for k in active_keys if len(k) == 3}
    assert len(device_level) == 5
    assert len(zone_level) == 8

    # Zone-level keys for 0004
    assert ("01:111111", Code._0004, "03") in zone_level
    assert ("01:111111", Code._0004, "07") in zone_level

    # Zone-level keys for 2349
    assert ("01:111111", Code._2349, "03") in zone_level
    assert ("01:111111", Code._2349, "07") in zone_level

    # Zone-level keys for 30C9
    assert ("01:111111", Code._30C9, "03") in zone_level
    assert ("01:111111", Code._30C9, "07") in zone_level

    # Verify the 0004 tasks have the correct payload (zone_index + "00")
    task_03 = poller._tasks[("01:111111", Code._0004, "03")]
    assert task_03.payload == "0300"
    assert task_03.code == Code._0004

    task_07 = poller._tasks[("01:111111", Code._0004, "07")]
    assert task_07.payload == "0700"
    assert task_07.code == Code._0004

    # Verify the 2349 tasks have the correct payload (zone_index + "00")
    task_2349_03 = poller._tasks[("01:111111", Code._2349, "03")]
    assert task_2349_03.payload == "0300"
    assert task_2349_03.code == Code._2349

    task_2349_07 = poller._tasks[("01:111111", Code._2349, "07")]
    assert task_2349_07.payload == "0700"
    assert task_2349_07.code == Code._2349

    # Verify the 30C9 tasks have the correct payload (zone_index only, 1 byte)
    task_30c9_03 = poller._tasks[("01:111111", Code._30C9, "03")]
    assert task_30c9_03.payload == "03"
    assert task_30c9_03.code == Code._30C9

    task_30c9_07 = poller._tasks[("01:111111", Code._30C9, "07")]
    assert task_30c9_07.payload == "07"
    assert task_30c9_07.code == Code._30C9

    # Verify the 000C tasks have the correct payload (zone_index + role 04)
    task_000c_03 = poller._tasks[("01:111111", Code._000C, "03")]
    assert task_000c_03.payload == "0304"
    assert task_000c_03.code == Code._000C

    task_000c_07 = poller._tasks[("01:111111", Code._000C, "07")]
    assert task_000c_07.payload == "0704"
    assert task_000c_07.code == Code._000C

    # Device-level tasks have no payload (default "00" in build_rq_cmd)
    task_10e0 = poller._tasks[("01:111111", Code._10E0)]
    assert task_10e0.payload is None


def test_polling_manager_2e04_first_poll_is_early(
    mock_gateway: MagicMock,
) -> None:
    """The CTL's first 2E04 poll is due shortly after registration.

    Cached 2E04 packets are no longer replayed on restore (issue
    ramses-rf/ramses_cc#1242), so the real system mode must be fetched
    early instead of after a full daily interval.  Other codes also
    get an early first poll via INTERVAL_STARTUP_POLL (issue
    ramses-rf/ramses_cc#1335), but 2E04 keeps its earlier deadline.
    """
    # ARRANGE
    poller = PollingManager(mock_gateway, shadow_mode=True)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")
    now = dt.now(UTC)

    # ACT
    poller.update_device_tasks(ctl_dev)
    after = dt.now(UTC)

    # ASSERT
    tasks = {t.code: t for t in poller.get_scheduled_cmds()}
    assert tasks[Code._2E04].interval == INTERVAL_DAILY
    assert tasks[Code._2E04].payload == FF
    assert (
        now + td(seconds=INTERVAL_STARTUP_2E04)
        <= tasks[Code._2E04].next_due
        <= after + td(seconds=INTERVAL_STARTUP_2E04)
    )
    assert tasks[Code._10E0].next_due <= after + td(
        seconds=INTERVAL_STARTUP_POLL
    )


def test_polling_manager_first_poll_is_early(
    mock_gateway: MagicMock,
) -> None:
    """Newly registered tasks first poll shortly after startup.

    Without an early first poll, every task waits a full interval after
    (re)start — hourly codes stay silent for an hour and daily codes for
    a day, so polling looks dead after every restart
    (ramses-rf/ramses_cc#1335).  Tasks whose interval is already below
    INTERVAL_STARTUP_POLL keep their own interval.
    """
    # ARRANGE
    poller = PollingManager(mock_gateway, shadow_mode=True)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")
    now = dt.now(UTC)

    # ACT
    poller.update_device_tasks(ctl_dev)
    after = dt.now(UTC)

    # ASSERT: hourly/daily codes are first due within the startup window
    early_codes = (Code._10E0, Code._1F41, Code._313F, Code._1100)
    tasks = {t.code: t for t in poller.get_scheduled_cmds()}
    for code in early_codes:
        assert code in tasks, f"missing task for {code}"
        assert tasks[code].next_due <= after + td(
            seconds=INTERVAL_STARTUP_POLL
        ), f"{code} first poll not early: {tasks[code].next_due}"
        assert tasks[code].next_due >= now


def test_polling_manager_first_poll_early_for_otb_3220(
    mock_gateway: MagicMock,
) -> None:
    """The OTB's per-Data-ID 3220 tasks also poll early after restart.

    The reporter of ramses-rf/ramses_cc#1335 saw no 3220 traffic for the
    first hour after every restart because all 14 subtasks waited a full
    hourly interval.
    """
    # ARRANGE
    poller = PollingManager(mock_gateway, shadow_mode=True)
    otb_dev = MockDevice(mock_gateway, "10:111111", slug="OTB")
    now = dt.now(UTC)

    # ACT
    poller.update_device_tasks(otb_dev)
    after = dt.now(UTC)

    # ASSERT
    otb_3220 = [
        t
        for t in poller.get_scheduled_cmds()
        if t.code == Code._3220 and t.device_id == "10:111111"
    ]
    assert len(otb_3220) == len(OPENTHERM_POLL_DATA_IDS)
    for task in otb_3220:
        assert task.next_due <= after + td(seconds=INTERVAL_STARTUP_POLL)
        assert task.next_due >= now


def test_polling_manager_otb_never_polls_status_id(
    mock_gateway: MagicMock,
) -> None:
    """OTB polling must never include OpenTherm Data-ID 0x00 (Status).

    A 3220 READ-DATA request for ID 0 carries the master status flags
    (CH enable, DHW enable) in its high data byte.  ramses cannot know
    the controller's real flags, so the zeroed request reads as "CH
    disabled, DHW disabled" — R8810 bridges relay it to the boiler and
    stop the burner (ramses-rf/ramses_rf issue 1372).

    Regression: no OTB 3220 task may carry the zeroed-status payload
    ``0000000000``.
    """
    # ARRANGE
    poller = PollingManager(mock_gateway, shadow_mode=True)
    otb_dev = MockDevice(mock_gateway, "10:111111", slug="OTB")

    # ACT
    poller.update_device_tasks(otb_dev)

    # ASSERT: no task encodes a Data-ID 0 status read (master flags 00)
    otb_3220 = [
        t
        for t in poller.get_scheduled_cmds()
        if t.code == Code._3220 and t.device_id == "10:111111"
    ]
    assert otb_3220, "expected OTB 3220 poll tasks"
    assert all(t.payload != "0000000000" for t in otb_3220), (
        "OTB poll includes OpenTherm Data-ID 0 — its request byte "
        "carries master CH/DHW enable flags (issue 1372)"
    )


@pytest.mark.asyncio
async def test_polling_manager_2e04_rq_uses_ff_payload(
    mock_gateway: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The 2E04 poll RQ must use payload FF, not the generic "00".

    FF is the canonical RQ|2E04 payload used by build_get_system_mode
    and seen in all real-world captures; a "00" payload may not be
    answered by every controller, leaving system_mode unhydrated
    (ramses-rf/ramses_cc#1323).
    """
    # ARRANGE
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    poller = PollingManager(mock_gateway, shadow_mode=False)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")
    mock_gateway.device_registry.devices = [ctl_dev]
    poller.update_device_tasks(ctl_dev)

    # Fast-forward all tasks to trigger due commands
    past = dt.now(UTC) - td(seconds=10)
    for task in poller.get_scheduled_cmds():
        task.next_due = past

    # ACT
    await poller.poll_due_commands()

    # ASSERT: find the 2E04 call and check its payload
    for call in mock_gateway._async_send_dto.call_args_list:
        dto: CommandDTO = call.args[0]
        if dto.code == Code._2E04:
            assert dto.payload == FF, (
                f"Expected 2E04 payload 'FF', got '{dto.payload}'"
            )
            break
    else:
        pytest.fail("No 2E04 RQ was sent")


@pytest.mark.asyncio
async def test_polling_manager_0004_zone_uses_payload_in_cmd(
    mock_gateway: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When polling 0004 for a zone, the RQ payload includes the zone_index.

    The old DiscoveryService sent GET_ZONE_NAME with the zone_index in the
    payload.  The PollingManager must do the same — payload "00" would
    only query zone 00, not the target zone.
    """
    # ARRANGE
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    poller = PollingManager(mock_gateway, shadow_mode=False)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")

    # Mock a TCS with one zone
    zone_05 = MagicMock()
    zone_05.index = "05"
    mock_tcs = MagicMock()
    mock_tcs.zones = [zone_05]
    ctl_dev.tcs = mock_tcs

    mock_gateway.device_registry.devices = [ctl_dev]
    poller.update_device_tasks(ctl_dev)

    # Fast-forward all tasks to trigger due commands
    past = dt.now(UTC) - td(seconds=10)
    for task in poller.get_scheduled_cmds():
        task.next_due = past

    # ACT
    await poller.poll_due_commands()

    # ASSERT: find the 0004 call and check its payload
    sent_codes = [
        call.args[0].code
        for call in mock_gateway._async_send_dto.call_args_list
    ]
    assert Code._0004 in sent_codes

    # Find the 0004 call and verify payload contains zone_index
    for call in mock_gateway._async_send_dto.call_args_list:
        dto: CommandDTO = call.args[0]
        if dto.code == Code._0004:
            assert dto.payload == "0500", (
                f"Expected 0004 payload '0500' for zone 05, got '{dto.payload}'"
            )
            break


def test_polling_manager_ctl_1100_uses_fc_payload(
    mock_gateway: MagicMock,
) -> None:
    """The CTL's 1100 (TPI params) poll must use domain payload FC.

    1100 is domain-indexed: an evohome controller answers only an RQ
    carrying its domain index FC and silently ignores the generic "00"
    fallback — build_get_tpi_params already uses FC for non-BDR
    targets, as does the packet parser's ``^FC`` expectation
    (ramses-rf/ramses_rf issue 1373).  BDR targets keep "00".
    """
    # ARRANGE
    poller = PollingManager(mock_gateway, shadow_mode=True)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")
    bdr_dev = MockDevice(mock_gateway, "13:222222", slug="BDR")

    # ACT
    poller.update_device_tasks(ctl_dev)
    poller.update_device_tasks(bdr_dev)

    # ASSERT: CTL 1100 task carries FC, BDR 1100 task would carry "00"
    ctl_1100 = [
        t
        for t in poller.get_scheduled_cmds()
        if t.code == Code._1100 and t.device_id == "01:111111"
    ]
    assert len(ctl_1100) == 1
    assert ctl_1100[0].payload == FC, (
        f"Expected 1100 payload 'FC' for CTL, got {ctl_1100[0].payload!r}"
    )

    bdr_1100 = [
        t
        for t in poller.get_scheduled_cmds()
        if t.code == Code._1100 and t.device_id == "13:222222"
    ]
    for task in bdr_1100:
        assert task.payload in (None, "00")


def test_polling_manager_30C9_skips_zones_with_sensor(
    mock_gateway: MagicMock,
) -> None:
    """30C9 polling is only created for zones without a dedicated sensor.

    Zones with a sensor receive their temperature via the CTL's 30C9
    broadcast array, so polling them is redundant.  This test verifies
    the sensor filter in update_device_tasks (issue 1013).
    """
    # ARRANGE
    poller = PollingManager(mock_gateway, shadow_mode=True)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")

    # zone_03 has a sensor → should NOT get 30C9 polling
    zone_03 = MagicMock()
    zone_03.index = "03"
    zone_03.sensor = MagicMock()  # non-None sensor

    # zone_07 has no sensor → SHOULD get 30C9 polling
    zone_07 = MagicMock()
    zone_07.index = "07"
    zone_07.sensor = None

    mock_tcs = MagicMock()
    mock_tcs.zones = [zone_03, zone_07]
    mock_tcs.zone_by_index = {"03": zone_03, "07": zone_07}
    ctl_dev.tcs = mock_tcs

    # ACT
    active_keys = poller.update_device_tasks(ctl_dev)

    # ASSERT
    zone_level = {k for k in active_keys if len(k) == 3}

    # 0004 is polled for all zones (no sensor filter)
    assert ("01:111111", Code._0004, "03") in zone_level
    assert ("01:111111", Code._0004, "07") in zone_level

    # 2349 is polled for all zones (no sensor filter — mode is needed
    # regardless of whether the zone has a sensor)
    assert ("01:111111", Code._2349, "03") in zone_level
    assert ("01:111111", Code._2349, "07") in zone_level

    # 30C9 is polled only for zone_07 (no sensor)
    assert ("01:111111", Code._30C9, "03") not in zone_level
    assert ("01:111111", Code._30C9, "07") in zone_level

    # Verify the 30C9 task payload is 1 byte (zone_index only)
    task_30c9_07 = poller._tasks[("01:111111", Code._30C9, "07")]
    assert task_30c9_07.payload == "07"


@pytest.mark.asyncio
async def test_polling_manager_30C9_zone_uses_payload_in_cmd(
    mock_gateway: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When polling 30C9 for a zone, the RQ payload is the zone_index (1 byte).

    The legacy Command.get_zone_temp used payload f"{zone_idx:02X}" (1 byte).
    The PollingManager must do the same — payload "00" would only query
    zone 00, not the target zone.
    """
    # ARRANGE
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    poller = PollingManager(mock_gateway, shadow_mode=False)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")

    # Mock a TCS with one zone (no sensor → 30C9 will be polled)
    zone_0B = MagicMock()
    zone_0B.index = "0B"
    zone_0B.sensor = None
    mock_tcs = MagicMock()
    mock_tcs.zones = [zone_0B]
    mock_tcs.zone_by_index = {"0B": zone_0B}
    ctl_dev.tcs = mock_tcs

    mock_gateway.device_registry.devices = [ctl_dev]
    poller.update_device_tasks(ctl_dev)

    # Fast-forward all tasks to trigger due commands
    past = dt.now(UTC) - td(seconds=10)
    for task in poller.get_scheduled_cmds():
        task.next_due = past

    # ACT
    await poller.poll_due_commands()

    # ASSERT: find the 30C9 call and check its payload
    sent_codes = [
        call.args[0].code
        for call in mock_gateway._async_send_dto.call_args_list
    ]
    assert Code._30C9 in sent_codes

    for call in mock_gateway._async_send_dto.call_args_list:
        dto: CommandDTO = call.args[0]
        if dto.code == Code._30C9:
            assert dto.payload == "0B", (
                f"Expected 30C9 payload '0B' for zone 0B, got '{dto.payload}'"
            )
            break
    else:
        pytest.fail("No 30C9 command was sent")


@pytest.mark.asyncio
async def test_polling_manager_2349_zone_uses_payload_in_cmd(
    mock_gateway: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """When polling 2349 for a zone, the RQ payload is zone_index + "00" (2 bytes).

    The legacy Command.get_zone_mode used payload f"{zone_idx:02X}00" (2 bytes),
    same as 0004 (zone name).  The PollingManager must do the same.
    """
    # ARRANGE
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    poller = PollingManager(mock_gateway, shadow_mode=False)
    ctl_dev = MockDevice(mock_gateway, "01:111111", slug="CTL")

    # Mock a TCS with one zone (2349 is polled for ALL zones, sensor or not)
    zone_0B = MagicMock()
    zone_0B.index = "0B"
    zone_0B.sensor = MagicMock()  # has a sensor — 2349 still polled
    mock_tcs = MagicMock()
    mock_tcs.zones = [zone_0B]
    mock_tcs.zone_by_index = {"0B": zone_0B}
    ctl_dev.tcs = mock_tcs

    mock_gateway.device_registry.devices = [ctl_dev]
    poller.update_device_tasks(ctl_dev)

    # Fast-forward all tasks to trigger due commands
    past = dt.now(UTC) - td(seconds=10)
    for task in poller.get_scheduled_cmds():
        task.next_due = past

    # ACT
    await poller.poll_due_commands()

    # ASSERT: find the 2349 call and check its payload
    sent_codes = [
        call.args[0].code
        for call in mock_gateway._async_send_dto.call_args_list
    ]
    assert Code._2349 in sent_codes

    for call in mock_gateway._async_send_dto.call_args_list:
        dto: CommandDTO = call.args[0]
        if dto.code == Code._2349:
            assert dto.payload == "0B00", (
                f"Expected 2349 payload '0B00' for zone 0B, got '{dto.payload}'"
            )
            break
    else:
        pytest.fail("No 2349 command was sent")


@pytest.mark.asyncio
async def test_polling_schema_traits_parsing() -> None:
    # ARRANGE
    raw_known_list: dict[str, dict[str, Any]] = {
        "01:111111": {
            "class": "CTL",
            "_polling_interval": {Code._1F41: 3600, Code._10E0: 600},
            "_is_battery": False,
        },
        "04:222222": {
            "class": "TRV",
            "_polling_interval": None,
            "_is_battery": True,
        },
    }

    mapped_traits = {
        dev_id: strip_and_map_traits(traits)
        for dev_id, traits in raw_known_list.items()
    }

    config = GatewayConfig(known_list=mapped_traits)
    loop = asyncio.get_running_loop()
    gateway = Gateway(port_name="/dev/null", config=config, loop=loop)

    # ACT
    ctl_dev = gateway.device_registry.get_device(cast(DeviceIdT, "01:111111"))
    trv_dev = gateway.device_registry.get_device(cast(DeviceIdT, "04:222222"))

    # ASSERT
    assert ctl_dev.polling_interval == {Code._1F41: 3600, Code._10E0: 600}
    assert ctl_dev.is_battery is False

    assert trv_dev.polling_interval is None
    assert trv_dev.is_battery is True

    with contextlib.suppress(asyncio.CancelledError):
        await gateway.stop()


@pytest.mark.asyncio
async def test_disable_polling_config_alias() -> None:
    # ARRANGE
    config_dict = {
        "config": {
            "disable_polling": True,
        }
    }

    # ACT
    parsed = SCH_GLOBAL_CONFIG(config_dict)
    config = GatewayConfig(disable_polling=parsed["config"]["disable_polling"])

    # ASSERT
    assert config.disable_polling is True
    assert config.disable_discovery is True

    config.disable_discovery = False
    assert config.disable_polling is False


# ── Structural checks (from ha_sim_test R56 + R57) ────────────────────


def test_polling_task_has_required_fields() -> None:
    """PollingTask dataclass has device_id, code, interval, next_due."""
    from ramses_rf.pipeline.polling import PollingTask

    fields = set(PollingTask.__dataclass_fields__)
    for required in ("device_id", "code", "interval", "next_due"):
        assert required in fields, f"missing field: {required}"


def test_polling_manager_accepts_shadow_mode() -> None:
    """PollingManager.__init__ accepts shadow_mode parameter."""
    import inspect

    sig = inspect.signature(PollingManager.__init__)
    assert "shadow_mode" in sig.parameters


def test_legacy_poller_deprecated_or_removed() -> None:
    """Legacy DiscoveryService.start_poller is deprecated/no-op or removed."""
    import importlib
    import inspect

    try:
        discovery = importlib.import_module("ramses_rf.discovery")
    except ModuleNotFoundError:
        return  # DiscoveryService fully removed — stronger than no-op

    src = inspect.getsource(discovery.DiscoveryService.start_poller)
    assert "deprecated" in src.lower() or "disabled" in src.lower()


def test_sz_polling_interval_constant() -> None:
    """SZ_POLLING_INTERVAL constant is 'polling_interval'."""
    from ramses_rf.const import SZ_POLLING_INTERVAL

    assert SZ_POLLING_INTERVAL == "polling_interval"


def test_sz_is_battery_constant() -> None:
    """SZ_IS_BATTERY constant is 'is_battery'."""
    from ramses_rf.const import SZ_IS_BATTERY

    assert SZ_IS_BATTERY == "is_battery"


def test_sch_polling_interval_validates_dict() -> None:
    """SCH_POLLING_INTERVAL validates dict[str, int]."""
    from ramses_rf.config import SCH_POLLING_INTERVAL

    validated = SCH_POLLING_INTERVAL({Code._10E0: 3600, Code._1F41: 1800})
    assert validated == {Code._10E0: 3600, Code._1F41: 1800}


def test_sch_polling_interval_validates_scalar_int() -> None:
    """SCH_POLLING_INTERVAL validates scalar non-negative int (issue 1375)."""
    from ramses_rf.config import SCH_POLLING_INTERVAL

    assert SCH_POLLING_INTERVAL(0) == 0
    assert SCH_POLLING_INTERVAL(600) == 600


def test_sch_polling_interval_rejects_negative() -> None:
    """SCH_POLLING_INTERVAL rejects negative intervals and booleans."""
    from ramses_rf.config import SCH_POLLING_INTERVAL

    with pytest.raises(Exception):  # noqa: B017
        SCH_POLLING_INTERVAL({Code._10E0: -1})
    with pytest.raises(Exception):  # noqa: B017
        SCH_POLLING_INTERVAL(-1)
    with pytest.raises(Exception):  # noqa: B017
        SCH_POLLING_INTERVAL(False)


def test_resolve_schedule_scalar_polling_interval(
    mock_gateway: MagicMock,
) -> None:
    """Scalar polling_interval trait sets or disables all default codes."""
    fan_disabled = MockDevice(
        mock_gateway,
        "32:231719",
        slug="FAN",
        traits=DeviceTraits(polling_interval=0),
    )
    assert PollingManager.resolve_schedule_for_device(fan_disabled) == {}

    fan_override = MockDevice(
        mock_gateway,
        "32:231719",
        slug="FAN",
        traits=DeviceTraits(polling_interval=1800),
    )
    # A device-level scalar expresses no per-code preference: it applies to
    # the keep-alive carrier only (10E0 before 10D0 support is confirmed),
    # while the other code keeps its low-frequency role.  Spreading it over
    # both codes would double the poll traffic asked for and suppress the
    # keep-alive role swap (ramses-rf/ramses_cc issue 1505).
    assert PollingManager.resolve_schedule_for_device(fan_override) == {
        Code._10E0: 1800,
        Code._10D0: INTERVAL_DAILY,
    }


def test_resolve_schedule_scalar_fan_carrier_swap(
    mock_gateway: MagicMock,
) -> None:
    """Scalar override follows the carrier when 10D0 support is confirmed.

    Pre-support the user's scalar rate rides on 10E0 and 10D0 only probes
    daily; once the fan confirms 10D0, the scalar rate moves to 10D0 (which
    then carries liveness *and* filter data) and 10E0 drops to daily
    (ramses-rf/ramses_cc issue 1505).
    """
    fan_dev = MockDevice(
        mock_gateway,
        "32:231719",
        slug="FAN",
        traits=DeviceTraits(polling_interval=300),
    )

    schedule = PollingManager.resolve_schedule_for_device(fan_dev)
    assert schedule[Code._10E0] == 300
    assert schedule[Code._10D0] == INTERVAL_DAILY

    fan_dev.supports_10d0 = True  # set by 10D0 RP ingestion

    schedule = PollingManager.resolve_schedule_for_device(fan_dev)
    assert schedule[Code._10D0] == 300
    assert schedule[Code._10E0] == INTERVAL_DAILY


def test_resolve_schedule_scalar_non_fan_unaffected(
    mock_gateway: MagicMock,
) -> None:
    """Scalar override still spreads over all codes for non-FAN devices."""
    otb_dev = MockDevice(
        mock_gateway,
        "10:231719",
        slug="OTB",
        traits=DeviceTraits(polling_interval=1800),
    )
    schedule = PollingManager.resolve_schedule_for_device(otb_dev)
    assert schedule == {
        code: 1800 for code in DEFAULT_POLLING_SCHEDULES["OTB"]
    }


def test_encode_opentherm_payload_parity() -> None:
    # Arrange & Act & Assert
    assert OPENTHERM_STATUS_DATA_IDS == (
        0x00,
        0x01,
        0x05,
        0x11,
        0x12,
        0x13,
        0x19,
        0x1A,
        0x1B,
        0x1C,
        0x21,
    )
    assert OPENTHERM_PARAMS_DATA_IDS == (0x38, 0x39)
    assert OPENTHERM_POLL_DATA_IDS == (
        0x01,
        0x05,
        0x11,
        0x12,
        0x13,
        0x19,
        0x1A,
        0x1B,
        0x1C,
        0x21,
        0x38,
        0x39,
    )
    # 0x00 (Master/Slave Status) is excluded from polling: its request
    # byte carries master CH/DHW enable flags that ramses cannot supply
    # safely — polling it stops the boiler via R8810 bridges (issue 1372)
    assert 0x00 not in OPENTHERM_POLL_DATA_IDS
    assert 0x0E not in OPENTHERM_POLL_DATA_IDS
    assert 0x11 in OPENTHERM_POLL_DATA_IDS

    assert encode_opentherm_payload(0x00) == "0000000000"
    assert encode_opentherm_payload(0x19) == "0080190000"
    assert encode_opentherm_payload(0x1C) == "00801C0000"
    assert encode_opentherm_payload(0x01) == "0080010000"
    assert encode_opentherm_payload(0x38) == "0080380000"
    assert encode_opentherm_payload(0x39) == "0000390000"


def test_polling_manager_otb_expands_3220_data_id_tasks(
    mock_gateway: MagicMock,
) -> None:
    # Arrange
    poller = PollingManager(mock_gateway, shadow_mode=True)
    otb_dev = MockDevice(mock_gateway, "10:048122", slug="OTB")

    # Act
    active_keys = poller.update_device_tasks(otb_dev)

    # Assert
    # 2 device-level tasks (10E0, 3EF0) + 12 Data-ID 3220 tasks
    # (Data-ID 00 is excluded: a status read carries master CH/DHW
    # enable flags that ramses cannot supply safely — issue 1372)
    device_level = {k for k in active_keys if len(k) == 2}
    ot_level = {k for k in active_keys if len(k) == 3}

    assert len(device_level) == 2
    assert ("10:048122", Code._10E0) in device_level
    assert ("10:048122", Code._3EF0) in device_level

    assert len(ot_level) == 12
    expected_data_ids = (
        "01",
        "05",
        "11",
        "12",
        "13",
        "19",
        "1A",
        "1B",
        "1C",
        "21",
        "38",
        "39",
    )
    for data_id_hex in expected_data_ids:
        assert ("10:048122", Code._3220, data_id_hex) in ot_level
    assert ("10:048122", Code._3220, "00") not in ot_level

    # Verify task payloads match parity-encoded 5-byte strings
    assert (
        poller._tasks[("10:048122", Code._3220, "19")].payload == "0080190000"
    )
    assert (
        poller._tasks[("10:048122", Code._3220, "1C")].payload == "00801C0000"
    )
    assert (
        poller._tasks[("10:048122", Code._3220, "01")].payload == "0080010000"
    )
    assert (
        poller._tasks[("10:048122", Code._3220, "38")].payload == "0080380000"
    )
    assert (
        poller._tasks[("10:048122", Code._3220, "39")].payload == "0000390000"
    )


@pytest.mark.asyncio
async def test_polling_manager_otb_live_dispatch_transmits_data_id_payloads(
    mock_gateway: MagicMock,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Arrange
    monkeypatch.setattr("asyncio.sleep", AsyncMock())
    poller = PollingManager(mock_gateway, shadow_mode=False)
    otb_dev = MockDevice(mock_gateway, "10:048122", slug="OTB")
    mock_gateway.device_registry.devices = [otb_dev]

    poller.update_device_tasks(otb_dev)
    past = dt.now(UTC) - td(seconds=10)
    for task in poller.get_scheduled_cmds():
        task.next_due = past

    # Act
    processed_count = await poller.poll_due_commands()

    # Assert
    # 2 device-level tasks + 12 Data-ID tasks = 14 total
    # (Data-ID 00 excluded — status reads carry master CH/DHW enable
    # flags ramses cannot supply safely, issue 1372)
    assert processed_count == 14
    assert mock_gateway._async_send_dto.call_count == 14

    # Extract all 3220 commands sent
    sent_3220_payloads: set[str] = set()
    for call in mock_gateway._async_send_dto.call_args_list:
        dto: CommandDTO = call.args[0]
        assert dto.addr2 == "10:048122"
        assert dto.verb == Verb.RQ
        if dto.code == Code._3220:
            assert dto.payload is not None
            sent_3220_payloads.add(dto.payload)

    expected_payloads = {
        "0080010000",
        "0000050000",
        "0000110000",
        "0000120000",
        "0080130000",
        "0080190000",
        "00801A0000",
        "00001B0000",
        "00801C0000",
        "0000210000",
        "0080380000",
        "0000390000",
    }
    assert sent_3220_payloads == expected_payloads


@pytest.mark.asyncio
async def test_polling_manager_counts_missed_polls(
    mock_gateway: MagicMock,
) -> None:
    # ARRANGE — a FAN whose previous polls went unanswered
    poller = PollingManager(mock_gateway, shadow_mode=False)
    fan_dev = MockDevice(mock_gateway, "32:333333", slug="FAN")
    mock_gateway.device_registry.devices = [fan_dev]
    mock_gateway.device_registry.device_by_id = {fan_dev.id: fan_dev}

    poller.update_device_tasks(fan_dev)
    past = dt.now(UTC) - td(seconds=POLL_REPLY_TIMEOUT + 60)
    for task in poller.get_scheduled_cmds():
        task.next_due = past
        task.last_polled = past - td(seconds=10)

    # ACT
    await poller.poll_due_commands()

    # ASSERT — each unanswered poll counted once per task
    tasks = poller.get_scheduled_cmds()
    assert fan_dev.consecutive_missed_polls == len(tasks)
    assert all(t.failures == 1 for t in tasks)


@pytest.mark.asyncio
async def test_polling_manager_answered_poll_not_missed(
    mock_gateway: MagicMock,
) -> None:
    # ARRANGE — the device transmitted since the previous poll was sent
    poller = PollingManager(mock_gateway, shadow_mode=False)
    fan_dev = MockDevice(mock_gateway, "32:333333", slug="FAN")
    mock_gateway.device_registry.devices = [fan_dev]
    mock_gateway.device_registry.device_by_id = {fan_dev.id: fan_dev}
    fan_dev._last_msg_dtm = dt.now(UTC)

    poller.update_device_tasks(fan_dev)
    past = dt.now(UTC) - td(seconds=POLL_REPLY_TIMEOUT + 60)
    for task in poller.get_scheduled_cmds():
        task.next_due = past
        task.last_polled = past - td(seconds=10)

    # ACT
    await poller.poll_due_commands()

    # ASSERT — polls answered by any device traffic are not missed
    tasks = poller.get_scheduled_cmds()
    assert fan_dev.consecutive_missed_polls == 0
    assert all(t.failures == 0 for t in tasks)


@pytest.mark.asyncio
async def test_polling_manager_missed_poll_counted_once(
    mock_gateway: MagicMock,
) -> None:
    # ARRANGE — a silent FAN; each poll must be counted exactly once
    poller = PollingManager(mock_gateway, shadow_mode=False)
    fan_dev = MockDevice(mock_gateway, "32:333333", slug="FAN")
    mock_gateway.device_registry.devices = [fan_dev]
    mock_gateway.device_registry.device_by_id = {fan_dev.id: fan_dev}

    poller.update_device_tasks(fan_dev)
    past = dt.now(UTC) - td(seconds=POLL_REPLY_TIMEOUT + 60)
    for task in poller.get_scheduled_cmds():
        task.next_due = past
        task.last_polled = past - td(seconds=10)

    # ACT — first cycle counts a miss for the previous unanswered poll
    await poller.poll_due_commands()
    tasks = poller.get_scheduled_cmds()
    assert all(t.failures == 1 for t in tasks)

    # ACT — next cycle: the just-sent poll is still within the reply
    # window, so nothing is re-counted
    for task in tasks:
        task.next_due = dt.now(UTC) + td(hours=1)
    await poller.poll_due_commands()
    assert all(t.failures == 1 for t in tasks)

    # ACT — the poll ages past the reply window still unanswered
    for task in tasks:
        task.last_polled = dt.now(UTC) - td(seconds=POLL_REPLY_TIMEOUT + 60)
    await poller.poll_due_commands()
    assert all(t.failures == 2 for t in tasks)
    assert fan_dev.consecutive_missed_polls == len(tasks) * 2


@pytest.mark.asyncio
async def test_polling_manager_shadow_mode_no_missed_polls(
    mock_gateway: MagicMock,
) -> None:
    # ARRANGE — shadow mode never sends, so nothing may count as missed
    poller = PollingManager(mock_gateway, shadow_mode=True)
    fan_dev = MockDevice(mock_gateway, "32:333333", slug="FAN")
    mock_gateway.device_registry.devices = [fan_dev]
    mock_gateway.device_registry.device_by_id = {fan_dev.id: fan_dev}

    poller.update_device_tasks(fan_dev)
    past = dt.now(UTC) - td(seconds=POLL_REPLY_TIMEOUT + 60)
    for task in poller.get_scheduled_cmds():
        task.next_due = past
        task.last_polled = past - td(seconds=10)

    # ACT
    await poller.poll_due_commands()

    # ASSERT
    tasks = poller.get_scheduled_cmds()
    assert fan_dev.consecutive_missed_polls == 0
    assert all(t.failures == 0 for t in tasks)


@pytest.mark.asyncio
async def test_polling_manager_fan_keepalive_retry_on_miss(
    mock_gateway: MagicMock,
) -> None:
    """An unanswered FAN keep-alive poll is retried at retry cadence.

    A FAN that answers only some of its polls would otherwise stay
    silent past HEARTBEAT_TIMEOUT_FAN on a single miss and flap to
    unavailable (ramses-rf/ramses_rf issue 1353).
    """
    poller = PollingManager(mock_gateway, shadow_mode=False)
    fan_dev = MockDevice(mock_gateway, "32:333333", slug="FAN")
    mock_gateway.device_registry.devices = [fan_dev]
    mock_gateway.device_registry.device_by_id = {fan_dev.id: fan_dev}

    poller.update_device_tasks(fan_dev)
    task = poller._tasks[("32:333333", Code._10E0)]
    assert task.retry_interval == INTERVAL_FAN_KEEP_ALIVE_RETRY
    assert poller._tasks[("32:333333", Code._10D0)].retry_interval is None

    # heard before (so retries apply), but silent since the last poll
    fan_dev._last_msg_dtm = dt.now(UTC) - td(minutes=1)
    task.last_polled = dt.now(UTC)
    task.next_due = task.last_polled + td(seconds=INTERVAL_FAN_KEEP_ALIVE)

    await poller.poll_due_commands()

    assert task.next_due == task.last_polled + td(
        seconds=INTERVAL_FAN_KEEP_ALIVE_RETRY
    )


@pytest.mark.asyncio
async def test_polling_manager_fan_retry_with_user_interval_override(
    mock_gateway: MagicMock,
) -> None:
    """The keep-alive retry cadence survives a user polling interval.

    Gating retry attachment on the exact keep-alive default silently
    stripped the safety net from devices with a user-configured polling
    interval — typically the marginal fans that need it most.  The retry
    belongs to the liveness *carrier* task whatever its interval, and
    follows the carrier onto 10D0 once support is confirmed
    (ramses-rf/ramses_cc issue 1505).
    """
    poller = PollingManager(mock_gateway, shadow_mode=False)
    fan_dev = MockDevice(
        mock_gateway,
        "32:333333",
        slug="FAN",
        traits=DeviceTraits(polling_interval=300),
    )
    mock_gateway.device_registry.devices = [fan_dev]
    mock_gateway.device_registry.device_by_id = {fan_dev.id: fan_dev}

    poller.update_device_tasks(fan_dev)
    task = poller._tasks[("32:333333", Code._10E0)]
    assert task.interval == 300
    assert task.retry_interval == INTERVAL_FAN_KEEP_ALIVE_RETRY
    # the daily probe is not the carrier — no retries on it
    assert poller._tasks[("32:333333", Code._10D0)].retry_interval is None

    # once 10D0 support is confirmed, the retry follows the carrier
    fan_dev.supports_10d0 = True
    poller.update_device_tasks(fan_dev)
    task_10d0 = poller._tasks[("32:333333", Code._10D0)]
    assert task_10d0.interval == 300
    assert task_10d0.retry_interval == INTERVAL_FAN_KEEP_ALIVE_RETRY
    task_10e0 = poller._tasks[("32:333333", Code._10E0)]
    assert task_10e0.interval == INTERVAL_DAILY
    assert task_10e0.retry_interval is None


@pytest.mark.asyncio
async def test_polling_manager_fan_keepalive_retry_restores_cadence(
    mock_gateway: MagicMock,
) -> None:
    """Once the FAN speaks again, the regular keep-alive interval resumes."""
    poller = PollingManager(mock_gateway, shadow_mode=False)
    fan_dev = MockDevice(mock_gateway, "32:333333", slug="FAN")
    mock_gateway.device_registry.devices = [fan_dev]
    mock_gateway.device_registry.device_by_id = {fan_dev.id: fan_dev}

    poller.update_device_tasks(fan_dev)
    task = poller._tasks[("32:333333", Code._10E0)]

    task.last_polled = dt.now(UTC) - td(minutes=3)
    # any message since the last poll counts as an answer
    fan_dev._last_msg_dtm = task.last_polled + td(seconds=30)
    # as if a previous cycle had pulled next_due forward for a retry
    task.next_due = task.last_polled + td(
        seconds=INTERVAL_FAN_KEEP_ALIVE_RETRY
    )

    await poller.poll_due_commands()

    assert task.next_due == task.last_polled + td(
        seconds=INTERVAL_FAN_KEEP_ALIVE
    )


@pytest.mark.asyncio
async def test_polling_manager_fan_keepalive_no_retry_when_unavailable(
    mock_gateway: MagicMock,
) -> None:
    """A FAN silent past its heartbeat keeps the regular poll cadence.

    Bounding retries by availability keeps a truly absent device at
    normal poll rate instead of hammering it at retry cadence.
    """
    poller = PollingManager(mock_gateway, shadow_mode=False)
    fan_dev = MockDevice(mock_gateway, "32:333333", slug="FAN")
    mock_gateway.device_registry.devices = [fan_dev]
    mock_gateway.device_registry.device_by_id = {fan_dev.id: fan_dev}
    fan_dev._last_msg_dtm = dt.now(UTC) - td(hours=1)

    poller.update_device_tasks(fan_dev)
    task = poller._tasks[("32:333333", Code._10E0)]
    task.last_polled = dt.now(UTC)
    task.next_due = task.last_polled + td(seconds=INTERVAL_FAN_KEEP_ALIVE)

    await poller.poll_due_commands()

    assert task.next_due == task.last_polled + td(
        seconds=INTERVAL_FAN_KEEP_ALIVE
    )


@pytest.mark.asyncio
async def test_polling_manager_no_retry_when_never_heard(
    mock_gateway: MagicMock,
) -> None:
    """A device never heard from is not retried at keep-alive cadence."""
    poller = PollingManager(mock_gateway, shadow_mode=False)
    fan_dev = MockDevice(mock_gateway, "32:333333", slug="FAN")
    mock_gateway.device_registry.devices = [fan_dev]
    mock_gateway.device_registry.device_by_id = {fan_dev.id: fan_dev}

    poller.update_device_tasks(fan_dev)
    task = poller._tasks[("32:333333", Code._10E0)]
    task.last_polled = dt.now(UTC)
    task.next_due = task.last_polled + td(seconds=INTERVAL_FAN_KEEP_ALIVE)

    await poller.poll_due_commands()

    assert task.next_due == task.last_polled + td(
        seconds=INTERVAL_FAN_KEEP_ALIVE
    )


@pytest.mark.asyncio
async def test_polling_manager_fan_keepalive_sleep_uses_retry_interval(
    mock_gateway: MagicMock,
) -> None:
    """After dispatching a keep-alive poll, the poll loop sleeps for retry_interval.

    Regression test for ramses-rf/ramses_rf issue 1374: when a poll is
    dispatched in poll_due_commands(), task.next_due is set to
    now + INTERVAL_FAN_KEEP_ALIVE (600 s).  Without bounding the sleep
    by retry_interval (120 s), _calculate_next_sleep_interval() sleeps
    for DEFAULT_POLL_CYCLE_SECS (300 s), by which time the 10-min + 5-min
    silence already reaches HEARTBEAT_TIMEOUT_FAN (15 min) and no retry
    is ever sent.
    """
    poller = PollingManager(mock_gateway, shadow_mode=False)
    fan_dev = MockDevice(mock_gateway, "32:333333", slug="FAN")
    fan_dev._last_msg_dtm = dt.now(UTC) - td(minutes=10)
    mock_gateway.device_registry.devices = [fan_dev]
    mock_gateway.device_registry.device_by_id = {fan_dev.id: fan_dev}

    poller.update_device_tasks(fan_dev)
    task = poller._tasks[("32:333333", Code._10E0)]
    task.next_due = dt.now(UTC) - td(seconds=1)
    # Defer 10D0 so only 10E0 is due
    poller._tasks[("32:333333", Code._10D0)].next_due = dt.now(UTC) + td(
        hours=12
    )

    # Dispatch initial poll at t=0
    processed = await poller.poll_due_commands()
    assert processed == 1

    # Sleep interval must wake at retry_interval (~120 s), not 300 s
    sleep_secs = poller._calculate_next_sleep_interval()
    assert sleep_secs <= INTERVAL_FAN_KEEP_ALIVE_RETRY
    assert sleep_secs > INTERVAL_FAN_KEEP_ALIVE_RETRY - 5

    # Simulate 120 s passing without an answer: waking at retry_interval
    # pulls next_due forward and dispatches the retry in the same cycle
    # without counting a missed poll.
    assert task.last_polled is not None
    task.last_polled = dt.now(UTC) - td(seconds=INTERVAL_FAN_KEEP_ALIVE_RETRY)
    task.next_due = task.last_polled + td(seconds=INTERVAL_FAN_KEEP_ALIVE)

    processed_retry = await poller.poll_due_commands()
    assert processed_retry == 1
    assert fan_dev.consecutive_missed_polls == 0
