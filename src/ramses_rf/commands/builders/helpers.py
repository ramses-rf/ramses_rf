"""RAMSES RF - Intent-to-DTO Translation Helpers."""

from datetime import datetime as dt

from ramses_rf.address import Address
from ramses_rf.const import ZON_MODE_MAP
from ramses_tx import exceptions as exc
from ramses_tx.const import FA


def resolve_addrs(
    source: Address | str, destination: Address | str
) -> tuple[str, str, str]:
    """Resolve logical source and destination to positional MAC addresses.

    :param source: Logical source of the command.
    :param destination: Logical target of the command.
    :return: A tuple of (addr1, addr2, addr3) for the L3 CommandDTO.
    """
    src_id = source if isinstance(source, str) else source.id
    dst_id = destination if isinstance(destination, str) else destination.id

    if src_id == dst_id:
        return src_id, "--:------", dst_id
    return src_id, dst_id, "--:------"


def check_index(zone_index: int | str) -> str:
    """Validate and normalise a zone index or DHW index byte.

    :param zone_index: Zone index integer or hex string representation.
    :type zone_index: int | str
    :returns: Uppercase 2-character hex string index.
    :rtype: str
    :raises CommandInvalid: If zone_index is invalid.
    """
    if not isinstance(zone_index, int | str):
        raise exc.CommandInvalid(f"Invalid value for zone_index: {zone_index}")
    if isinstance(zone_index, str):
        zone_index = FA if zone_index == "HW" else zone_index
    result: int = (
        zone_index if isinstance(zone_index, int) else int(zone_index, 16)
    )
    if 0 > result > 15 and result != 0xFA:
        raise exc.CommandInvalid(f"Invalid value for zone_index: {result}")
    return f"{result:02X}"


def normalise_mode(
    mode: int | str | None,
    target: bool | float | None,
    until: dt | str | None,
    duration: int | None,
) -> str:
    """Validate and normalise a heating mode for zone or DHW control.

    :param mode: Heating mode identifier or index.
    :type mode: int | str | None
    :param target: Target setpoint temperature or active boolean flag.
    :type target: bool | float | None
    :param until: Target expiration timestamp.
    :type until: dt | str | None
    :param duration: Override duration integer in minutes.
    :type duration: int | None
    :returns: Normalised 2-character hex mode string.
    :rtype: str
    :raises CommandInvalid: If mode options or parameters are invalid.
    """
    if mode is None and target is None:
        raise exc.CommandInvalid(
            "Invalid args: One of mode or setpoint/active can't be None"
        )
    if until and duration:
        raise exc.CommandInvalid(
            "Invalid args: At least one of until or duration must be None"
        )

    if mode is None:
        if until:
            mode = ZON_MODE_MAP.TEMPORARY
        elif duration:
            mode = ZON_MODE_MAP.COUNTDOWN
        else:
            mode = ZON_MODE_MAP.PERMANENT  # TODO: advanced_override?
    elif isinstance(mode, int):
        mode = f"{mode:02X}"
    if mode not in ZON_MODE_MAP:
        mode = ZON_MODE_MAP._hex(mode)  # may raise KeyError

    assert isinstance(mode, str)  # mypy check

    if mode != ZON_MODE_MAP.FOLLOW and target is None:
        raise exc.CommandInvalid(
            f"Invalid args: For {ZON_MODE_MAP[mode]}, setpoint/active can't be None"
        )

    return mode


def normalise_until(
    mode: int | str | None,
    _: object,
    until: dt | str | None,
    duration: int | None,
) -> tuple[dt | str | None, int | None]:
    """Validate and normalise timing parameters for zone or DHW mode changes.

    :param mode: Normalised heating mode string.
    :type mode: int | str | None
    :param _: Reserved parameter.
    :type _: Any
    :param until: Target expiration timestamp.
    :type until: dt | str | None
    :param duration: Override duration integer in minutes.
    :type duration: int | None
    :returns: Tuple of (until, duration) timing parameters.
    :rtype: tuple[Any, Any]
    :raises CommandInvalid: If timing parameters conflict with the specified mode.
    """
    if mode == ZON_MODE_MAP.TEMPORARY:
        if duration is not None:
            raise exc.CommandInvalid(
                f"Invalid args: For mode={mode}, duration must be None"
            )
        if until is None:
            mode = ZON_MODE_MAP.ADVANCED  # or: until = dt.now() + td(hour=1)

    elif mode in ZON_MODE_MAP.COUNTDOWN:
        if duration is None:
            raise exc.CommandInvalid(
                f"Invalid args: For mode={mode}, duration can't be None"
            )
        if until is not None:
            raise exc.CommandInvalid(
                f"Invalid args: For mode={mode}, until must be None"
            )

    elif until is not None or duration is not None:
        raise exc.CommandInvalid(
            f"Invalid args: For mode={mode}, until and duration must both be None"
        )

    return (
        until,
        duration,
    )  # TODO return updated mode for ZON_MODE_MAP.TEMPORARY ?
