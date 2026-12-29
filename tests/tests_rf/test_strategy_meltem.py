"""Tests for the Meltem M-WRG strategy (ramses-rf issue 1407).

The payloads are frames captured from real M-WRG-S M units (10E0 model
``VMD-22RES22``) — analysis and validation by alexz707 in the issue.
"""

from typing import cast
from unittest.mock import MagicMock

import pytest

from ramses_rf.address import Address
from ramses_rf.commands.builders import build_dto
from ramses_rf.commands.core import Command as Intent
from ramses_rf.const import DevType
from ramses_rf.devices.hvac_ventilators import HvacVentilator
from ramses_rf.enums import Action
from ramses_rf.models import HvacState
from ramses_rf.payloads.hvac import (
    HvacFanModePayload,
    HvacFanRatePayload,
    HvacFilterChangePayload,
)
from ramses_rf.protocol.ramses import CODES_BY_DEV_SLUG
from ramses_rf.strategies import (
    IthoStrategy,
    MeltemStrategy,
    OrconStrategy,
    best_hvac_strategy,
    model_hvac_strategy,
)
from ramses_rf.strategies.meltem import (
    decode_22f4,
    is_meltem_model,
    recover_filter_days,
)
from ramses_tx.const import I_, RP, W_, Code
from ramses_tx.typing import DeviceIdT

FAN = "32:150093"
MODEL = "VMD-22RES22"


# --- selection --------------------------------------------------------------


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        (MODEL, True),
        (" vmd-22res22", True),
        ("VMD-15RMS86", False),
        (None, False),
    ],
)
def test_is_meltem_model(model: str | None, expected: bool) -> None:
    assert is_meltem_model(model) is expected


@pytest.mark.parametrize("scheme", [None, "orcon", "meltem"])
def test_meltem_model_selects_meltem_strategy(scheme: str | None) -> None:
    assert isinstance(
        best_hvac_strategy(FAN, scheme, model=MODEL), MeltemStrategy
    )


def test_explicit_other_scheme_wins_over_model() -> None:
    assert isinstance(
        best_hvac_strategy(FAN, "itho", model=MODEL), IthoStrategy
    )


def test_scheme_meltem_without_model() -> None:
    assert isinstance(best_hvac_strategy(FAN, "meltem"), MeltemStrategy)


def test_model_strategy_only_for_decisive_models() -> None:
    assert model_hvac_strategy("VMD-15RMS86") is None
    assert model_hvac_strategy(None) is None


def test_configured_strategy_from_model_without_scheme() -> None:
    """No _scheme: the 10E0 model alone selects Meltem (others stay None)."""
    gateway = MagicMock()
    fan = HvacVentilator(gateway, Address(cast(DeviceIdT, FAN)))
    assert isinstance(fan.get_configured_strategy(model=MODEL), MeltemStrategy)
    assert fan.get_configured_strategy(model="VMD-15RMS86") is None


# --- 22F4 -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "fan_mode", "fan_rate"),
    [
        ("00200000000000000000200000", "off", "off"),
        ("0060E400000000000000200000", "low", "low"),
        ("0060E500000000000000200000", "medium", "medium"),
        ("0060E600000000000000200000", "high", "high"),
        ("000000000060E3000000200000", "boost", "boost"),
        ("0060CC00000000000000200000", "manual", "40 m³/h"),
        ("0080CDC9000000000000200000", "supply_only", "50/10 m³/h"),
        ("0080C9CD000000000000200000", "extract_only", "10/50 m³/h"),
        ("00800000000000000000200000", "manual", "0/0 m³/h"),  # fans stopped
        ("00600000000000000000200000", "manual", "0 m³/h"),  # echo of 0/0
    ],
)
def test_decode_22f4(payload: str, fan_mode: str, fan_rate: str) -> None:
    assert decode_22f4(bytes.fromhex(payload)) == (fan_mode, fan_rate)


@pytest.mark.parametrize(
    "payload",
    [
        "0060",  # too short
        "0060AA00000000000000200000",  # unknown level code
        "00E0E400000000000000200000",  # unknown mode 7
    ],
)
def test_decode_22f4_unknown_layouts(payload: str) -> None:
    assert decode_22f4(bytes.fromhex(payload)) is None


def _quirk(
    code: Code, payload: dict[str, object], state: HvacState | None = None
) -> dict[str, object]:
    return dict(
        MeltemStrategy().apply_quirk(dict(payload), state or HvacState(), code)
    )


