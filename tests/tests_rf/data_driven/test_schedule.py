#!/usr/bin/env python3
"""RAMSES RF - Test the Schedule functions and FSM state machine."""

import json
from copy import deepcopy
from pathlib import Path, PurePath
from typing import Final, cast
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from ramses_rf import exceptions as exc
from ramses_rf.const import (
    HW,
    SZ_ENABLED,
    SZ_FRAGMENT,
    SZ_FRAGMENT_NUMBER,
    SZ_HEAT_SETPOINT,
    SZ_SCHEDULE,
    SZ_SWITCHPOINTS,
    SZ_TIME_OF_DAY,
    SZ_TOTAL_FRAGMENTS,
    SZ_ZONE_IDX,
    SZ_ZONE_INDEX,
    Code,
)
from ramses_rf.messages import Message
from ramses_rf.models import ScheduleState, StateUpdatedEvent
from ramses_rf.payloads.heating import ScheduleSwitchpointPayload
from ramses_rf.systems.schedule import (
    DaySchedule,
    Schedule,
    ScheduleData,
    ScheduleIsFaulted,
    ScheduleIsIdle,
    ScheduleIsStale,
    ScheduleIsSynchronised,
    ScheduleStateEnum,
    Switchpoint,
    fragments_to_full_schedule,
    full_schedule_to_fragments,
)
from ramses_rf.typing import PayloadT, SwitchPointZon, WeeklyScheduleDict

from .helpers import TEST_DIR

WORK_DIR = f"{TEST_DIR}/schedules"

VALID_FULL_SCHEDULE: Final[WeeklyScheduleDict] = {
    "zone_index": "00",
    "schedule": [
        {
            "day_of_week": 0,
            "switchpoints": [{"time_of_day": "06:00", "heat_setpoint": 21.0}],
        }
    ],
}
VALID_FRAGMENT_HEX: Final[str] = full_schedule_to_fragments(
    VALID_FULL_SCHEDULE
)[0]


def pytest_generate_tests(metafunc: pytest.Metafunc) -> None:
    def id_fnc(param: Path) -> str:
        return PurePath(param).name

    if "dir_name" in metafunc.fixturenames:
        folders = [
            f
            for f in Path(WORK_DIR).iterdir()
            if f.is_dir() and f.name[:1] != "_"
        ]
        metafunc.parametrize("dir_name", folders, ids=id_fnc)


async def test_schedule_helpers(dir_name: Path) -> None:
    """Compare the schedule helpers are consistent and have symmetry."""

    # Arrange
    with open(f"{dir_name}/schedule.json") as f:
        schedule = json.load(f)

    new_schedule = deepcopy(schedule)

    # Act & Assert
    if "zone_index" in schedule:
        schedule[SZ_ZONE_INDEX] = schedule.pop("zone_index")
    if "zone_index" in new_schedule:
        new_schedule[SZ_ZONE_INDEX] = new_schedule.pop("zone_index")

    ScheduleData.from_dict(schedule)
    if schedule[SZ_ZONE_INDEX] == "HW":
        schedule[SZ_ZONE_INDEX] = "00"

    assert schedule == fragments_to_full_schedule(
        full_schedule_to_fragments(schedule)
    )

    if new_schedule[SZ_ZONE_INDEX] == "HW":
        new_schedule[SZ_ZONE_INDEX] = "00"
        new_schedule[SZ_SCHEDULE][-1][SZ_SWITCHPOINTS][-1][SZ_ENABLED] = not (
            schedule[SZ_SCHEDULE][-1][SZ_SWITCHPOINTS][-1][SZ_ENABLED]
        )
    else:
        new_schedule[SZ_SCHEDULE][-1][SZ_SWITCHPOINTS][-1][
            SZ_HEAT_SETPOINT
        ] = (
            schedule[SZ_SCHEDULE][-1][SZ_SWITCHPOINTS][-1][SZ_HEAT_SETPOINT]
            + 1
        )

    # These fixture mutations alter the first fragment. Fragment refreshing
    # must not rely upon this being true for every possible schedule edit.
    assert (
        full_schedule_to_fragments(new_schedule)[0]
        != (full_schedule_to_fragments(schedule)[0])
    )


