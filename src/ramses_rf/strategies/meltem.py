"""RAMSES RF - Meltem HVAC strategy.

Meltem M-WRG ventilation units (e.g. M-WRG-S M) carry an Orcon RF module
(10E0 model ``VMD-22RES22``), so they bind like an Orcon FAN, but they
report and accept their state differently (ramses-rf issue 1407):

- The run-time mode is set with ``W 22F4`` (the block the Meltem app and
  the M-WRG-GW use).  22F1/22F3 commands are ignored; the unit only
  *sends* 22F1 itself, as a status, in its own coding.
- Writes (``W 22F4``, ``W 2411``, ``W 10D0``) are only accepted from a
  bound remote, not from the gateway's own ``18:`` address.
- 10D0 carries only the low bytes of the filter days (bytes 4-5); the
  days are recovered against the percent byte.

Protocol analysis and validation on three M-WRG-S M units by alexz707
(see the issue); strategy ported from his prototype onto the
mode-frame seam.
"""

from __future__ import annotations

import struct
from typing import Final

from ramses_rf.const import (
    SZ_FAN_INFO,
    SZ_FAN_MODE,
    SZ_FAN_RATE,
    SZ_REMAINING_DAYS,
    SZ_REMAINING_PERCENT,
)
from ramses_rf.models import HvacState
from ramses_rf.models.hvac_schemas import _2411_PARAMS_MELTEM, FanParamInfo
from ramses_rf.strategies.base import HvacStrategyBase
from ramses_rf.strategies.orcon import OrconStrategy
from ramses_rf.typing import SchemaT
from ramses_tx.const import Code, Verb

#: 10E0 model descriptions of Meltem M-WRG RF modules
MELTEM_MODELS: Final[frozenset[str]] = frozenset({"VMD-22RES22"})

# 22F4 block, as sent by the unit and accepted from a bound remote:
#
#   byte0     : 00
#   byte1     : mode << 5 (1 off, 2 sensor, 3 balanced, 4 unbalanced)
#   byte2     : supply (or balanced) level code
#   byte3     : extract level code (unbalanced only)
#   byte5/6   : intensive block (60 E3), with bytes 1-3 zero
#   byte10    : 20
#
# Level codes are 200 + m³/h / 10 (C9 = 10 ... D2 = 100 m³/h), or the
# presets E4/E5/E6 (LOW/MEDIUM/HIGH, the airflows of Kennzahl 13/14/15)
# and E3 (intensive, duration from Kennzahl 12).
_22F4_FMT: Final = ">7B"
_22F4_LEN: Final = 13

_MODE_OFF: Final = 1
_MODE_SENSOR: Final = 2
_MODE_BALANCED: Final = 3
_MODE_UNBALANCED: Final = 4

_CODE_INTENSIVE: Final = 0xE3
_CODE_INTENSIVE_MODE: Final = 0x60  # byte 5 of the intensive block
_PRESETS: Final[dict[int, str]] = {0xE4: "low", 0xE5: "medium", 0xE6: "high"}
_AIRFLOW_CODE_MIN: Final = 0xC9  # 10 m³/h
_AIRFLOW_CODE_MAX: Final = 0xD2  # 100 m³/h

# 22F1 frames sent by the unit: ``00 MM 06`` carries the mode, the second
# frame ``00 xx A9`` carries the preset airflow / program type, which is
# not a mode.
_22F1_STATUS_MAX: Final = "A9"

SZ_DAYS_LIFETIME: Final = "days_lifetime"  # as named by the 10D0 parser

#: W 22F4 payloads for the Meltem modes (sent from the bound remote)
_MELTEM_MODE_PAYLOADS: Final[dict[str, str]] = {
    "off": "00200000000000000000200000",
    "low": "0060E400000000000000200000",
    "medium": "0060E500000000000000200000",
    "high": "0060E600000000000000200000",
    "boost": "000000000060E3000000200000",
    "supply_only": "0080CDC9000000000000200000",
    "extract_only": "0080C9CD000000000000200000",
}