def test_22f4_quirk_replaces_orcon_names() -> None:
    parsed = HvacFanRatePayload.from_bytes(
        bytes.fromhex("00200000000000000000200000")
    ).to_dict()
    assert parsed["fan_mode"] == "paused"  # generic decode

    result = _quirk(Code._22F4, parsed)

    assert result["fan_mode"] == "off"
    assert result["fan_rate"] == "off"


def test_22f4_quirk_leaves_unknown_layout() -> None:
    parsed = HvacFanRatePayload.from_bytes(bytes.fromhex("0040E6")).to_dict()
    assert _quirk(Code._22F4, parsed)["fan_mode"] == parsed["fan_mode"]


def test_22f4_parser_passes_raw_block() -> None:
    parsed = HvacFanRatePayload.from_bytes(
        bytes.fromhex("0060E400000000000000200000")
    ).to_dict()
    assert parsed["_raw"] == "0060E400000000000000200000"


# --- mode commands (the seam) -----------------------------------------------


@pytest.mark.parametrize(
    ("fan_mode", "payload"),
    [
        ("off", "00200000000000000000200000"),
        ("low", "0060E400000000000000200000"),
        ("medium", "0060E500000000000000200000"),
        ("high", "0060E600000000000000200000"),
        ("boost", "000000000060E3000000200000"),
        ("supply_only", "0080CDC9000000000000200000"),
        ("extract_only", "0080C9CD000000000000200000"),
    ],
)
def test_build_set_fan_mode_renders_w_22f4(
    fan_mode: str, payload: str
) -> None:
    """The Meltem mode command is the W 22F4 block, not a 22F1/22F3 frame."""
    intent = Intent(
        src=Address("37:150093"),  # the bound remote, not the gateway
        dst=Address(FAN),
        action=Action.SET_FAN_MODE,
        data={"fan_mode": fan_mode, "strategy": MeltemStrategy()},
    )
    dto = build_dto(intent)
    assert (dto.verb, dto.code) == (W_, Code._22F4)
    assert dto.payload == payload


def test_build_set_fan_mode_manual_is_report_only() -> None:
    """``manual`` describes a foreign RF program — it can't be commanded."""
    intent = Intent(
        src=Address("37:150093"),
        dst=Address(FAN),
        action=Action.SET_FAN_MODE,
        data={"fan_mode": "manual", "strategy": MeltemStrategy()},
    )
    with pytest.raises(ValueError, match="not settable"):
        build_dto(intent)


def test_build_set_fan_mode_unknown_mode() -> None:
    intent = Intent(
        src=Address("37:150093"),
        dst=Address(FAN),
        action=Action.SET_FAN_MODE,
        data={"fan_mode": "bogus", "strategy": MeltemStrategy()},
    )
    with pytest.raises(ValueError):
        build_dto(intent)


# --- opcode tables ------------------------------------------------------------


def test_fan_accepts_22f1_status() -> None:
    """Meltem units send 22F1 as their own status frames."""
    assert I_ in CODES_BY_DEV_SLUG[DevType.FAN][Code._22F1]
    assert RP in CODES_BY_DEV_SLUG[DevType.FAN][Code._22F1]


def test_rem_accepts_22f4_mode_commands() -> None:
    """The bound remote writes the mode with W 22F4."""
    assert W_ in CODES_BY_DEV_SLUG[DevType.REM][Code._22F4]


# --- 22F1 -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "fan_mode"),
    [
        ("000006", "low"),
        ("000106", "medium"),
        ("000206", "high"),
        ("000406", "boost"),
    ],
)
def test_22f1_mode_frame_uses_meltem_names(
    payload: str, fan_mode: str
) -> None:
    parsed = HvacFanModePayload.from_bytes(bytes.fromhex(payload)).to_dict()
    result = _quirk(Code._22F1, parsed)
    # the ingestion remap uses the strategy's fan_modes for the index
    assert MeltemStrategy().fan_modes[str(result["_mode_index"])] == fan_mode


@pytest.mark.parametrize("payload", ["0011A9", "0031A9", "0002A9", "0009A9"])
def test_22f1_status_frame_carries_no_mode(payload: str) -> None:
    parsed = HvacFanModePayload.from_bytes(bytes.fromhex(payload)).to_dict()
    result = _quirk(Code._22F1, parsed)
    assert "fan_mode" not in result
    assert "_mode_index" not in result


# --- 31DA -------------------------------------------------------------------


def test_31da_off_replaces_previous_fan_info() -> None:
    state = HvacState(fan_info="speed 1, low")
    assert _quirk(Code._31DA, {"fan_info": "off"}, state)["fan_info"] == "off"