def _multi_fragment_zone_schedule(heat_setpoint: float) -> WeeklyScheduleDict:
    """Return a valid multi-fragment zone schedule for refresh tests."""
    return {
        SZ_ZONE_INDEX: "00",
        SZ_SCHEDULE: [
            {
                "day_of_week": day,
                SZ_SWITCHPOINTS: [
                    {SZ_TIME_OF_DAY: "06:00", SZ_HEAT_SETPOINT: 21.0},
                    {SZ_TIME_OF_DAY: "08:00", SZ_HEAT_SETPOINT: 18.0},
                    {SZ_TIME_OF_DAY: "17:00", SZ_HEAT_SETPOINT: 21.0},
                    {
                        SZ_TIME_OF_DAY: "22:00",
                        SZ_HEAT_SETPOINT: heat_setpoint,
                    },
                ],
            }
            for day in range(7)
        ],
    }


def _fragment_payloads(schedule: WeeklyScheduleDict) -> list[PayloadT]:
    """Return wire-shaped fragment payloads for a schedule dictionary."""
    fragments = full_schedule_to_fragments(schedule)
    return [
        {
            SZ_ZONE_INDEX: str(schedule[SZ_ZONE_INDEX]),
            SZ_FRAGMENT_NUMBER: number,
            SZ_TOTAL_FRAGMENTS: len(fragments),
            SZ_FRAGMENT: fragment,
        }
        for number, fragment in enumerate(fragments, 1)
    ]


def _populate_schedule_cache(
    sched: Schedule, payloads: list[PayloadT], version: int
) -> None:
    """Populate a schedule cache as though all fragments were fetched."""
    sched._payload_set = deepcopy(payloads)
    sched._full_schedule = fragments_to_full_schedule(
        payload[SZ_FRAGMENT] for payload in payloads
    )
    sched._global_version = version
    sched._schedule_version = version
    sched._set_state(ScheduleIsSynchronised)


def _last_day_switchpoint(sched: Schedule) -> SwitchPointZon:
    """Return the last day switchpoint from the decoded cache."""
    schedule = sched.schedule
    assert schedule is not None
    return cast(SwitchPointZon, schedule[6][SZ_SWITCHPOINTS][-1])


@pytest.mark.asyncio
async def test_force_io_fetches_every_fragment_despite_synced_cache() -> None:
    """Verify force_io performs a full fragment read, not only RQ|0006."""
    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_00"
    mock_zone.index = "00"
    sched = Schedule(mock_zone)

    payloads = _fragment_payloads(_multi_fragment_zone_schedule(21.0))
    assert len(payloads) > 1
    _populate_schedule_cache(sched, payloads, 7)

    requested: list[int] = []

    async def fetch_fragment(
        frag_num: int, frag_set_size: int = 0
    ) -> PayloadT:
        requested.append(frag_num)
        return deepcopy(payloads[frag_num - 1])

    # Act
    with (
        patch.object(
            sched.tcs,
            "_schedule_version",
            new=AsyncMock(return_value=(7, True)),
        ),
        patch.object(sched, "_fetch_fragment", new=fetch_fragment),
    ):
        result = await sched.get_schedule(force_io=True)

    # Assert
    assert requested == list(range(1, len(payloads) + 1))
    assert result is not None
    assert _last_day_switchpoint(sched)[SZ_HEAT_SETPOINT] == 21.0
    assert sched.state == ScheduleStateEnum.SYNCHRONISED


@pytest.mark.asyncio
async def test_force_io_version_conflict_is_not_published() -> None:
    """Verify a version change during a fresh read is not published."""
    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_00"
    mock_zone.index = "00"
    sched = Schedule(mock_zone)

    old_payloads = _fragment_payloads(_multi_fragment_zone_schedule(18.0))
    new_payloads = _fragment_payloads(_multi_fragment_zone_schedule(21.0))
    _populate_schedule_cache(sched, old_payloads, 7)

    requested: list[int] = []

    async def fetch_fragment(
        frag_num: int, frag_set_size: int = 0
    ) -> PayloadT:
        requested.append(frag_num)
        return deepcopy(new_payloads[frag_num - 1])

    version_mock = AsyncMock(side_effect=[(7, True), (8, True)])

    # Act & Assert
    with (
        patch.object(
            sched.tcs,
            "_schedule_version",
            new=version_mock,
        ),
        patch.object(sched, "_fetch_fragment", new=fetch_fragment),
        pytest.raises(exc.ScheduleFlowError),
    ):
        await sched.get_schedule(force_io=True)

    assert requested == list(range(1, len(new_payloads) + 1))
    assert sched.state == ScheduleStateEnum.STALE
    assert sched._global_version == 8
    assert sched._schedule_version == 7
    assert sched._payload_set == old_payloads
    assert _last_day_switchpoint(sched)[SZ_HEAT_SETPOINT] == 18.0


