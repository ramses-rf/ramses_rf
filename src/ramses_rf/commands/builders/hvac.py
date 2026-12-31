"""RAMSES RF - HVAC and ventilation command intent to L3 payload translation."""

import math
import struct
from typing import Final

from ramses_rf.commands.builders.helpers import resolve_addrs
from ramses_rf.commands.core import Command
from ramses_rf.const import SZ_HVAC_ID, SZ_MINUTES
from ramses_rf.models.hvac_schemas import (
    _22F1_MODE_MAX,
    _22F1_SCHEMES,
    _2411_PARAMS_SCHEMA,
    FanParamInfo,
)
from ramses_rf.protocol.ramses import _31DA_FAN_INFO
from ramses_rf.strategies import (
    AirflowControlStrategy,
    HvacStrategy,
    VentilationControlStrategy,
)
from ramses_tx.address import NON_DEV_ADDR
from ramses_tx.const import DEFAULT_NUM_REPEATS, I_, RQ, W_, Code, Priority
from ramses_tx.dtos import CommandDTO
from ramses_tx.helpers import hex_from_double, hex_from_percent, hex_from_temp

AIR_QUALITY_BASIS: dict[str, str] = {
    "10": "voc",  # volatile compounds
    "20": "co2",  # carbon dioxide
    "40": "rel_humidity",  # relative humidity
}

ABILITIES: dict[int, str] = {
    15: "off",
    14: "low_med_high",  # 3,2,1 = high,med,low?
    13: "timer",
    12: "boost",
    11: "auto",
    10: "speed_4",
    9: "speed_5",
    8: "speed_6",
    7: "speed_7",
    6: "speed_8",
    5: "speed_9",
    4: "speed_10",
    3: "auto_night",
    2: "reserved",
    1: "post_heater",
    0: "pre_heater",
}


def air_quality_code(description: str) -> str:
    """Return 2-character hex code for given air quality basis description.

    :param description: Description of air quality basis (e.g. voc, co2).
    :type description: str
    :return: 2-character hex string representing the basis.
    :rtype: str
    """
    for key, value in AIR_QUALITY_BASIS.items():
        if value == description:
            return key
    return "00"


def capability_bits(capability_list: list[str]) -> int:
    """Convert capability string list into bitmask integer representation.

    :param capability_list: List of capability names.
    :type capability_list: list[str]
    :return: Bitmask integer representing speed capabilities.
    :rtype: int
    """
    # 0xF800 = 0b1111100000000000
    capability_result: int = 0
    for capability in capability_list:
        for bit_offset, name in ABILITIES.items():
            if name == capability:
                capability_result |= 2**bit_offset  # set bit
    return capability_result


def fan_info_to_byte(info: str) -> int:
    """Return fan_info byte value matching the descriptive fan_info string.

    :param info: Description string of fan info state.
    :type info: str
    :return: Integer byte value (masked to 0x1F).
    :rtype: int
    """
    for key, value in _31DA_FAN_INFO.items():
        if value == info:
            return int(key) & 0x1F
    return 0x0000


def fan_info_flags(flags_list: list[int]) -> int:
    """Convert list of 3 flag values into bit-shifted integer flags.

    :param flags_list: List of flag values for bits 7, 6, and 5.
    :type flags_list: list[int]
    :return: Bit-shifted flag integer.
    :rtype: int
    """
    flag_result: int = 0
    for index, shift in enumerate(range(7, 4, -1)):  # index = 7, 6 and 5
        if flags_list[index] == 1:
            flag_result |= 1 << shift  # set bits
    return flag_result


# Command 2411 payload binary layout (Big-Endian):
#   Offset  Format  Len  Description                    Sample Hex
#   --------------------------------------------------------------
#   +0      >B      1B   Leading zero byte            : 00
#   +1       H      2B   Parameter ID                 : 00 0A
#   +3       B      1B   Padding byte                 : 00
#   +4       B      1B   Data type ID                 : 10
#   +5       i      4B   Current value (int32)        : 00 00 00 05
#   +9       i      4B   Minimum value (int32)        : 00 00 00 00
#   +13      i      4B   Maximum value (int32)        : 00 00 00 64
#   +17      i      4B   Precision scalar (int32)     : 00 00 00 01
#   +21     2s      2B   Trailer bytes                : 00 01
#   --------------------------------------------------------------
#   Field-spaced hex : 00 000A 00 10 00000005 00000000 00000064 00000001 0001
#   Payload hex      : 00000A0010000000050000000000000064000000010001
CODE_2411_FAN_PARAM_STRUCT: Final[str] = ">BHBBiiii2s"