# The mode map serves two opposite directions for Meltem, and the unit
# breaks the symmetry most vendors have:
#
#   inbound   — the unit *reports* its state in 22F1 frames whose mode
#               byte uses its own coding: 00 low, 01 medium, 02 high,
#               04 intensive (boost), 06 any other RF-set program
#   outbound  — the unit is *commanded* with a 13-byte W 22F4 block, and
#               the set of commandable modes doesn't match the reported
#               ones at all:
#                 - off/supply_only/extract_only are commandable but never
#                   reported in 22F1 (the unit reports them inside its
#                   22F4 block instead)
#                 - "manual" (06) is observable but not commandable — it
#                   describes any RF-set program that isn't a switch
#                   preset, so it has no W 22F4 payload of its own
#
# So one hex-keyed table can't be both the true status coding and the
# true command set.  The resolution below: keys "00"-"06" carry the
# unit's real 22F1 status byte semantics, so reverse lookups of reported
# status decode to the right names; keys "20"+ are synthetic tokens for
# the command-only modes — collision-free by construction, since the
# unit only ever reports 00-06 in 22F1.  The keys are opaque identifiers
# anyway: the command path resolves a mode *name* to its key and hands
# the key to build_mode_frame, which maps it to a W 22F4 payload — the
# key itself never goes on the wire.
_MELTEM_MODE_MAP: Final[dict[str, str]] = {
    "00": "low",
    "01": "medium",
    "02": "high",
    "04": "boost",
    "06": "manual",
    "20": "off",
    "21": "supply_only",
    "22": "extract_only",
}


def is_meltem_model(model: str | None) -> bool:
    """Return True if a 10E0 model description is a Meltem RF module.

    :param model: The 10E0 ``description`` (e.g. ``"VMD-22RES22"``).
    :type model: str | None
    :returns: True for a known Meltem model.
    :rtype: bool
    """
    return isinstance(model, str) and model.strip().upper() in MELTEM_MODELS


def _airflow(code: int) -> int | None:
    """Return the airflow in m³/h of a 22F4 level code, if it is one."""
    if code == 0:
        return 0
    if _AIRFLOW_CODE_MIN <= code <= _AIRFLOW_CODE_MAX:
        return (code - 200) * 10
    return None


def decode_22f4(raw: bytes) -> tuple[str, str] | None:
    """Decode a Meltem 22F4 block into a fan mode and fan rate.

    ====================  ===============  ======================
    Payload               fan_mode         fan_rate
    ====================  ===============  ======================
    ``0020…``             ``off``          ``off``
    ``0060E4…``           ``low``          ``low``
    ``0060E5…``/``E6``    ``medium``/…     ``medium``/…
    ``0060CC…``           ``manual``       ``40 m³/h``
    ``0080CDC9…``         ``supply_only``  ``50/10 m³/h``
    ``0080C9CD…``         ``extract_only`` ``10/50 m³/h``
    ``000000000060E3…``   ``boost``        ``boost``
    ====================  ===============  ======================

    :param raw: The 13-byte 22F4 payload.
    :type raw: bytes
    :returns: ``(fan_mode, fan_rate)``, or None if the block isn't a
        Meltem layout.
    :rtype: tuple[str, str] | None
    """
    if len(raw) != _22F4_LEN:
        return None
    _hdr, mode_b, supply, extract, _pad, alt_mode, alt_code = (
        struct.unpack_from(_22F4_FMT, raw, 0)
    )
    if (mode_b, alt_mode, alt_code) == (
        0,
        _CODE_INTENSIVE_MODE,
        _CODE_INTENSIVE,
    ):
        return "boost", "boost"

    mode = mode_b >> 5
    if mode == _MODE_OFF:
        return "off", "off"
    if mode == _MODE_SENSOR:
        return "auto", "auto"
    if mode == _MODE_BALANCED:
        if preset := _PRESETS.get(supply):
            return preset, preset
        if (flow := _airflow(supply)) is not None:
            return "manual", f"{flow} m³/h"
        return None
    if mode == _MODE_UNBALANCED:
        supply_flow, extract_flow = _airflow(supply), _airflow(extract)
        if supply_flow is None or extract_flow is None:
            return None
        if supply_flow > extract_flow:
            name = "supply_only"
        elif extract_flow > supply_flow:
            name = "extract_only"
        else:
            name = "manual"
        return name, f"{supply_flow}/{extract_flow} m³/h"
    return None