@pytest.mark.asyncio
async def test_force_io_failure_preserves_previous_cache() -> None:
    """Verify a failed fresh read does not destroy the previous cache."""
    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_00"
    mock_zone.index = "00"
    sched = Schedule(mock_zone)

    payloads = _fragment_payloads(_multi_fragment_zone_schedule(21.0))
    _populate_schedule_cache(sched, payloads, 7)

    # Act & Assert
    with (
        patch.object(
            sched.tcs,
            "_schedule_version",
            new=AsyncMock(return_value=(7, True)),
        ),
        patch.object(
            sched,
            "_fetch_fragment",
            new=AsyncMock(side_effect=TimeoutError("Mock timeout")),
        ),
        patch("asyncio.sleep", new_callable=AsyncMock),
        pytest.raises(exc.ScheduleFlowError),
    ):
        await sched.get_schedule(force_io=True)

    assert sched.state == ScheduleStateEnum.FAULTED
    assert sched._payload_set == payloads
    assert _last_day_switchpoint(sched)[SZ_HEAT_SETPOINT] == 21.0


@pytest.mark.asyncio
async def test_version_change_fetches_every_fragment() -> None:
    """Verify a version change does not reuse stale later fragments."""
    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_00"
    mock_zone.index = "00"
    sched = Schedule(mock_zone)

    old_payloads = _fragment_payloads(_multi_fragment_zone_schedule(18.0))
    new_payloads = _fragment_payloads(_multi_fragment_zone_schedule(21.0))
    assert len(new_payloads) > 1
    _populate_schedule_cache(sched, old_payloads, 7)

    requested: list[int] = []

    async def fetch_fragment(
        frag_num: int, frag_set_size: int = 0
    ) -> PayloadT:
        requested.append(frag_num)
        return deepcopy(new_payloads[frag_num - 1])

    # Act
    with (
        patch.object(
            sched.tcs,
            "_schedule_version",
            new=AsyncMock(return_value=(8, True)),
        ),
        patch.object(sched, "_fetch_fragment", new=fetch_fragment),
    ):
        result = await sched.get_schedule()

    # Assert
    assert requested == list(range(1, len(new_payloads) + 1))
    assert result is not None
    assert _last_day_switchpoint(sched)[SZ_HEAT_SETPOINT] == 21.0
    assert sched.version == 8
    assert sched.state == ScheduleStateEnum.SYNCHRONISED


@pytest.mark.asyncio
async def test_unchanged_version_uses_synchronised_cache_by_default() -> None:
    """Verify default reads retain the existing cache optimization."""
    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_00"
    mock_zone.index = "00"
    sched = Schedule(mock_zone)

    payloads = _fragment_payloads(_multi_fragment_zone_schedule(21.0))
    _populate_schedule_cache(sched, payloads, 7)
    mock_fetch = AsyncMock()

    # Act
    with (
        patch.object(
            sched.tcs,
            "_schedule_version",
            new=AsyncMock(return_value=(7, True)),
        ),
        patch.object(sched, "_fetch_fragment", new=mock_fetch),
    ):
        result = await sched.get_schedule()

    # Assert
    mock_fetch.assert_not_called()
    assert result is not None
    assert _last_day_switchpoint(sched)[SZ_HEAT_SETPOINT] == 21.0


@pytest.mark.asyncio
async def test_schedule_fsm_initial_state() -> None:
    """Verify that Schedule initializes in ScheduleIsIdle state."""

    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_00"
    mock_zone.index = "00"

    # Act
    sched = Schedule(mock_zone)

    # Assert
    assert sched.state == ScheduleStateEnum.IDLE
    assert isinstance(sched._state, ScheduleIsIdle)