def build_put_co2_level(intent: Command) -> CommandDTO:
    """Translate a PUT_CO2_LEVEL intent into a CommandDTO.

    :param intent: The command intent containing 'co2_level'.
    :type intent: Command
    :returns: A populated CommandDTO.
    :rtype: CommandDTO
    """
    co2_level = intent.get("co2_level")
    payload = f"00{hex_from_double(co2_level)}"
    addr1, addr2, addr3 = resolve_addrs(intent.src, intent.src)
    return CommandDTO(
        verb=I_,
        addr1=addr1,
        addr2=addr2,
        addr3=addr3,
        code=Code._1298,
        payload=payload,
        priority=Priority.DEFAULT,
        num_repeats=DEFAULT_NUM_REPEATS,
    )


def build_put_ventilation_demand(intent: Command) -> CommandDTO:
    """Translate a transient ventilation demand into a 31E0 DTO.

    :param intent: The command intent containing the demand and strategy.
    :type intent: Command
    :returns: The encoded Orcon demand command.
    :rtype: CommandDTO
    :raises TypeError: If no HVAC strategy is provided.
    :raises ValueError: If the demand or strategy is unsupported.
    """
    demand = float(intent.get("ventilation_demand"))
    if not 0.0 <= demand <= 1.0:
        raise ValueError("ventilation_demand must be between 0.0 and 1.0")

    strategy = intent.get("strategy")
    if not isinstance(strategy, VentilationControlStrategy):
        raise TypeError("strategy must implement VentilationControlStrategy")

    payload = strategy.ventilation_demand_payload(demand)
    addr1, addr2, addr3 = resolve_addrs(intent.src, intent.dst)
    return CommandDTO(
        verb=I_,
        addr1=addr1,
        addr2=addr2,
        addr3=addr3,
        code=Code._31E0,
        payload=payload,
        priority=Priority.DEFAULT,
        num_repeats=DEFAULT_NUM_REPEATS,
    )


def build_put_indoor_humidity(intent: Command) -> CommandDTO:
    """Translate a PUT_INDOOR_HUMIDITY intent into a CommandDTO.

    :param intent: The command intent containing 'indoor_humidity'.
    :type intent: Command
    :returns: A populated CommandDTO.
    :rtype: CommandDTO
    """
    indoor_humidity = intent.get("indoor_humidity")
    payload = "00" + hex_from_percent(indoor_humidity, high_res=False)
    addr1, addr2, addr3 = resolve_addrs(intent.src, intent.src)
    return CommandDTO(
        verb=I_,
        addr1=addr1,
        addr2=addr2,
        addr3=addr3,
        code=Code._12A0,
        payload=payload,
        priority=Priority.DEFAULT,
        num_repeats=DEFAULT_NUM_REPEATS,
    )


def build_set_fan_airflow(intent: Command) -> CommandDTO:
    """Translate a free-airflow (m³/h) intent into a CommandDTO.

    Frame structure is delegated to the strategy's
    :meth:`AirflowControlStrategy.build_airflow_frame`; transport
    concerns stay here.  Only strategies implementing the airflow
    capability (e.g. Meltem) can service this action.

    :param intent: The command intent containing ``supply_flow`` (m³/h),
        optional ``extract_flow`` (m³/h, None for balanced), and the
        strategy.
    :type intent: Command
    :returns: A populated CommandDTO.
    :rtype: CommandDTO
    :raises TypeError: If the strategy lacks the airflow capability.
    :raises ValueError: If a flow is outside the unit's limits.
    """
    strategy = intent.get("strategy")
    if not isinstance(strategy, AirflowControlStrategy):
        raise TypeError("strategy must implement AirflowControlStrategy")

    supply_flow = int(intent.get("supply_flow"))
    extract_raw = intent.get("extract_flow")
    extract_flow = int(extract_raw) if extract_raw is not None else None

    verb, code, payload = strategy.build_airflow_frame(
        supply_flow, extract_flow
    )
    addr1, addr2, addr3 = resolve_addrs(intent.src, intent.dst)
    return CommandDTO(
        verb=verb,
        addr1=addr1,
        addr2=addr2,
        addr3=addr3,
        code=code,
        payload=payload,
        priority=Priority.DEFAULT,
        num_repeats=DEFAULT_NUM_REPEATS,
    )


