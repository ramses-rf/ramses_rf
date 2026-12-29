"""HVAC parameter schema definitions and mode lookup tables."""

from dataclasses import dataclass


@dataclass
class FanParamInfo:
    """Metadata descriptor for an HVAC fan configuration parameter."""

    description: str
    min_value: float
    max_value: float
    precision: float
    data_type: str
    data_unit: str


_22F1_MODE_MAX: dict[str, str | None] = {
    "climarad": "06",
    "itho": "04",
    "meltem": "06",
    "nuaire": "0A",
    "vasco": "06",
    "orcon": "07",
}

_22F1_MODE_ITHO: dict[str, str] = {
    "00": "off",
    "01": "trickle",
    "02": "low",
    "03": "medium",
    "04": "high",
}
# Meltem M-WRG units send their own 22F1 coding as status (00 MM 06):
# the mode is the level switch position, not an Orcon mode.  Manual is
# any RF-set program that isn't a switch preset (issue 1407).
_22F1_MODE_MELTEM: dict[str, str] = {
    "00": "low",
    "01": "medium",
    "02": "high",
    "04": "boost",
    "06": "manual",
}

_22F1_MODE_NUAIRE: dict[str, str] = {
    "02": "normal",
    "03": "boost",
    "09": "heater_off",
    "0A": "heater_auto",
}
_22F1_MODE_ORCON: dict[str, str] = {
    "00": "away",
    "01": "low",
    "02": "medium",
    "03": "high",
    "04": "auto",
    "05": "auto_alt",
    "06": "boost",
    "07": "off",
}
_22F1_MODE_VASCO: dict[str, str] = {
    "00": "off",
    "01": "away",
    "02": "low",
    "03": "medium",
    "04": "high",
    "05": "auto",
}

_22F1_SCHEMES: dict[str, dict[str, str]] = {
    "climarad": _22F1_MODE_VASCO,
    "itho": _22F1_MODE_ITHO,
    "meltem": _22F1_MODE_MELTEM,
    "nuaire": _22F1_MODE_NUAIRE,
    "orcon": _22F1_MODE_ORCON,
    "vasco": _22F1_MODE_VASCO,
}

# Canonical HVAC parameter schema: the single source of truth for what each
# 2411 parameter means. Exposed as a pre-0.60 dict-shaped view at
# protocol.ramses._2411_PARAMS_SCHEMA (payload decode + ramses_cc entity
# metadata) and consumed directly here by the command builders.
#
# Note: semantics of a given param_id can differ per device family (e.g.
# ClimaRad Ventura vs Orcon); where the two former tables conflicted, the
# pre-0.60 protocol.ramses entries won as they were validated against real
# traffic for years (and restore the pre-0.59.1 write behaviour). These
# static entries are only the fallback: a definition reported by the device
# itself (cached on the HvacVentilator from RP/I 2411 frames) takes
# precedence when writing the parameter.
_2411_ENCODABLE_DATA_TYPES: frozenset[str] = frozenset(
    {"00", "01", "0F", "10", "20", "90", "92"}
)  # keep in sync with the match cases in build_set_fan_param