@pytest.mark.asyncio
async def test_schedule_fsm_fetch_state_transitions() -> None:
    """Verify state transitions during a successful schedule fetch."""

    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_00"
    mock_zone.index = "00"

    sched = Schedule(mock_zone)

    # Act & Assert
    with (
        patch.object(
            sched.tcs,
            "_schedule_version",
            new=AsyncMock(return_value=(1, True)),
        ),
        patch.object(
            sched,
            "_fetch_fragment",
            new=AsyncMock(
                return_value={
                    "zone_index": "00",
                    "frag_number": 1,
                    "total_frags": 1,
                    "fragment": VALID_FRAGMENT_HEX,
                }
            ),
        ),
    ):
        await sched.get_schedule(force_io=True)

    assert sched.state == ScheduleStateEnum.SYNCHRONISED
    assert isinstance(sched._state, ScheduleIsSynchronised)


@pytest.mark.asyncio
async def test_schedule_fsm_fetch_exponential_backoff() -> None:
    """Verify exponential backoff sleep occurs on fragment fetch retries."""

    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_00"
    mock_zone.index = "00"

    sched = Schedule(mock_zone)

    # Fail once with TimeoutError, then succeed with a valid fragment
    mock_fetch = AsyncMock(
        side_effect=[
            TimeoutError("Mock timeout"),
            {
                "zone_index": "00",
                "frag_number": 1,
                "total_frags": 1,
                "fragment": VALID_FRAGMENT_HEX,
            },
        ]
    )

    # Act & Assert
    with (
        patch.object(
            sched.tcs,
            "_schedule_version",
            new=AsyncMock(return_value=(1, True)),
        ),
        patch.object(sched, "_fetch_fragment", new=mock_fetch),
        patch("asyncio.sleep", new_callable=AsyncMock) as mock_sleep,
    ):
        await sched.get_schedule(force_io=True)

    mock_sleep.assert_called_once_with(0.5)
    assert sched.state == ScheduleStateEnum.SYNCHRONISED


@pytest.mark.asyncio
async def test_schedule_fsm_max_attempts_fault() -> None:
    """Verify transition to ScheduleIsFaulted when max attempts fail."""

    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_00"
    mock_zone.index = "00"

    sched = Schedule(mock_zone)

    # Act & Assert
    with (
        patch.object(
            sched.tcs,
            "_schedule_version",
            new=AsyncMock(return_value=(1, True)),
        ),
        patch.object(
            sched,
            "_fetch_fragment",
            new=AsyncMock(side_effect=TimeoutError("Mock timeout")),
        ),
        patch("asyncio.sleep", new_callable=AsyncMock),
        pytest.raises(exc.ScheduleFlowError),
    ):
        await sched.get_schedule(force_io=True)

    assert sched.state == ScheduleStateEnum.FAULTED
    assert isinstance(sched._state, ScheduleIsFaulted)


@pytest.mark.asyncio
async def test_schedule_handle_msg_version_change() -> None:
    """Verify version 0006 packet transitions state from SYNCHRONISED to STALE."""

    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_00"
    mock_zone.index = "00"

    sched = Schedule(mock_zone)
    sched._set_state(ScheduleIsSynchronised)
    sched._schedule_version = 1

    mock_msg = MagicMock(spec=Message)
    mock_msg.code = Code._0006
    mock_msg.payload = {"change_counter": 2}

    # Act
    sched.process_schedule_msg(mock_msg)

    # Assert
    assert sched.state == ScheduleStateEnum.STALE
    assert isinstance(sched._state, ScheduleIsStale)


@pytest.mark.asyncio
async def test_schedule_apply_state_update_cqrs() -> None:
    """Verify state update event hydrates zone.schedule_state directly."""

    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_00"
    mock_zone.index = "00"
    mock_zone.schedule_state = None

    sched = Schedule(mock_zone)
    mock_state = MagicMock(spec=ScheduleState)
    mock_event = MagicMock(spec=StateUpdatedEvent)
    mock_event.state = mock_state

    # Act
    sched.apply_state_update(mock_event)

    # Assert
    assert mock_zone.schedule_state == mock_state


def test_switchpoint_dataclass_valid() -> None:
    """Verify valid Switchpoint dataclass creation and invariants."""
    # Arrange & Act
    sp1 = Switchpoint(time_of_day="06:00", heat_setpoint=21.0)
    sp2 = Switchpoint(time_of_day="22:30", enabled=True)

    # Assert
    assert sp1.time_of_day == "06:00"
    assert sp1.heat_setpoint == 21.0
    assert sp1.enabled is None

    assert sp2.time_of_day == "22:30"
    assert sp2.heat_setpoint is None
    assert sp2.enabled is True

    # Immutability
    with pytest.raises(AttributeError):
        sp1.heat_setpoint = 22.0  # type: ignore[misc]