def build_set_fan_mode(intent: Command) -> CommandDTO:
    """Translate a SET_FAN_MODE intent into a CommandDTO.

    :param intent: The command intent containing 'fan_mode' and related parameters.
    :type intent: Command
    :returns: A populated CommandDTO.
    :rtype: CommandDTO
    :raises ValueError: If the fan mode or scheme is not valid.
    """
    fan_mode = intent.get("fan_mode")
    strategy = intent.get("strategy")
    if strategy is not None and not isinstance(strategy, HvacStrategy):
        raise TypeError("strategy must implement HvacStrategy")
    scheme = strategy.scheme if strategy else intent.get("scheme", "orcon")
    sequence_number = intent.get("seqn")
    index = intent.get("index", "00")
    mode_max = intent.get("mode_max")
    legacy_format = intent.get("legacy_format", False)

    if strategy:
        mode_map = strategy.fan_modes
    else:
        if scheme not in _22F1_SCHEMES:
            raise ValueError(
                f"fan_mode scheme is not valid: {scheme} "
                f"(expected one of: {', '.join(sorted(_22F1_SCHEMES))})"
            )
        mode_map = _22F1_SCHEMES[scheme]
    mode_map_r = {v: k for k, v in mode_map.items()}

    if fan_mode is None:
        mode = "00"
    elif isinstance(fan_mode, int):
        mode = f"{fan_mode:02X}"
    else:
        mode = fan_mode

    if mode in mode_map:
        pass
    elif mode in mode_map_r:
        mode = mode_map_r[mode]
    elif strategy and isinstance(mode, str):
        mode = strategy.fan_mode_to_hex(mode)
    else:
        raise ValueError(
            f"fan_mode is not valid for scheme '{scheme}': {fan_mode}"
        )

    if mode_max is None:
        mode_max = (
            strategy.mode_max if strategy else _22F1_MODE_MAX.get(scheme)
        )

    # Frame construction is delegated to the strategy when it provides
    # the hook (ramses-rf issue 1407): vendors may set modes with other
    # opcodes/structures than I 22F1 (e.g. Meltem's W 22F4 block).
    # Transport concerns — addressing, priority, repeats — stay here.
    # Duck-typed rather than a Protocol member so ad-hoc strategies
    # without the hook keep the default frame byte-for-byte.
    build_frame = getattr(strategy, "build_mode_frame", None)
    if callable(build_frame):
        verb, code, payload = build_frame(
            mode, index=index, mode_max=mode_max, legacy_format=legacy_format
        )
    else:
        verb, code = I_, Code._22F1
        if legacy_format or not mode_max:
            payload = f"{index}{mode}"
        else:
            payload = f"{index}{mode}{mode_max}"

    if intent.src.id and sequence_number:
        # Actually in intent world, src is always there, but seqn is custom
        # logic. For parity, we'll map addr2=fan_id and use intent.dst for
        # fan_id if seqn is present
        pass

    # pre-0.60 from_attrs mapping
    if sequence_number:
        # I_, addr2=fan_id, seqn=seqn
        # CommandDTO doesn't accept seqn yet? Wait, CommandDTO has no seqn.
        # Oh, pre-0.60 builder took seqn and placed it. Wait, how do I set seqn in CommandDTO?
        # seqn is handled by the modem. CommandDTO doesn't have seqn!
        # DTO has verb, addr1, addr2, addr3, code, payload, priority, num_repeats.
        # wait! CommandDTO has no seqn, but PacketDTO has seqn.
        pass

    # Since CommandDTO lacks seqn, we ignore it for now.
    addr1, addr2, addr3 = resolve_addrs(intent.src, intent.dst)

    return CommandDTO(
        verb=verb,
        addr1=addr1,
        addr2=addr2,
        addr3=addr3,
        code=code,
        payload=payload,
        priority=Priority.DEFAULT,
        num_repeats=DEFAULT_NUM_REPEATS,
    )


