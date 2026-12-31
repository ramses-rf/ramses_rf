#!/usr/bin/env python3
"""RAMSES RF - Decode/process a message (payload into JSON)."""

from __future__ import annotations

# TODO:
# - fix dispatching - what devices (some are Addr) are sent packets, esp. 1FC9s
import logging
from datetime import timedelta as td
from typing import TYPE_CHECKING, Final

from . import exceptions as exc
from .const import I_, RQ, Code
from .messages import Message
from .state_projector import (
    _get_dhw_zone_from_msg,
    _is_newer_dtm,
    _resolve_logical_targets,
    _route_2411_to_fan,
    _update_demand_state,
    _update_dhw_state,
    _update_faultlog_state,
    _update_hvac_state,
    _update_schedule_state,
    _update_system_state,
    _update_temperature_state,
    _update_zone_state,
    is_impersonation,
    process_state_updates,
)
from .validators import instantiate_devices, validate_addresses, validate_slugs

if TYPE_CHECKING:
    from .gateway import Gateway

#
# NOTE: All debug flags should be False for deployment to end-users
_DBG_FORCE_LOG_MESSAGES: Final[bool] = False  # useful for dev/test
_DBG_INCREASE_LOG_LEVELS: Final[bool] = (
    False  # set True for developer-friendly log spam
)

_LOGGER = logging.getLogger(__name__)


__all__ = [
    "_get_dhw_zone_from_msg",
    "_resolve_logical_targets",
    "_route_2411_to_fan",
    "_update_demand_state",
    "_update_dhw_state",
    "_update_faultlog_state",
    "_update_hvac_state",
    "_update_schedule_state",
    "_update_system_state",
    "_update_temperature_state",
    "_update_zone_state",
    "detect_array_fragment",
    "instantiate_devices",
    "process_msg",
    "validate_addresses",
    "validate_slugs",
]


MSG_FORMAT_18 = "|| {:18s} | {:18s} | {:2s} | {:16s} | {:^4s} || {}"

_TD_SECONDS_003 = td(seconds=3)


def _log_message(gateway: Gateway, msg: Message) -> None:
    """Log msg according to src, code, log.debug setting.

    :param gateway: The gateway handling the message.
    :type gateway: Gateway
    :param msg: the Message being processed.
    :type msg: Message
    """
    if _DBG_FORCE_LOG_MESSAGES:
        _LOGGER.warning(msg)
    elif msg.src != gateway.hgi or (msg.code != Code._PUZZ and msg.verb != RQ):
        _LOGGER.info(msg)
    elif msg.src != gateway.hgi or msg.verb != RQ:
        _LOGGER.info(msg)
    elif _LOGGER.getEffectiveLevel() == logging.DEBUG:
        _LOGGER.info(msg)


async def _cqrs_ingestion_engine(gateway: Gateway, msg: Message) -> None:
    """Parallel ingestion engine to populate immutable CQRS read-models."""
    await process_state_updates(gateway, msg)


def _mark_src_device_alive(gateway: Gateway, msg: Message) -> None:
    """Refresh the liveness timestamp of the message's source device.

    Any frame demonstrably sourced by a known device proves it is
    transmitting, even if the frame is subsequently dropped by semantic
    validation (``validate_slugs``) — payload validity and device liveness
    are separate concerns (issue 1255).

    Only the source device is marked: a message merely *addressed to* a
    device does not prove that device is reachable.  Unknown sources are
    ignored — liveness never instantiates or revives devices.  Nor does a
    message prove it that was sent by us as that device.

    :param gateway: The gateway handling the message.
    :type gateway: Gateway
    :param msg: The message being processed.
    :type msg: Message
    """
    registry = getattr(gateway, "device_registry", None)
    if registry is None:
        return
    device = registry.device_by_id.get(msg.src.id)
    if (
        device is not None
        and hasattr(device, "_last_msg_dtm")
        and not is_impersonation(device, msg)
        # Monotonic stamp: out-of-order handler tasks (e.g. cached-packet
        # replay at restore) must not regress liveness — ramses_cc 1278.
        and _is_newer_dtm(msg.dtm, device._last_msg_dtm)
    ):
        device._last_msg_dtm = msg.dtm


async def process_msg(gateway: Gateway, msg: Message) -> None:
    """Decode the packet payload and route it through the message pipeline.

    This executor acts as a Chain of Responsibility, routing the message
    through sequential, mathematically isolated validation and dispatch stages.

    :param gateway: The gateway instance handling the routing.
    :type gateway: Gateway
    :param msg: The processed message to route.
    :type msg: Message
    """
    # All methods require msg with a valid payload, except instantiate_devices(),
    # which requires a valid payload only for 000C.
    try:
        if cm := getattr(gateway, "conversation_manager", None):
            cm.process_msg(msg)

        if not validate_addresses(gateway, msg):
            _log_message(gateway, msg)
            return

        if not instantiate_devices(gateway, msg):
            return

        # The source device has demonstrably transmitted: refresh its
        # liveness before semantic validation may drop the packet (the
        # state projector still records _last_msg/_missed_polls only for
        # fully-valid messages).
        _mark_src_device_alive(gateway, msg)

        if not validate_slugs(gateway, msg):
            _log_message(gateway, msg)
            return

        await _cqrs_ingestion_engine(gateway, msg)

    except (AssertionError, exc.RamsesException, NotImplementedError) as err:
        (_LOGGER.error if _DBG_INCREASE_LOG_LEVELS else _LOGGER.warning)(
            "%s < %s(%s)", msg, err.__class__.__name__, err
        )

    except (AttributeError, LookupError, TypeError, ValueError) as err:
        if getattr(gateway.config, "enforce_strict_handling", False):
            raise
        _LOGGER.warning(
            "%s < %s(%s)", msg, err.__class__.__name__, err, exc_info=True
        )

    else:
        _log_message(gateway, msg)
        if hasattr(gateway, "_state_cache") and hasattr(
            gateway, "_history_lock"
        ):
            with gateway._history_lock:
                gateway._state_cache[msg.state_header] = msg
        if gateway.message_store:
            # Asynchronous background logging sink if SQLite is enabled
            gateway.message_store.add(msg)


# TODO: this needs cleaning up (e.g. handle intervening packet)
def detect_array_fragment(this: Message, prev: Message) -> bool:  # _PayloadT
    """Return True if this packet is the latter half of an array.

    :param this: The current message being evaluated.
    :type this: Message
    :param prev: The previously received message.
    :type prev: Message
    :return: True if the packet is part of a merged array, False otherwise.
    :rtype: bool
    """
    # This will work, even if the 2nd packet._is_array == False as 1st == True
    # .I --- 01:158182 --:------ 01:158182 000A 048 001201F409C4011101F409C40...
    # .I --- 01:158182 --:------ 01:158182 000A 006 081001F409C4

    return bool(
        prev._has_array
        and this.code in (Code._000A, Code._22C9)  # TODO: not a complete list
        and this.code == prev.code
        and this.verb == prev.verb == I_
        and this.src == prev.src
        and this.dtm < prev.dtm + _TD_SECONDS_003
    )