def test_switchpoint_dataclass_invalid() -> None:
    """Verify Switchpoint validation errors for invalid times and setpoints."""
    # Invalid time formats
    with pytest.raises(ValueError, match="Invalid time format"):
        Switchpoint(time_of_day="25:00", heat_setpoint=21.0)

    with pytest.raises(ValueError, match="Invalid time format"):
        Switchpoint(time_of_day="6:00", heat_setpoint=21.0)

    # 5-minute quantization constraint
    with pytest.raises(ValueError, match="must be in 5-minute intervals"):
        Switchpoint(time_of_day="06:03", heat_setpoint=21.0)

    # Out of range setpoint
    with pytest.raises(ValueError, match="Out of range heat_setpoint"):
        Switchpoint(time_of_day="06:00", heat_setpoint=4.0)

    with pytest.raises(ValueError, match="Out of range heat_setpoint"):
        Switchpoint(time_of_day="06:00", heat_setpoint=36.0)


def test_day_schedule_dataclass_validation() -> None:
    """Verify DaySchedule validation for day of week and switchpoint array."""
    sp = Switchpoint(time_of_day="06:00", heat_setpoint=21.0)

    # Valid DaySchedule
    day_sched = DaySchedule(day_of_week=0, switchpoints=(sp,))
    assert day_sched.day_of_week == 0

    # Invalid day of week (< 0 or > 6)
    with pytest.raises(ValueError, match="Invalid day_of_week"):
        DaySchedule(day_of_week=7, switchpoints=(sp,))

    with pytest.raises(ValueError, match="Invalid day_of_week"):
        DaySchedule(day_of_week=-1, switchpoints=(sp,))

    # Empty switchpoints
    with pytest.raises(ValueError, match="cannot be empty"):
        DaySchedule(day_of_week=0, switchpoints=())


def test_schedule_data_dataclass_validation_and_dict_conversion() -> None:
    """Verify ScheduleData validation, from_dict parsing, and to_dict serialization."""
    raw_schedule = {
        SZ_ZONE_IDX: HW,
        SZ_SCHEDULE: [
            {
                "day_of_week": 0,
                SZ_SWITCHPOINTS: [{SZ_TIME_OF_DAY: "06:00", SZ_ENABLED: True}],
            }
        ],
    }

    # Act
    sched_data = ScheduleData.from_dict(raw_schedule)

    # Assert
    assert sched_data.zone_index == HW
    assert len(sched_data.days) == 1
    assert sched_data.days[0].day_of_week == 0
    assert sched_data.days[0].switchpoints[0].enabled is True

    # Round-trip serialization
    serialized = sched_data.to_dict()
    assert serialized[SZ_ZONE_IDX] == HW
    sp_dict = serialized[SZ_SCHEDULE][0][SZ_SWITCHPOINTS][0]
    assert isinstance(sp_dict, dict)
    assert sp_dict.get(SZ_ENABLED) is True

    # Invalid zone index
    with pytest.raises(ValueError, match="Invalid zone_index"):
        ScheduleData(zone_index="INVALID", days=sched_data.days)


def test_schedule_switchpoint_payload_from_switchpoint() -> None:
    """Verify ScheduleSwitchpointPayload.from_switchpoint factory method."""
    # Zone switchpoint
    sp1 = ScheduleSwitchpointPayload.from_switchpoint(
        zone_index="01",
        day_of_week=0,
        time_of_day_mins=360,
        setpoint=21.0,
    )
    assert sp1.zone_index == 1
    assert sp1.day_of_week == 0
    assert sp1.time_of_day_mins == 360
    assert sp1.setpoint_value == 2100

    # DHW switchpoint
    sp2 = ScheduleSwitchpointPayload.from_switchpoint(
        zone_index="HW",
        day_of_week=1,
        time_of_day_mins=480,
        setpoint=True,
    )
    assert sp2.zone_index == 0xFA
    assert sp2.day_of_week == 1
    assert sp2.time_of_day_mins == 480
    assert sp2.setpoint_value == 1