def test_31da_off_kept_by_orcon() -> None:
    """Other vendors keep treating "off" as a placeholder."""
    state = HvacState(fan_info="speed 1, low")
    result = OrconStrategy().apply_quirk(
        {"fan_info": "off"}, state, Code._31DA
    )
    assert result["fan_info"] == "speed 1, low"


# --- 10D0 -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "remaining", "lifetime"),
    [
        ("00FEFEC86F6F", 367, 367),  # right after a filter reset
        ("00FEFEC56A6F", 362, 367),
        ("00FEFEC3676F", 359, 367),
        ("00FEFEC4686F", 360, 367),
    ],
)
def test_10d0_filter_days(payload: str, remaining: int, lifetime: int) -> None:
    parsed = HvacFilterChangePayload.from_bytes(
        bytes.fromhex(payload)
    ).to_dict()
    assert "days_remaining" not in parsed  # bytes 1-2 are N/A

    result = _quirk(Code._10D0, parsed)

    assert result["days_remaining"] == remaining
    assert result["days_lifetime"] == lifetime


def test_10d0_standard_layout_keeps_its_days() -> None:
    """Bytes 4-5 are zero on standard frames — the real days in bytes 1-2
    must not be overwritten by the recovery."""
    parsed = HvacFilterChangePayload.from_bytes(
        bytes.fromhex("00B4B4C80000")
    ).to_dict()
    assert parsed["days_remaining"] == 0xB4

    result = _quirk(Code._10D0, parsed)

    assert result["days_remaining"] == 0xB4


def test_recover_filter_days_low_values() -> None:
    assert recover_filter_days(30, 180, 30 / 180) == (30, 180)


def test_recover_filter_days_high_bit() -> None:
    """Above 255 days the low bytes wrap — the high bit is recovered."""
    # 367 days: lsb 367 - 256 = 111 = 0x6F
    assert recover_filter_days(0x6F, 0x6F, 1.0) == (367, 367)


# --- requires_bound_remote (slice D) -----------------------------------------


def test_meltem_requires_bound_remote() -> None:
    assert MeltemStrategy().requires_bound_remote is True


def test_orcon_does_not_require_bound_remote() -> None:
    assert OrconStrategy().requires_bound_remote is False


def test_set_fan_mode_raises_without_bound_remote() -> None:
    """A Meltem write from the HGI is silently ignored by the hardware —
    the device layer must fail loudly instead of falling back to the HGI."""
    import asyncio

    from ramses_rf.exceptions import CommandInvalid

    gateway = MagicMock()
    fan = HvacVentilator(gateway, Address(cast(DeviceIdT, FAN)))
    fan.set_strategy(MeltemStrategy())

    with pytest.raises(CommandInvalid, match="bound remote"):
        asyncio.run(fan.set_fan_mode("low"))


def test_dispatcher_refuses_hgi_sourced_write_to_meltem() -> None:
    """Any W frame sourced from an 18: gateway address to a Meltem unit is
    refused centrally, whichever write path produced it."""
    from ramses_rf.commands.dispatcher import CommandDispatcher
    from ramses_rf.exceptions import CommandInvalid

    gateway = MagicMock()
    fan = HvacVentilator(gateway, Address(cast(DeviceIdT, FAN)))
    fan.set_strategy(MeltemStrategy())
    gateway.device_registry.device_by_id = {FAN: fan}

    dispatcher = CommandDispatcher(gateway)
    for data, action in (
        (
            {"fan_mode": "low", "strategy": MeltemStrategy()},
            Action.SET_FAN_MODE,
        ),
        ({"param_id": "31", "value": 30}, Action.SET_FAN_PARAM),
    ):
        intent = Intent(
            src=Address("18:000730"),  # the gateway itself
            dst=Address(FAN),
            action=action,
            data=data,
        )
        dto = build_dto(intent)
        assert str(dto.verb).strip() == "W"  # meltem writes are W frames
        with pytest.raises(CommandInvalid, match="bound remote"):
            dispatcher._enforce_bound_remote_write(intent, dto)


def test_dispatcher_allows_remote_sourced_write_to_meltem() -> None:
    from ramses_rf.commands.dispatcher import CommandDispatcher

    gateway = MagicMock()
    fan = HvacVentilator(gateway, Address(cast(DeviceIdT, FAN)))
    fan.set_strategy(MeltemStrategy())
    gateway.device_registry.device_by_id = {FAN: fan}

    dispatcher = CommandDispatcher(gateway)
    intent = Intent(
        src=Address("37:150093"),  # the bound remote — legitimate
        dst=Address(FAN),
        action=Action.SET_FAN_MODE,
        data={"fan_mode": "low", "strategy": MeltemStrategy()},
    )
    dto = build_dto(intent)
    dispatcher._enforce_bound_remote_write(intent, dto)  # no raise