def build_set_bypass_position(intent: Command) -> CommandDTO:
    """Translate a SET_BYPASS_POSITION intent into a CommandDTO.

    :param intent: The command intent containing 'bypass_position' or 'bypass_mode'.
    :type intent: Command
    :returns: A populated CommandDTO.
    :rtype: CommandDTO
    :raises ValueError: If both bypass_position and bypass_mode are provided, or if the mode is invalid.
    """
    bypass_position = intent.get("bypass_position")
    bypass_mode = intent.get("bypass_mode")

    match bypass_mode, bypass_position:
        case mode, pos if mode and pos is not None:
            raise ValueError(
                "bypass_mode and bypass_position are mutually exclusive, "
                "both cannot be provided"
            )
        case _, pos if pos is not None:
            pos_str = f"{int(pos * 200):02X}"
        case "auto", None:
            pos_str = "FF"
        case "off", None:
            pos_str = "00"
        case "on", None:
            pos_str = "C8"
        case None, None:
            pos_str = "FF"
        case mode, None:
            raise ValueError(f"Invalid bypass_mode: {mode}")

    addr1, addr2, addr3 = resolve_addrs(intent.src, intent.dst)
    return CommandDTO(
        verb=W_,
        addr1=addr1,
        addr2=addr2,
        addr3=addr3,
        code=Code._22F7,
        payload=f"00{pos_str}EF",
        priority=Priority.DEFAULT,
        num_repeats=DEFAULT_NUM_REPEATS,
    )