def test_schedule_normalise_and_validate_with_list() -> None:
    """Verify _normalise_and_validate accepts pure WeeklySchedule list."""
    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_01"
    mock_zone.index = "01"
    sched = Schedule(mock_zone)

    schedule_list = [
        {
            "day_of_week": 0,
            SZ_SWITCHPOINTS: [
                {SZ_TIME_OF_DAY: "06:30", SZ_HEAT_SETPOINT: 21.0}
            ],
        }
    ]

    # Act
    result = sched._normalise_and_validate(schedule_list)

    # Assert
    assert result[SZ_ZONE_INDEX] == "01"
    assert result[SZ_SCHEDULE] == schedule_list


def test_schedule_normalise_and_validate_with_full_dict() -> None:
    """Verify _normalise_and_validate accepts full WeeklyScheduleDict."""
    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_01"
    mock_zone.index = "01"
    sched = Schedule(mock_zone)

    schedule_dict = {
        SZ_ZONE_INDEX: "01",
        SZ_SCHEDULE: [
            {
                "day_of_week": 0,
                SZ_SWITCHPOINTS: [
                    {SZ_TIME_OF_DAY: "06:30", SZ_HEAT_SETPOINT: 21.0}
                ],
            }
        ],
    }

    # Act
    result = sched._normalise_and_validate(schedule_dict)

    # Assert
    assert result[SZ_ZONE_INDEX] == "01"
    assert result[SZ_SCHEDULE] == schedule_dict[SZ_SCHEDULE]


def test_schedule_normalise_and_validate_with_schedule_key_dict() -> None:
    """Verify _normalise_and_validate accepts dict without zone_index."""
    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_01"
    mock_zone.index = "01"
    sched = Schedule(mock_zone)

    schedule_dict = {
        SZ_SCHEDULE: [
            {
                "day_of_week": 0,
                SZ_SWITCHPOINTS: [
                    {SZ_TIME_OF_DAY: "07:00", SZ_HEAT_SETPOINT: 20.5}
                ],
            }
        ]
    }

    # Act
    result = sched._normalise_and_validate(schedule_dict)

    # Assert
    assert result[SZ_ZONE_INDEX] == "01"
    assert result[SZ_SCHEDULE] == schedule_dict[SZ_SCHEDULE]


def test_schedule_normalise_and_validate_dhw_dict() -> None:
    """Verify _normalise_and_validate handles DHW HW index translation."""
    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = f"01:123456_{HW}"
    mock_zone.index = HW
    sched = Schedule(mock_zone)

    schedule_dict = {
        SZ_ZONE_INDEX: HW,
        SZ_SCHEDULE: [
            {
                "day_of_week": 0,
                SZ_SWITCHPOINTS: [{SZ_TIME_OF_DAY: "06:00", SZ_ENABLED: True}],
            }
        ],
    }

    # Act
    result = sched._normalise_and_validate(schedule_dict)

    # Assert
    assert result[SZ_ZONE_INDEX] == "00"
    assert result[SZ_ZONE_IDX] == "00"
    sp_dict = result[SZ_SCHEDULE][0][SZ_SWITCHPOINTS][0]
    assert isinstance(sp_dict, dict)
    assert sp_dict.get(SZ_ENABLED) is True


def test_schedule_normalise_and_validate_mismatched_index() -> None:
    """Verify _normalise_and_validate rejects mismatched zone index."""
    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_01"
    mock_zone.index = "01"
    sched = Schedule(mock_zone)

    schedule_dict = {
        SZ_ZONE_INDEX: "02",
        SZ_SCHEDULE: [
            {
                "day_of_week": 0,
                SZ_SWITCHPOINTS: [
                    {SZ_TIME_OF_DAY: "06:30", SZ_HEAT_SETPOINT: 21.0}
                ],
            }
        ],
    }

    # Act & Assert
    with pytest.raises(exc.ScheduleError, match="Zone index mismatch"):
        sched._normalise_and_validate(schedule_dict)