def test_dispatcher_allows_hgi_sourced_write_to_orcon() -> None:
    """Units without the flag keep the current behaviour: HGI-sourced
    writes pass (default off, no behaviour change)."""
    from ramses_rf.commands.dispatcher import CommandDispatcher

    gateway = MagicMock()
    fan = HvacVentilator(gateway, Address(cast(DeviceIdT, FAN)))
    fan.set_strategy(OrconStrategy())
    gateway.device_registry.device_by_id = {FAN: fan}

    dispatcher = CommandDispatcher(gateway)
    intent = Intent(
        src=Address("18:000730"),
        dst=Address(FAN),
        action=Action.SET_FAN_PARAM,
        data={"param_id": "31", "value": 30},
    )
    dto = build_dto(intent)
    assert str(dto.verb).strip() == "W"  # a genuine write frame
    dispatcher._enforce_bound_remote_write(intent, dto)  # no raise


# --- free-airflow capability (slice E) ---------------------------------------


def test_airflow_capability_isinstance() -> None:
    from ramses_rf.strategies import AirflowControlStrategy

    assert isinstance(MeltemStrategy(), AirflowControlStrategy)
    assert not isinstance(OrconStrategy(), AirflowControlStrategy)


def test_airflow_limits() -> None:
    assert MeltemStrategy().airflow_limits == (10, 100, 10)


@pytest.mark.parametrize(
    ("supply", "extract", "payload"),
    [
        # both forms reproduce frames captured from real units
        (40, None, "0060CC00000000000000200000"),  # manual 40 m³/h capture
        (50, 10, "0080CDC9000000000000200000"),  # supply_only capture
        (10, 50, "0080C9CD000000000000200000"),  # extract_only capture
        (100, None, "0060D200000000000000200000"),  # max balanced
        (30, 30, "0060CB00000000000000200000"),  # equal → balanced form
    ],
)
def test_build_airflow_frame(
    supply: int, extract: int | None, payload: str
) -> None:
    verb, code, pl = MeltemStrategy().build_airflow_frame(supply, extract)
    assert (str(verb).strip(), str(code)) == ("W", Code._22F4)
    assert pl == payload


@pytest.mark.parametrize(
    ("supply", "extract"),
    [
        (45, None),  # off-step
        (5, None),  # below min
        (110, None),  # above max
        (50, 0),  # zero not validated against hardware
        (50, 105),  # extract off-range
    ],
)
def test_build_airflow_frame_rejects_invalid_flows(
    supply: int, extract: int | None
) -> None:
    with pytest.raises(ValueError, match="m³/h"):
        MeltemStrategy().build_airflow_frame(supply, extract)


def test_set_fan_airflow_intent_end_to_end() -> None:
    """The action round-trips through the builder registry."""
    intent = Intent(
        src=Address("37:150093"),
        dst=Address(FAN),
        action=Action.SET_FAN_AIRFLOW,
        data={
            "supply_flow": 50,
            "extract_flow": 10,
            "strategy": MeltemStrategy(),
        },
    )
    dto = build_dto(intent)
    assert str(dto.verb).strip() == "W"
    assert str(dto.code) == Code._22F4
    assert dto.payload == "0080CDC9000000000000200000"


def test_set_fan_airflow_requires_capability() -> None:
    intent = Intent(
        src=Address("37:150093"),
        dst=Address(FAN),
        action=Action.SET_FAN_AIRFLOW,
        data={"supply_flow": 50, "strategy": OrconStrategy()},
    )
    with pytest.raises(TypeError, match="AirflowControlStrategy"):
        build_dto(intent)


# --- protected 2411 parameters (slice F1) -------------------------------------


def test_meltem_factory_reset_param_is_protected() -> None:
    assert "5D" in MeltemStrategy().protected_params
    assert OrconStrategy().protected_params == frozenset()


def test_dispatcher_refuses_factory_reset_write() -> None:
    from ramses_rf.commands.dispatcher import CommandDispatcher
    from ramses_rf.exceptions import CommandInvalid

    gateway = MagicMock()
    fan = HvacVentilator(gateway, Address(cast(DeviceIdT, FAN)))
    fan.set_strategy(MeltemStrategy())
    gateway.device_registry.device_by_id = {FAN: fan}

    dispatcher = CommandDispatcher(gateway)
    for param_id in ("5D", "5d", "05D"):  # all normalisations refuse
        intent = Intent(
            src=Address("37:150093"),
            dst=Address(FAN),
            action=Action.SET_FAN_PARAM,
            data={"param_id": param_id, "value": 1},
        )
        with pytest.raises(CommandInvalid, match="protected 2411"):
            dispatcher._enforce_protected_param(intent)


