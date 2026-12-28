"""Hardware-specific quirks, overrides, and quarantine lists.

RAMSES RF - Protocol Quirks and Schema Exceptions.

This file documents hard-won reverse-engineering knowledge where real-world
Honeywell/Resideo hardware violates its own protocol schemas.
These rules were historically hard-coded into the L3 transport dispatcher.

KNOWN EXCEPTIONS:
1. Cross-Domain Routing:
   Devices matching `msg.src.type == msg.dst.type` where both are HEAT_DEVICES
   can sometimes legally communicate in the HVAC domain (e.g., 22F3 codes).

2. Controller Promotions:
   `DEV_TYPE_MAP.PROMOTABLE_SLUGS` is required because devices will occasionally
   transmit packets outside their standard verb schemas, requiring L7 to
   "promote" their device class dynamically.

3. Verb/Code Schema Violations:
   - CTL / RQ / 3EF1: Controllers are known to illegally request 3EF1.
   - BDR / RQ / 3EF0: BDR91 relays are known to illegally request 3EF0.
   - W_  / 0001: General exception to the rule where W_ is transmitted unexpectedly.

"""

from __future__ import annotations

import logging

from ramses_rf.models import HvacState
from ramses_rf.models.hvac_schemas import _2411_PARAMS_SCHEMA
from ramses_rf.strategies import HvacStrategy
from ramses_rf.strategies.climarad import ClimaRadStrategy
from ramses_rf.strategies.itho import IthoStrategy
from ramses_rf.typing import SchemaT
from ramses_tx.const import Code

_LOGGER = logging.getLogger(__name__)

_CLIMARAD = ClimaRadStrategy()
_ITHO = IthoStrategy()


def apply_hvac_quirks(
    payload: SchemaT,
    current_state: HvacState | None,
    msg_code: Code | str,
    strategy: HvacStrategy | None = None,
) -> SchemaT:
    """Resolve stateful FSM conflicts and structural anomalies for HVAC packets.

    Stateful quirks cannot be resolved by stateless parsers. They must be
    intercepted by comparing the incoming packet payload to the existing
    CQRS state immediately prior to hydration.

    When ``strategy`` is ``None``, all historically scheme-agnostic quirks
    are applied. When provided, only that strategy's quirks are applied.

    :param payload: The flattened, canonical telemetry dictionary.
    :type payload: SchemaT
    :param current_state: The existing Read-Model for the device, if any.
    :type current_state: HvacState | None
    :param msg_code: The hex opcode of the incoming message.
    :type msg_code: Code | str
    :param strategy: The selected vendor strategy, if known.
    :type strategy: HvacStrategy | None
    :return: The safely mutated telemetry dictionary.
    :rtype: SchemaT
    """
    if strategy:
        return strategy.apply_quirk(payload, current_state, msg_code)

    # Preserve the historical scheme-agnostic behavior for callers without
    # a device strategy. ClimaRad owns the 12A0 structural transformation;
    # Itho adds its 31DA guard after applying the shared normalizations.
    if msg_code == Code._12A0:
        return _CLIMARAD.apply_quirk(payload, current_state, msg_code)
    return _ITHO.apply_quirk(payload, current_state, msg_code)


# ---------------------------------------------------------------------------
# Unknown 2411 parameter discovery channel (ramses-rf issue 1407, review)
#
# Vendor 2411 tables only cover what has been reverse-engineered so far.
# New models — or lesser-seen units of existing schemes — may report
# parameter IDs absent from the table.  Those decode generically (bare
# hex description) and surface in ramses_cc as ``unknown_parameter_XX``
# entities, but nothing told upstream they exist.  Log a single WARNING
# per (device, parameter) per session with everything needed to write a
# table entry, asking the user to report it.

_reported_unknown_params: set[tuple[str, str]] = set()


def report_unknown_fan_param(
    dev_id: str,
    model: str | None,
    strategy: HvacStrategy | None,
    payload: SchemaT,
) -> None:
    """Log once per (device, parameter) when a 2411 param is unmapped.

    Detection compares against the vendor-effective table (base plus
    overlay), so an ID missing only for this vendor is still reported —
    exactly the evidence needed to extend the overlay.  Payloads without
    a ``value`` key are poll-request echoes (no data to learn from) and
    are skipped.

    :param dev_id: The fan device ID the parameter was reported by/for.
    :type dev_id: str
    :param model: The unit's 10E0 model string, if seen.
    :type model: str | None
    :param strategy: The vendor strategy in effect, if any.
    :type strategy: HvacStrategy | None
    :param payload: The flattened 2411 payload dictionary.
    :type payload: SchemaT
    """
    param_id = str(payload.get("parameter", "")).upper()
    if not param_id or "value" not in payload:
        return

    table = strategy.fan_params if strategy else None
    if table is not None and param_id in table:
        return
    if table is None:
        # No strategy resolved: compare against the vendor-neutral base
        # table, which is what context-free parsing used.
        if param_id in _2411_PARAMS_SCHEMA:
            return

    key = (dev_id, param_id)
    if key in _reported_unknown_params:
        return
    _reported_unknown_params.add(key)

    scheme = getattr(strategy, "scheme", None) or "orcon (default)"
    _LOGGER.warning(
        "%s reported unknown 2411 fan parameter %s (scheme=%r, model=%r): "
        "value=%r min=%r max=%r precision=%r — if this is a genuine "
        "parameter of your unit, please open an issue at "
        "https://github.com/ramses-rf/ramses_cc/issues with this line",
        dev_id,
        param_id,
        scheme,
        model or "unknown",
        payload.get("value"),
        payload.get("min_value"),
        payload.get("max_value"),
        payload.get("precision"),
    )