def build_set_fan_param(intent: Command) -> CommandDTO:
    """Translate a SET_FAN_PARAM intent into a CommandDTO.

    :param intent: The command intent containing 'param_id' and 'value'.
    :type intent: Command
    :returns: A populated CommandDTO.
    :rtype: CommandDTO
    :raises ValueError: If the parameter ID or value is invalid according to the device schema.
    """
    param_id = intent.get("param_id", "")
    value = intent.get("value")

    try:
        param_id_stripped = param_id.strip().upper()
        if len(param_id_stripped) != 2:
            raise ValueError(
                "Parameter ID must be exactly 2 hexadecimal characters"
            )
        param_id_int = int(param_id_stripped, 16)
    except ValueError as err:
        raise ValueError(
            f"Invalid parameter ID: '{param_id}'. "
            "Must be a 2-digit hexadecimal value (00-FF)"
        ) from err

    # Precedence: the device's own reported definition (cached from RP/I
    # frames) wins; then the vendor table of the intent's strategy, which
    # is authoritative when present — fan_params is the vendor's complete
    # applicable table (base-merged for overlay vendors, replacement for
    # e.g. Meltem), so the base must not re-admit IDs the vendor excludes;
    # the plain base table only applies when no strategy is carried.
    schema_override = intent.get("fan_param_schema")
    vendor_table = getattr(intent.get("strategy"), "fan_params", None)
    param_schema: FanParamInfo | None
    if isinstance(schema_override, FanParamInfo):
        param_schema = schema_override
    elif isinstance(vendor_table, dict):
        param_schema = vendor_table.get(param_id_stripped)
    else:
        param_schema = _2411_PARAMS_SCHEMA.get(param_id_stripped)
    if param_schema is None:
        raise ValueError(
            f"Unknown parameter ID: '{param_id_stripped}'. "
            "This parameter is not defined in the device schema"
        )

    min_val = param_schema.min_value
    max_val = param_schema.max_value
    precision = param_schema.precision
    data_type = param_schema.data_type

    try:
        if isinstance(value, float) and not math.isfinite(value):
            raise ValueError(
                f"Parameter {param_id}: Invalid value '{value}'. "
                "Must be a finite number"
            )

        match str(data_type):
            case "01":  # %
                value_scaled = int(round(float(value) / precision))
                min_val_scaled = int(round(float(min_val) / precision))
                max_val_scaled = int(round(float(max_val) / precision))
                precision_scaled = int(round(float(precision) * 10))
                trailer_bytes = b"\x00\x32"
                if not min_val_scaled <= value_scaled <= max_val_scaled:
                    raise ValueError(
                        f"Parameter {param_id}: Value {value_scaled / 10}% "
                        f"is out of allowed range ({min_val_scaled / 10}% "
                        f"to {max_val_scaled / 10}%)"
                    )
            case "0F":  # %
                value_scaled = int(
                    round((float(value) / 100.0) / float(precision))
                )
                min_val_scaled = int(round(float(min_val) / float(precision)))
                max_val_scaled = int(round(float(max_val) / float(precision)))
                precision_scaled = int(round(float(precision) * 200))
                trailer_bytes = b"\x00\x32"
                if not min_val_scaled <= value_scaled <= max_val_scaled:
                    raise ValueError(
                        f"Parameter {param_id}: Value {value_scaled / 2}% "
                        f"is out of allowed range ({min_val_scaled / 2}% "
                        f"to {max_val_scaled / 2}%)"
                    )
            case "92":  # °C
                value_rounded = round(float(value) * 10) / 10
                value_scaled = int(value_rounded * 100)
                min_val_scaled = int(float(min_val) * 100)
                max_val_scaled = int(float(max_val) * 100)
                precision_scaled = int(float(precision) * 100)
                trailer_bytes = b"\x00\x01"
                if not min_val_scaled <= value_scaled <= max_val_scaled:
                    raise ValueError(
                        f"Parameter {param_id}: "
                        f"Temperature {value_scaled / 100:.1f}°C is out of "
                        f"allowed range ({min_val_scaled / 100:.1f}°C to "
                        f"{max_val_scaled / 100:.1f}°C)"
                    )
            case "00" | "10" | "20" | "90":
                value_scaled = int(float(value))
                min_val_scaled = int(float(min_val))
                max_val_scaled = int(float(max_val))
                precision_scaled = 1
                trailer_bytes = b"\x00\x01"
                if not min_val_scaled <= value_scaled <= max_val_scaled:
                    unit = SZ_MINUTES if data_type == "00" else ""
                    raise ValueError(
                        f"Parameter {param_id}: Value {value_scaled}"
                        f"{' ' + unit if unit else ''} is out of allowed "
                        f"range ({min_val_scaled} to {max_val_scaled}"
                        f"{' ' + unit if unit else ''})"
                    )
            case _:
                raise ValueError(
                    f"Parameter {param_id}: Invalid data type '{data_type}'. "
                    "Must be one of '00', '01', '0F', '10', '20', '90', or '92'"
                )

        payload_bytes = struct.pack(
            CODE_2411_FAN_PARAM_STRUCT,
            0x00,
            param_id_int,
            0x00,
            int(data_type, 16),
            value_scaled,
            min_val_scaled,
            max_val_scaled,
            precision_scaled,
            trailer_bytes,
        )
        payload = payload_bytes.hex().upper()

        # W_, addr0=src_id, addr1=fan_id, addr2=NON_DEV_ADDR
        return CommandDTO(
            verb=W_,
            addr1=intent.src.id,
            addr2=intent.dst.id,
            addr3=NON_DEV_ADDR.id,
            code=Code._2411,
            payload=payload,
            priority=Priority.DEFAULT,
            num_repeats=DEFAULT_NUM_REPEATS,
        )

    except (ValueError, TypeError) as err:
        raise ValueError(f"Invalid value: {value}") from err


def build_get_fan_param(intent: Command) -> CommandDTO:
    """Translate a GET_FAN_PARAM intent into a CommandDTO.

    :param intent: The command intent containing 'param_id'.
    :type intent: Command
    :returns: A populated CommandDTO.
    :rtype: CommandDTO
    :raises ValueError: If the parameter ID is missing, incorrectly formatted, or invalid.
    """
    param_id = intent.get("param_id")
    if param_id is None:
        raise ValueError("Parameter ID cannot be None")

    if not isinstance(param_id, str):
        raise ValueError(
            f"Parameter ID must be a string, got {type(param_id).__name__}"
        )

    param_id_stripped = param_id.strip()
    if param_id != param_id_stripped:
        raise ValueError(
            f"Parameter ID cannot have leading or trailing whitespace: '{param_id}'"
        )

    try:
        if len(param_id) != 2:
            raise ValueError("Invalid length")
        int(param_id, 16)
    except ValueError as err:
        raise ValueError(
            f"Invalid parameter ID: '{param_id}'. "
            "Must be a 2-character hex string (00-FF)."
        ) from err

    payload = f"0000{param_id.upper()}"
    addr1, addr2, addr3 = resolve_addrs(intent.src, intent.dst)

    return CommandDTO(
        verb=RQ,
        addr1=addr1,
        addr2=addr2,
        addr3=addr3,
        code=Code._2411,
        payload=payload,
        priority=Priority.DEFAULT,
        num_repeats=DEFAULT_NUM_REPEATS,
    )