def encode_airflow_22f4(supply_flow: int, extract_flow: int | None) -> str:
    """Encode a Meltem W 22F4 free-airflow block.

    Balanced airflow (``extract_flow`` None or equal to the supply)
    renders the mode-3 form (level in byte 2); unequal flows render the
    mode-4 unbalanced form (supply in byte 2, extract in byte 3).
    Flows are constrained to the validated level coding: 10-100 m³/h in
    steps of 10 (codes C9-D2).

    :param supply_flow: Supply airflow in m³/h.
    :type supply_flow: int
    :param extract_flow: Extract airflow in m³/h, or None for balanced.
    :type extract_flow: int | None
    :returns: The 13-byte payload as uppercase hex.
    :rtype: str
    :raises ValueError: If a flow is outside 10-100 m³/h or off-step.
    """
    flows = [
        supply_flow,
        extract_flow if extract_flow is not None else supply_flow,
    ]
    for flow in flows:
        if (
            not _AIRFLOW_CODE_MIN - 200 <= flow / 10 <= _AIRFLOW_CODE_MAX - 200
            or flow % 10
        ):
            raise ValueError(
                f"airflow must be 10-100 m³/h in steps of 10: {flow}"
            )

    block = bytearray(_22F4_LEN)
    if extract_flow is None or extract_flow == supply_flow:
        block[1] = _MODE_BALANCED << 5
        block[2] = 200 + supply_flow // 10
    else:
        block[1] = _MODE_UNBALANCED << 5
        block[2] = 200 + supply_flow // 10
        block[3] = 200 + extract_flow // 10
    block[10] = 0x20
    return block.hex().upper()


def recover_filter_days(
    remaining_lsb: int, lifetime_lsb: int, fraction: float
) -> tuple[int, int] | None:
    """Recover the filter days from the low bytes of a Meltem 10D0.

    The unit sends only the low byte of days remaining and of the filter
    interval (about one year, so both can exceed 255).  The missing high
    bit is the one that makes the pair agree with the remaining fraction
    (byte 3).  On a tie (e.g. at 100 %) the larger values win.

    :param remaining_lsb: Low byte of the days remaining.
    :type remaining_lsb: int
    :param lifetime_lsb: Low byte of the filter interval in days.
    :type lifetime_lsb: int
    :param fraction: Remaining fraction (0.0-1.0) from byte 3.
    :type fraction: float
    :returns: ``(days_remaining, days_lifetime)``, or None.
    :rtype: tuple[int, int] | None
    """
    best: tuple[float, int, int] | None = None
    for lifetime in (lifetime_lsb + 0x100, lifetime_lsb):
        for remaining in (remaining_lsb + 0x100, remaining_lsb):
            if lifetime <= 0 or remaining > lifetime:
                continue
            err = abs(remaining / lifetime - fraction)
            if best is None or err < best[0]:
                best = (err, remaining, lifetime)
    return (best[1], best[2]) if best else None