@pytest.mark.asyncio
async def test_schedule_set_schedule_accepts_dictionary() -> None:
    """Verify set_schedule accepts a dictionary and sends fragments."""
    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_01"
    mock_zone.index = "01"
    sched = Schedule(mock_zone)

    schedule_dict = {
        SZ_ZONE_INDEX: "01",
        SZ_SCHEDULE: [
            {
                "day_of_week": 0,
                SZ_SWITCHPOINTS: [
                    {SZ_TIME_OF_DAY: "06:30", SZ_HEAT_SETPOINT: 21.0}
                ],
            }
        ],
    }

    # Act
    with (
        patch.object(
            sched, "_send_fragment", new=AsyncMock(return_value=None)
        ) as mock_send,
        patch.object(
            sched.tcs,
            "_schedule_version",
            new=AsyncMock(return_value=(2, True)),
        ),
    ):
        result = await sched.set_schedule(schedule_dict)

    # Assert
    assert mock_send.called
    assert result == schedule_dict[SZ_SCHEDULE]
    assert sched.state == ScheduleStateEnum.SYNCHRONISED


def test_switchpoint_byte0_dhw_vs_zone() -> None:
    """Verify byte 0 of packed switchpoints discriminates DHW from zone records.

    Controllers reject DHW schedule writes whose records carry byte 0 = 0x00;
    every record in controller-generated DHW blobs carries 0x01, while zone
    records carry 0x00. See https://github.com/ramses-rf/ramses_cc/issues/1427
    """
    # Arrange
    dhw_schedule: WeeklyScheduleDict = {
        SZ_ZONE_INDEX: "00",
        SZ_SCHEDULE: [
            {
                "day_of_week": 0,
                SZ_SWITCHPOINTS: [
                    {SZ_TIME_OF_DAY: "06:30", SZ_ENABLED: True},
                    {SZ_TIME_OF_DAY: "08:30", SZ_ENABLED: False},
                ],
            }
        ],
    }
    zone_schedule: WeeklyScheduleDict = {
        SZ_ZONE_INDEX: "01",
        SZ_SCHEDULE: [
            {
                "day_of_week": 0,
                SZ_SWITCHPOINTS: [
                    {SZ_TIME_OF_DAY: "06:30", SZ_HEAT_SETPOINT: 21.0}
                ],
            }
        ],
    }

    # Act: decompress the blobs back into raw 20-byte records
    import zlib

    def first_record(schedule: WeeklyScheduleDict) -> bytes:
        frags = full_schedule_to_fragments(schedule)
        blob = zlib.decompress(bytes.fromhex("".join(frags)), 14)
        return blob[:20]

    dhw_rec = first_record(dhw_schedule)
    zone_rec = first_record(zone_schedule)

    # Assert
    assert dhw_rec[0] == 0x01, (
        "DHW switchpoint record must carry byte 0 = 0x01"
    )
    assert zone_rec[0] == 0x00, (
        "zone switchpoint record must carry byte 0 = 0x00"
    )

    # the DHW record matches the controller's own record layout byte-for-byte
    # (excepting the trailing reserved bytes, which controllers do not validate)
    assert (
        dhw_rec[:18].hex() == "010000000000000000000000860100000100"
    )  # 06:30, on
    assert dhw_rec[12:14] == bytes([0x86, 0x01])  # 390 mins = 06:30

    # parsing must preserve the flag rather than discarding it as padding
    parsed = ScheduleSwitchpointPayload.from_bytes(dhw_rec)
    assert isinstance(parsed, ScheduleSwitchpointPayload)
    assert parsed.dhw_flag == 0x01
    assert parsed.to_bytes()[0] == 0x01

    parsed_zone = ScheduleSwitchpointPayload.from_bytes(zone_rec)
    assert isinstance(parsed_zone, ScheduleSwitchpointPayload)
    assert parsed_zone.dhw_flag == 0x00


@pytest.mark.asyncio
async def test_set_schedule_rejected_verdict_raises() -> None:
    """Verify a non-00 final write ack is treated as a write failure.

    The controller echoes written fragments but signals rejection in the
    final ack: the byte parsed as total_frags is a verdict (0x00 accept,
    e.g. 0xFF reject). A rejection must raise, must not mark the schedule
    synchronised, and must not cache the sent copy.
    See https://github.com/ramses-rf/ramses_cc/issues/1427
    """
    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_00"
    mock_zone.index = "00"
    sched = Schedule(mock_zone)

    schedule_dict = {
        SZ_ZONE_INDEX: "00",
        SZ_SCHEDULE: [
            {
                "day_of_week": 0,
                SZ_SWITCHPOINTS: [{SZ_TIME_OF_DAY: "06:30", SZ_ENABLED: True}],
            }
        ],
    }

    reject_reply = MagicMock(spec=Message)
    reject_reply.payload = {"total_fragments": 0xFF}

    # Act & Assert
    with (
        patch.object(
            sched, "_send_fragment", new=AsyncMock(return_value=reject_reply)
        ),
        patch.object(
            sched.tcs,
            "_schedule_version",
            new=AsyncMock(return_value=(2, True)),
        ),
        pytest.raises(exc.ScheduleFlowError, match="rejected"),
    ):
        await sched.set_schedule(schedule_dict)

    assert sched.state == ScheduleStateEnum.FAULTED
    assert sched._full_schedule.get(SZ_SCHEDULE) is None