def test_dispatcher_allows_unprotected_param_write() -> None:
    from ramses_rf.commands.dispatcher import CommandDispatcher

    gateway = MagicMock()
    fan = HvacVentilator(gateway, Address(cast(DeviceIdT, FAN)))
    fan.set_strategy(MeltemStrategy())
    gateway.device_registry.device_by_id = {FAN: fan}

    dispatcher = CommandDispatcher(gateway)
    intent = Intent(
        src=Address("37:150093"),
        dst=Address(FAN),
        action=Action.SET_FAN_PARAM,
        data={"param_id": "0D", "value": 50},  # LOW airflow — writable
    )
    dispatcher._enforce_protected_param(intent)  # no raise


# --- vendor 2411 tables (slices F2/F3) ----------------------------------------


def test_meltem_param_table_is_replacement_not_overlay() -> None:
    params = MeltemStrategy().fan_params
    assert params["0D"].description == "LOW (level I) airflow (m³/h)"
    assert (params["0D"].min_value, params["0D"].max_value) == (0, 100)
    assert params["09"].data_unit == "m³/h"
    assert "3E" not in params  # Orcon-only ID must not leak into Meltem
    assert "5D" not in params  # factory reset — protected, absent entirely


def test_orcon_param_table_is_unchanged_base() -> None:
    """Empty overlay: the vendor table IS the base table — no behaviour change."""
    from ramses_rf.models.hvac_schemas import _2411_PARAMS_SCHEMA

    assert OrconStrategy().fan_params == _2411_PARAMS_SCHEMA


def test_overlay_override_and_removal_mechanism() -> None:
    """The merge machinery: entries override, None removes."""
    from ramses_rf.models.hvac_schemas import FanParamInfo

    class ToyStrategy(OrconStrategy):
        _2411_param_overrides = {
            "3E": FanParamInfo("Toy exhaust", 0, 1, 0.1, "0F", "%"),
            "3F": None,
        }

    merged = ToyStrategy().fan_params
    assert merged["3E"].description == "Toy exhaust"
    assert "3F" not in merged
    assert "3D" in merged  # untouched base entries survive


def test_2411_description_reinterpreted_for_meltem() -> None:
    """Parse-time is context-free: a Kennzahl arrives mislabeled or bare —
    the post-parse quirk rewrites it from the vendor table (slice F3)."""
    result = _quirk(
        Code._2411, {"parameter": "0D", "description": "0D", "value": 50.0}
    )
    assert result["description"] == "LOW (level I) airflow (m³/h)"


def test_2411_description_not_rewritten_when_matching() -> None:
    """Idempotent: a correct description is left exactly as parsed."""
    correct = "LOW (level I) airflow (m³/h)"
    result = _quirk(
        Code._2411, {"parameter": "0D", "description": correct, "value": 50.0}
    )
    assert result["description"] == correct


def test_2411_orcon_description_noop() -> None:
    """Empty-overlay vendors: the rewrite is a provable no-op."""
    result = OrconStrategy().apply_quirk(
        {
            "parameter": "3E",
            "description": "Away mode Exhaust fan rate (%)",
            "value": 0.4,
        },
        HvacState(),
        Code._2411,
    )
    assert result["description"] == "Away mode Exhaust fan rate (%)"


def test_write_kennzahl_encodes_via_vendor_table() -> None:
    """Writes to Meltem params encode per the Kennzahl definition — the
    base table doesn't even know these IDs (slice F3 write path)."""
    intent = Intent(
        src=Address("37:150093"),
        dst=Address(FAN),
        action=Action.SET_FAN_PARAM,
        data={"param_id": "0D", "value": 50, "strategy": MeltemStrategy()},
    )
    dto = build_dto(intent)
    assert str(dto.verb).strip() == "W"
    assert str(dto.code) == Code._2411


def test_write_unknown_param_still_rejected() -> None:
    """Params in neither the vendor nor the base table stay unwritable."""
    intent = Intent(
        src=Address("37:150093"),
        dst=Address(FAN),
        action=Action.SET_FAN_PARAM,
        data={"param_id": "3E", "value": 0.4, "strategy": MeltemStrategy()},
    )
    with pytest.raises(ValueError, match="Unknown parameter"):
        build_dto(intent)