# Vendor-specific 2411 parameter tables.  Kennzahlen are the Meltem
# parameter namespace — the IDs overlap the Orcon-family space but mean
# entirely different things (ramses-rf issue 1407).  Validated on three
# M-WRG-S M units by alexz707.  NOTE: Kennzahl 93 (5D), factory reset,
# is deliberately absent — writes to it are refused outright
# (MeltemStrategy.protected_params).
_2411_PARAMS_MELTEM: dict[str, FanParamInfo] = {
    "07": FanParamInfo(  # Kennzahl 7
        "Pause between sniffing runs (min)", 1, 255, 1, "00", "min"
    ),
    "08": FanParamInfo(  # Kennzahl 8
        "Sniffing duration (min)", 1, 255, 1, "00", "min"
    ),
    "09": FanParamInfo(  # Kennzahl 9
        "Airflow while sniffing (m³/h)", 10, 100, 10, "00", "m³/h"
    ),
    "0A": FanParamInfo(  # Kennzahl 10
        "Air flaps in standby (0=open, 1=closed)", 0, 1, 1, "00", ""
    ),
    "0B": FanParamInfo(  # Kennzahl 11
        "Intensive ventilation airflow (m³/h)", 0, 100, 10, "00", "m³/h"
    ),
    "0C": FanParamInfo(  # Kennzahl 12
        "Intensive ventilation duration (min)", 0, 240, 1, "00", "min"
    ),
    "0D": FanParamInfo(  # Kennzahl 13
        "LOW (level I) airflow (m³/h)", 0, 100, 10, "00", "m³/h"
    ),
    "0E": FanParamInfo(  # Kennzahl 14
        "MEDIUM (level II) airflow (m³/h)", 0, 100, 10, "00", "m³/h"
    ),
    "0F": FanParamInfo(  # Kennzahl 15
        "HIGH (level III) airflow (m³/h)", 0, 100, 10, "00", "m³/h"
    ),
    "10": FanParamInfo(  # Kennzahl 16
        "Mode of switch position I", 0, 14, 1, "00", ""
    ),
    "11": FanParamInfo(  # Kennzahl 17
        "Mode of switch position II", 0, 14, 1, "00", ""
    ),
    "12": FanParamInfo(  # Kennzahl 18
        "Mode of switch position III", 0, 14, 1, "00", ""
    ),
    "24": FanParamInfo(  # Kennzahl 36
        "Humidity control start value (%)", 40, 80, 1, "00", "%"
    ),
    "2A": FanParamInfo(  # Kennzahl 42
        "Extract airflow in supply-only mode (m³/h)", 0, 100, 10, "00", "m³/h"
    ),
    "2B": FanParamInfo(  # Kennzahl 43
        "Supply airflow in supply-only mode (m³/h)", 0, 100, 10, "00", "m³/h"
    ),
    "2E": FanParamInfo(  # Kennzahl 46
        "Extract airflow in extract-only mode (m³/h)", 0, 100, 10, "00", "m³/h"
    ),
    "2F": FanParamInfo(  # Kennzahl 47
        "Supply airflow in extract-only mode (m³/h)", 0, 100, 10, "00", "m³/h"
    ),
    "39": FanParamInfo(  # Kennzahl 57
        "Continuous ventilation airflow (m³/h)", 0, 100, 10, "00", "m³/h"
    ),
    "53": FanParamInfo(  # Kennzahl 83, read-only counter
        "Unit operating hours (h)", 0, 0x7FFFFFFF, 1, "20", "h"
    ),
    "54": FanParamInfo(  # Kennzahl 84 (both fan motors), read-only counter
        "Fan motors operating hours (h)", 0, 0x7FFFFFFF, 1, "20", "h"
    ),
    "65": FanParamInfo(  # Kennzahl 101
        "External switch mode (0=off, 1=airflow, 2=mode)", 0, 3, 1, "00", ""
    ),
}