def build_get_hvac_fan_10d0(intent: Command) -> CommandDTO:
    """Translate a GET_HVAC_FAN_10D0 intent into a CommandDTO.

    :param intent: The command intent containing one HVAC state parameter.
    :type intent: Command
    :returns: A populated CommandDTO containing a serialized state payload.
    :rtype: CommandDTO
    """
    payload = "00"

    addr1, addr2, addr3 = resolve_addrs(intent.src, intent.dst)
    return CommandDTO(
        verb=RQ,
        addr1=addr1,
        addr2=addr2,
        addr3=addr3,
        code=Code._10D0,
        payload=payload,
        priority=Priority.DEFAULT,
        num_repeats=DEFAULT_NUM_REPEATS,
    )


def build_get_hvac_fan_31da(intent: Command) -> CommandDTO:
    """Translate a GET_HVAC_FAN_31DA intent into a CommandDTO.

    :param intent: The command intent containing various HVAC state parameters.
    :type intent: Command
    :returns: A populated CommandDTO containing a serialized state payload.
    :rtype: CommandDTO
    """
    hvac_id = intent.get(SZ_HVAC_ID)
    bypass_position = intent.get("bypass_position")
    air_quality = intent.get("air_quality")
    co2_level = intent.get("co2_level")
    indoor_humidity = intent.get("indoor_humidity")
    outdoor_humidity = intent.get("outdoor_humidity")
    exhaust_temp = intent.get("exhaust_temp")
    supply_temp = intent.get("supply_temp")
    indoor_temp = intent.get("indoor_temp")
    outdoor_temp = intent.get("outdoor_temp")
    speed_capabilities = intent.get("speed_capabilities")
    fan_info = intent.get("fan_info")
    _unknown_fan_info_flags = intent.get("_unknown_fan_info_flags", [])
    exhaust_fan_speed = intent.get("exhaust_fan_speed")
    supply_fan_speed = intent.get("supply_fan_speed")
    remaining_mins = intent.get("remaining_mins")
    post_heat = intent.get("post_heat")
    pre_heat = intent.get("pre_heat")
    supply_flow = intent.get("supply_flow")
    exhaust_flow = intent.get("exhaust_flow")
    air_quality_basis = intent.get("air_quality_basis", "00")
    extra = intent.get("_extra", "")

    payload = hvac_id
    payload += (
        f"{(int(air_quality * 200)):02X}" if air_quality is not None else "EF"
    )
    payload += (
        f"{air_quality_code(air_quality_basis)}"
        if air_quality_basis is not None
        else "00"
    )
    payload += f"{co2_level:04X}" if co2_level is not None else "7FFF"
    payload += (
        hex_from_percent(indoor_humidity, high_res=False)
        if indoor_humidity is not None
        else "EF"
    )
    payload += (
        hex_from_percent(outdoor_humidity, high_res=False)
        if outdoor_humidity is not None
        else "EF"
    )
    payload += (
        hex_from_temp(exhaust_temp) if exhaust_temp is not None else "7FFF"
    )
    payload += (
        hex_from_temp(supply_temp) if supply_temp is not None else "7FFF"
    )
    payload += (
        hex_from_temp(indoor_temp) if indoor_temp is not None else "7FFF"
    )
    payload += (
        hex_from_temp(outdoor_temp) if outdoor_temp is not None else "7FFF"
    )
    payload += (
        f"{capability_bits(speed_capabilities):04X}"
        if speed_capabilities is not None
        else "7FFF"
    )
    payload += (
        hex_from_percent(bypass_position, high_res=True)
        if bypass_position is not None
        else "EF"
    )
    payload += (
        f"{(fan_info_to_byte(fan_info) | fan_info_flags(_unknown_fan_info_flags)):02X}"
        if fan_info is not None
        else "EF"
    )
    payload += (
        hex_from_percent(exhaust_fan_speed, high_res=True)
        if exhaust_fan_speed is not None
        else "FF"
    )
    payload += (
        hex_from_percent(supply_fan_speed, high_res=True)
        if supply_fan_speed is not None
        else "FF"
    )
    payload += (
        f"{remaining_mins:04X}" if remaining_mins is not None else "7FFF"
    )
    payload += f"{int(post_heat * 200):02X}" if post_heat is not None else "EF"
    payload += f"{int(pre_heat * 200):02X}" if pre_heat is not None else "EF"
    payload += (
        f"{(int(supply_flow * 100)):04X}"
        if supply_flow is not None
        else "7FFF"
    )
    payload += (
        f"{(int(exhaust_flow * 100)):04X}"
        if exhaust_flow is not None
        else "7FFF"
    )
    payload += extra

    addr1, addr2, addr3 = resolve_addrs(intent.src, intent.src)
    return CommandDTO(
        verb=I_,
        addr1=addr1,
        addr2=addr2,
        addr3=addr3,
        code=Code._31DA,
        payload=payload,
        priority=Priority.DEFAULT,
        num_repeats=DEFAULT_NUM_REPEATS,
    )