class MeltemStrategy(OrconStrategy):
    """Strategy for Meltem M-WRG ventilation units.

    Inherits the Orcon binding (the RF module is Orcon's) and replaces
    the mode decoding, the mode-command frame and the status quirks.
    """

    scheme = "meltem"
    # Writes (W 22F4, W 2411, W 10D0) are only accepted from a bound
    # remote, not from the gateway's own 18: address.
    requires_bound_remote = True
    # Kennzahl 93 (5D) is a factory reset — never write it.
    protected_params = frozenset({"5D"})
    _mode_map = _MELTEM_MODE_MAP
    _mode_max: str | None = None  # modes are not a 22F1 byte for commands
    _aliases: dict[str, str] = {}
    _boost_aliases: dict[str, str] = {}

    @property
    def fan_params(self) -> dict[str, FanParamInfo]:
        """The Meltem 2411 parameter set (Kennzahl in hex → definition).

        Replacement, not overlay: the Kennzahl namespace shares nothing
        with the Orcon-family percentage-parameter space, so the base
        table does not apply to these units at all.
        """
        return dict(_2411_PARAMS_MELTEM)

    @property
    def airflow_limits(self) -> tuple[int, int, int]:
        """Meltem level coding covers 10-100 m³/h in steps of 10."""
        return (10, 100, 10)

    def build_airflow_frame(
        self, supply_flow: int, extract_flow: int | None = None
    ) -> tuple[Verb, Code, str]:
        """Build the Meltem ``W 22F4`` free-airflow frame.

        Validated on M-WRG-S M units: balanced flows render the mode-3
        block (the ``manual`` form the unit itself reports), unequal
        flows the mode-4 unbalanced block (ramses-rf issue 1407).

        :param supply_flow: Supply airflow in m³/h (10-100, step 10).
        :type supply_flow: int
        :param extract_flow: Extract airflow in m³/h, or None for balanced.
        :type extract_flow: int | None
        :returns: ``(W_, Code._22F4, payload)`` for the airflow.
        :rtype: tuple[Verb, Code, str]
        :raises ValueError: If a flow is outside 10-100 m³/h or off-step.
        """
        return (
            Verb.W_,
            Code._22F4,
            encode_airflow_22f4(supply_flow, extract_flow),
        )

    def build_mode_frame(
        self,
        mode: str,
        *,
        index: str = "00",
        mode_max: str | None = None,
        legacy_format: bool = False,
    ) -> tuple[Verb, Code, str]:
        """Build the Meltem ``W 22F4`` mode frame (issue 1407).

        The run-time mode is set with the 22F4 block the Meltem app and
        the M-WRG-GW use — the unit ignores 22F1/22F3 commands.  ``mode``
        is the resolved token from this strategy's ``fan_modes`` map;
        ``manual`` is report-only and has no command frame.

        :param mode: Resolved mode token from ``fan_modes``.
        :type mode: str
        :param index: Unused for Meltem (the block carries no index).
        :type index: str
        :param mode_max: Unused for Meltem.
        :type mode_max: str | None
        :param legacy_format: Unused for Meltem.
        :type legacy_format: bool
        :returns: ``(W_, Code._22F4, payload)`` for the mode.
        :rtype: tuple[Verb, Code, str]
        :raises ValueError: If the mode has no command frame.
        """
        name = self._mode_map.get(mode, mode)
        if name not in _MELTEM_MODE_PAYLOADS:
            raise ValueError(
                f"fan_mode is not settable for scheme 'meltem': {name}"
            )
        return Verb.W_, Code._22F4, _MELTEM_MODE_PAYLOADS[name]

    def apply_quirk(
        self,
        payload: SchemaT,
        current_state: HvacState | None,
        msg_code: Code | str,
    ) -> SchemaT:
        """Apply Meltem-specific quirks.

        - 22F4: decode the Meltem block (see :func:`decode_22f4`) from
          the raw frame the parser passes through as ``_raw``.
        - 22F1: drop the mode of the unit's second status frame
          (``00 xx A9``), which isn't a mode index.
        - 31DA: a fan_info of ``"off"`` is the real state (the unit is
          off), so it replaces the previous value.
        - 10D0: recover the filter days from the trailer bytes the
          parser retains as ``_trailer`` (see :func:`recover_filter_days`).

        :param payload: The flattened, canonical telemetry dictionary.
        :type payload: SchemaT
        :param current_state: The existing Read-Model for the device.
        :type current_state: HvacState | None
        :param msg_code: The hex opcode of the incoming message.
        :type msg_code: Code | str
        :returns: The safely mutated telemetry dictionary.
        :rtype: SchemaT
        """
        incoming_fan_info = payload.get(SZ_FAN_INFO)
        mutated = super().apply_quirk(payload, current_state, msg_code)

        if msg_code == Code._22F4 and isinstance(
            raw_hex := mutated.get("_raw"), str
        ):
            try:
                decoded = decode_22f4(bytes.fromhex(raw_hex))
            except ValueError:
                decoded = None
            if decoded:
                mutated[SZ_FAN_MODE], mutated[SZ_FAN_RATE] = decoded

        elif (
            msg_code == Code._22F1
            and mutated.get("_mode_max") == _22F1_STATUS_MAX
        ):
            mutated.pop(SZ_FAN_MODE, None)
            mutated.pop("_mode_index", None)

        elif msg_code == Code._31DA and incoming_fan_info == "off":
            mutated[SZ_FAN_INFO] = "off"

        elif (
            msg_code == Code._10D0
            and SZ_REMAINING_DAYS not in mutated
            and isinstance(trailer_hex := mutated.get("_trailer"), str)
        ):
            fraction = mutated.get(SZ_REMAINING_PERCENT)
            if isinstance(fraction, float | int) and len(trailer_hex) == 4:
                days = recover_filter_days(
                    int(trailer_hex[:2], 16),
                    int(trailer_hex[2:], 16),
                    float(fraction),
                )
                if days:
                    mutated[SZ_REMAINING_DAYS], mutated[SZ_DAYS_LIFETIME] = (
                        days
                    )

        return mutated

    def boost_command_name(self, code: Code | str, payload: str) -> str | None:
        """Return None: Meltem units don't support 22F3 timed boosts."""
        return None

    def ventilation_demand_payload(self, value: float) -> str:
        """Reject ventilation demand (not known for Meltem units)."""
        return HvacStrategyBase.ventilation_demand_payload(self, value)