# The vendor-neutral BASE table: the common denominator observed across
# Orcon-family OEM units, and the fallback for unconfigured devices.
# Per-vendor tables overlay or replace it on the strategies — entries
# here must be genuinely generic, not merely Orcon's (issue 1407).
_2411_PARAMS_SCHEMA: dict[str, FanParamInfo] = {
    "01": FanParamInfo("Support", 255, 255, 1, "20", ""),
    "07": FanParamInfo(  # ClimaRad Ventura (issue 740)
        "Base ventilation enable", 0, 1, 1, "00", ""
    ),
    "31": FanParamInfo(  # slot 09 (FANs produced after 2021)
        "Time to change filter (days)", 0, 1800, 30, "10", "days"
    ),
    "3D": FanParamInfo(
        "Away mode Supply fan rate (%)", 0.0, 0.4, 0.005, "0F", "%"
    ),
    "3E": FanParamInfo(  # slot 01; dtype 90 per issues 342/317
        "Away mode Exhaust fan rate (%)", 0.0, 0.4, 0.005, "90", "%"
    ),
    "3F": FanParamInfo(  # slot 02
        "Low mode Supply fan rate (%)", 0.0, 0.8, 0.005, "0F", "%"
    ),
    "40": FanParamInfo(  # slot 03
        "Low mode Exhaust fan rate (%)", 0.0, 0.8, 0.005, "0F", "%"
    ),
    "41": FanParamInfo(  # slot 04; Orcon FAN responds with 0.0
        "Medium mode Supply fan rate (%)", 0.1, 1.0, 0.005, "0F", "%"
    ),
    "42": FanParamInfo(  # slot 05
        "Medium mode Exhaust fan rate (%)", 0.1, 1.0, 0.005, "0F", "%"
    ),
    "43": FanParamInfo(  # slot 06
        "High mode Supply fan rate (%)", 0.1, 1.0, 0.005, "0F", "%"
    ),
    "44": FanParamInfo(  # slot 07
        "High mode Exhaust fan rate (%)", 0.1, 1.0, 0.005, "0F", "%"
    ),
    "4B": FanParamInfo(  # slot 09 (FANs produced before 2021); also check 22F7
        "(Test) Bypass Valve (0=auto, 1=open, 2=closed)", 0, 2, 1, "00", ""
    ),
    "4C": FanParamInfo(  # ClimaRad Ventura
        "Unknown parameter 4C (ClimaRad Ventura)", 0, 0xFFFFFFFF, 1, "10", ""
    ),
    "4E": FanParamInfo(  # slot 0A
        "Moisture scenario position (0=medium, 1=high)", 0, 1, 1, "00", ""
    ),
    "50": FanParamInfo(  # Orcon mode timer
        "Low mode timer (minutes)", 0, 180, 10, "00", "minutes"
    ),
    "52": FanParamInfo(  # slot 0B
        "Sensor sensitivity (%)", 0, 25.0, 0.1, "01", "%"
    ),
    "54": FanParamInfo(  # slot 0C
        "Moisture sensor overrun time (mins)", 15, 60, 1, "00", "min"
    ),
    "64": FanParamInfo("Exhaust temperature limit (°C)", 5, 25, 1, "92", "°C"),
    "65": FanParamInfo("Supply temperature limit (°C)", 5, 25, 1, "92", "°C"),
    "75": FanParamInfo(  # slot 0D
        "Comfort temperature (°C)", 0.0, 30.0, 0.01, "92", "°C"
    ),
    "88": FanParamInfo(  # ClimaRad Ventura
        "Timer configuration (ClimaRad Ventura)", 0, 0xFFFFFFFF, 1, "10", ""
    ),
    "95": FanParamInfo(  # slot 08
        "Boost mode Supply/exhaust fan rate (%)", 0.0, 1.0, 0.005, "0F", "%"
    ),
    "C8": FanParamInfo("Bypass mode (auto/manual)", 255, 255, 1, "20", ""),
    "CA": FanParamInfo(
        "Bypass override timer (minutes)", 0, 180, 10, "00", "minutes"
    ),
    "CB": FanParamInfo("Summer mode limit (°C)", 15, 25, 1, "92", "°C"),
    "CE": FanParamInfo("Winter mode limit (°C)", 5, 15, 1, "92", "°C"),
    "CF": FanParamInfo("Bypass hysteresis (°C)", 0.5, 5, 0.5, "92", "°C"),
    "DA": FanParamInfo(  # ClimaRad Ventura
        "Unknown parameter DA (ClimaRad Ventura)", 0, 0xFFFFFFFF, 1, "10", ""
    ),
    "F5": FanParamInfo("Pre-heater limit (°C)", -15, -5, 1, "92", "°C"),
    "F6": FanParamInfo("Pre-heater hysteresis (°C)", 0.5, 5, 0.5, "92", "°C"),
}