@pytest.mark.asyncio
async def test_set_schedule_accepted_verdict_synchronised() -> None:
    """Verify a 00 final write ack is treated as success."""
    # Arrange
    mock_zone = MagicMock()
    mock_zone.id = "01:123456_00"
    mock_zone.index = "00"
    sched = Schedule(mock_zone)

    schedule_dict = {
        SZ_ZONE_INDEX: "00",
        SZ_SCHEDULE: [
            {
                "day_of_week": 0,
                SZ_SWITCHPOINTS: [{SZ_TIME_OF_DAY: "06:30", SZ_ENABLED: True}],
            }
        ],
    }

    # the parser maps a verdict byte of 0x00 onto total_fragments=None
    accept_reply = MagicMock(spec=Message)
    accept_reply.payload = {"total_fragments": None}

    # Act
    with (
        patch.object(
            sched, "_send_fragment", new=AsyncMock(return_value=accept_reply)
        ),
        patch.object(
            sched.tcs,
            "_schedule_version",
            new=AsyncMock(return_value=(2, True)),
        ),
    ):
        result = await sched.set_schedule(schedule_dict)

    # Assert
    assert result == schedule_dict[SZ_SCHEDULE]
    assert sched.state == ScheduleStateEnum.SYNCHRONISED


def test_schedule_monday_wraps() -> None:
    """Verify Evohome fragments are parsed into a valid schema with monday setpoint in day 0."""
    # Arrange
    fragments = (
        "68816DCC410A80201046E1A7A325AD5B77DA0EDA415CA86804D33F200C0FBF01C8CC7902D432F7B755",
        "83B27FAD7FE1E2DFBC0DC2C675D3376FA3B026AC096BC2266193B0A3DDCE6661B7FE0ED7C69CAB3501",
        "000F6B",
    )
    # Assert
    assert fragments_to_full_schedule(fragments) == {
        "zone_index": "05",
        "schedule": [
            {
                "day_of_week": 0,
                "switchpoints": [
                    {"time_of_day": "00:20", "heat_setpoint": 18.0},
                    {"time_of_day": "08:00", "heat_setpoint": 23.0},
                    {"time_of_day": "17:00", "heat_setpoint": 18.0},
                ],
            },
            {
                "day_of_week": 1,
                "switchpoints": [
                    {"time_of_day": "00:30", "heat_setpoint": 18.0},
                    {"time_of_day": "08:00", "heat_setpoint": 23.0},
                    {"time_of_day": "17:00", "heat_setpoint": 18.0},
                ],
            },
            {
                "day_of_week": 2,
                "switchpoints": [
                    {"time_of_day": "00:00", "heat_setpoint": 18.0},
                    {"time_of_day": "08:00", "heat_setpoint": 23.0},
                    {"time_of_day": "17:00", "heat_setpoint": 18.0},
                ],
            },
            {
                "day_of_week": 3,
                "switchpoints": [
                    {"time_of_day": "00:00", "heat_setpoint": 18.0},
                    {"time_of_day": "08:00", "heat_setpoint": 23.0},
                    {"time_of_day": "17:00", "heat_setpoint": 18.0},
                ],
            },
            {
                "day_of_week": 4,
                "switchpoints": [
                    {"time_of_day": "00:00", "heat_setpoint": 18.0},
                    {"time_of_day": "08:00", "heat_setpoint": 23.0},
                    {"time_of_day": "15:00", "heat_setpoint": 18.0},
                ],
            },
            {
                "day_of_week": 5,
                "switchpoints": [
                    {"time_of_day": "00:00", "heat_setpoint": 18.0}
                ],
            },
            {
                "day_of_week": 6,
                "switchpoints": [
                    {"time_of_day": "00:10", "heat_setpoint": 18.0}
                ],
            },
        ],
    }