def build_set_program_enabled(intent: Command) -> CommandDTO:
    """Translate a SET_PROGRAM_ENABLED intent into a CommandDTO.

    The 22B0 (programme_status) packet enables or disables the HVAC
    calendar/programme on a ventilation device. The REM (37:) sends a
    ``W`` to the fan (32:), which echoes back an ``I`` frame.

    Observed payloads (see ``parsers/hvac.py:parser_22b0``):

    .. code-block:: text

        .W --- 37:171871 32:155617 --:------ 22B0 002 0005  # enable,  calendar on
        .W --- 37:171871 32:155617 --:------ 22B0 002 0006  # disable, calendar off

    :param intent: The SET_PROGRAM_ENABLED intent. It is expected to
        contain ``enabled`` (bool) in its data dictionary.
    :type intent: Command
    :returns: A populated CommandDTO.
    :rtype: CommandDTO
    :raises ValueError: If ``enabled`` is missing or not a bool.
    """
    enabled = intent.get("enabled")

    if enabled is None:
        raise ValueError("Missing 'enabled' in intent data")
    if not isinstance(enabled, bool):
        raise ValueError(
            f"'enabled' must be a bool, got {type(enabled).__name__}: {enabled!r}"
        )

    # 05 = calendar on, 06 = calendar off (per parser_22b0)
    state = "05" if enabled else "06"
    payload = f"00{state}"

    addr1, addr2, addr3 = resolve_addrs(intent.src, intent.dst)
    return CommandDTO(
        verb=W_,
        addr1=addr1,
        addr2=addr2,
        addr3=addr3,
        code=Code._22B0,
        payload=payload,
        priority=Priority.DEFAULT,
        num_repeats=DEFAULT_NUM_REPEATS,
    )


def build_get_energy_meter(intent: Command) -> CommandDTO:
    """Translate a GET_ENERGY_METER intent into a CommandDTO.

    Queries an Itho / Klimaatgarant RF kWh energy meter (``VMS-02J52``)
    for its cumulative energy counters:

    .. code-block:: text

        RQ <src_id> <meter_id> --:------ 2401 001 00

    ``num_repeats`` is strictly ``0`` (single frame, no repeats): meters
    respond with ``RP 2401`` within tens of milliseconds, so any repeat
    frame would collide with and drop the incoming reply.

    :param intent: The GET_ENERGY_METER intent.
    :type intent: Command
    :returns: A populated CommandDTO with ``num_repeats=0``.
    :rtype: CommandDTO
    """
    addr1, addr2, addr3 = resolve_addrs(intent.src, intent.dst)
    return CommandDTO(
        verb=RQ,
        addr1=addr1,
        addr2=addr2,
        addr3=addr3,
        code=Code._2401,
        payload="00",
        priority=Priority.DEFAULT,
        num_repeats=0,
    )
