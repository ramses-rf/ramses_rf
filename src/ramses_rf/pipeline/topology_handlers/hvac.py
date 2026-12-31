"""RAMSES RF - CQRS Ventilation & HVAC Topology Handler."""

from __future__ import annotations

import logging
from collections.abc import Callable

from ramses_rf.const import DevType
from ramses_rf.enums import TopologyAction
from ramses_rf.messages.core import Message
from ramses_rf.models import TopologyChangedEvent
from ramses_rf.pipeline.topology_handlers.base import TopologyHandler
from ramses_rf.protocol.fingerprints import is_energy_meter_frame
from ramses_rf.protocol.ramses import (
    HOUSEKEEPING_REPLY_CODES,
    HVAC_KLASS_BY_VC_PAIR,
    VMI_REQUEST_CODES,
)
from ramses_rf.typing import SchemaT
from ramses_tx.const import Code, Verb

_LOGGER = logging.getLogger(__name__)

# VC pairs that are strong evidence a device is a FAN (broadcasts/responds
# with ventilation status).  A real FAN sends these as src.  An RP on a
# 'VMI only' request code is also FAN evidence — the device is servicing
# display-type queries, i.e. it is the endpoint (housekeeping replies
# such as RP 10E0 are excluded: every addressable device sends those).
_FAN_EVIDENCE: frozenset[tuple[Verb, Code]] = frozenset(
    {
        (Verb.I_, Code._31D9),
        (Verb.I_, Code._31DA),
        (Verb.RP, Code._31DA),
        (Verb.RP, Code._2411),  # FAN responds to 2411 parameter requests
    }
    | {
        (Verb.RP, code)
        for code in VMI_REQUEST_CODES
        if code not in HOUSEKEEPING_REPLY_CODES
    }
)

# VC pairs that are strong evidence a device is NOT a FAN but a
# remote/display (DIS/REM):
# - RQ 31DA: a DIS/REM requests fan status from the FAN (a FAN never
#   sends RQ 31DA as src).
# - RQ 2411: a DIS/REM requests 2411 parameters from the FAN (a FAN
#   never sends RQ 2411 as src — it responds with RP 2411).
# - I 22F1: a DIS/REM sends fan-mode commands to the FAN (a FAN never
#   sends I 22F1 as src — it receives them).
_NON_FAN_EVIDENCE: frozenset[tuple[Verb, Code]] = frozenset(
    {
        (Verb.RQ, Code._31DA),
        (Verb.RQ, Code._2411),
        (Verb.I_, Code._22F1),
    }
)

# VC pairs that are definitive evidence a device is a CO2 sensor.
# I 1298 is the CO2 level broadcast — no other HVAC device type sends it.
# A CO2 sensor with integrated remote buttons sends both I 1298 (CO2)
# and RQ 2411 / I 22F1 (remote).  The CO2 evidence must take precedence
# over the DIS/REM evidence to avoid mis-promoting a CO2 to DIS.
_CO2_EVIDENCE: frozenset[tuple[Verb, Code]] = frozenset(
    {(Verb.I_, Code._1298)}
)

# Minimum number of contradictory packets before reclassifying.
_RECLASSIFY_THRESHOLD: int = 3

# HVAC device types that a CO2 sensor could be mistaken for.  The
# direct CO2 promotion rule (I 1298) only fires for these types —
# not the generic "hvac_device" or unknown devices, which are left
# to the standard eavesdrop-gated VC pair promotion.
# FAN is deliberately excluded: a FAN with an integrated CO2 sensor
# (e.g. an Orcon HRV) legitimately broadcasts I 1298 while remaining
# a FAN.  A FAN-typed device that is really a CO2+remote hybrid (sends
# I 1298 plus only non-FAN traffic) still reaches CO2 via the
# FAN-contradiction path below.
_CO2_PROMOTABLE: frozenset[DevType] = frozenset(
    {DevType.REM, DevType.DIS, DevType.HUM}
)

# Classes that may be promoted/migrated directly to DevType.EMR on
# confirmed VMS-02J52 frames (untyped/generic HVAC devices, or legacy
# CO2 entries from before VMS-02J52 was reclassified).  Specific non-CO2
# classes like FAN, REM, DIS, and HUM are deliberately excluded.
_EMR_PROMOTABLE: frozenset[str | None] = frozenset(
    {
        None,
        DevType.DEV,
        DevType.HVC,
        DevType.CO2,
        "generic_device",
        "hvac_device",
        "co2_sensor",
    }
)


class HvacTopologyHandler(TopologyHandler):
    """CQRS Topology Handler for Ventilation and HVAC devices."""

    def __init__(
        self,
        emit_event_cb: Callable[[TopologyChangedEvent], None],
        enable_eavesdrop: bool = False,
        device_class_lookup_cb: Callable[[str], SchemaT | None] | None = None,
    ) -> None:
        """Initialize the handler with per-device evidence tracking.

        :param emit_event_cb: Callback to emit topology events.
        :param enable_eavesdrop: If True, heuristic class promotions are enabled.
        :param device_class_lookup_cb: Optional callback to look up the
            current device traits (dict with "class", "locked", etc.)
            by device_id.  Used to detect contradictions between the
            known_list class and observed message patterns.
        """
        super().__init__(
            emit_event_cb,
            enable_eavesdrop=enable_eavesdrop,
            device_class_lookup_cb=device_class_lookup_cb,
        )
        # Per-device evidence: {device_id: {"fan": int, "non_fan": int,
        # "co2": int, "recv_fan": int}}
        self._evidence: dict[str, dict[str, int]] = {}

    def consume(self, msg: Message) -> None:
        """Evaluate HVAC class promotion rules.

        :param msg: The incoming message envelope.
        :type msg: Message
        """
        msg_verb = msg.header.verb
        msg_code = str(msg.header.code)
        src_id = msg.src.id
        has_src = src_id != "--:------"

        # Look up the source device's current traits and accumulated
        # evidence once — used by both the eavesdrop promotions below
        # and the contradiction/CO2 rules.  A FAN-typed device, or one
        # that has already shown FAN behaviour, broadcasts I 1298 as a
        # FAN feature (integrated CO2 sensor), not a CO2 signature.
        src_traits = (
            self._device_class_lookup_cb(src_id)
            if has_src and self._device_class_lookup_cb
            else None
        )
        src_is_fan = (
            src_traits is not None and src_traits.get("class") == DevType.FAN
        ) or self._evidence.get(src_id, {}).get("fan", 0) > 0

        # --- Standard promotion via VC pair lookup ---
        # Only run heuristic promotions when eavesdrop is enabled.
        if self._enable_eavesdrop:
            dev_class = None
            for (
                schema_verb,
                schema_code,
            ), dev_class_name in HVAC_KLASS_BY_VC_PAIR.items():
                if (schema_verb is None or schema_verb == msg_verb) and str(
                    schema_code
                ) == msg_code:
                    dev_class = dev_class_name
                    break

            if dev_class:
                if (
                    has_src
                    and getattr(msg.src, "type", None)
                    not in ("01", DevType.CTL)
                    and not (dev_class == DevType.CO2 and src_is_fan)
                ):
                    self._emit(
                        TopologyChangedEvent(
                            action=TopologyAction.UPDATE_DEVICE_CLASS,
                            device_id=msg.src.id,
                            metadata={"device_class": dev_class},
                            causation="Rule_HVAC_Signature_Source",
                        )
                    )

                if (
                    msg.dst.id != "--:------"
                    and msg.dst.id != msg.src.id
                    and getattr(msg.dst, "type", None)
                    not in ("01", DevType.CTL)
                ):
                    self._emit(
                        TopologyChangedEvent(
                            action=TopologyAction.UPDATE_DEVICE_CLASS,
                            device_id=msg.dst.id,
                            metadata={"device_class": dev_class},
                            causation="Rule_HVAC_Signature_Target",
                        )
                    )

        # --- Contradiction detection: FAN misclassified as DIS/REM ---
        # Track evidence for the src device.  If a device currently typed
        # as FAN only sends RQ 31DA (non-FAN behavior) and never sends
        # I/RP 31DA or I 31D9 (FAN behavior), it is likely a DIS or REM
        #
        # A physical REM has no display and does not request 2411
        # parameters. A directed RQ 2411 from a non-faked device is direct
        # DIS evidence. Faked REMs remain excluded because integrations may
        # use them as a compatibility source for FAN parameter commands.
        # See ramses_rf issue 1160.
        #
        # Other non-FAN evidence still uses the contradiction threshold for
        # devices that were wrongly promoted to FAN.
        if has_src:
            vc = (msg_verb, msg.header.code)

            # Check for contradiction: device is typed FAN but behaves
            # like a DIS/REM.  We look up the current device traits via
            # the callback (msg.src.type is only the address prefix,
            # not the device class).
            current_class = src_traits.get("class") if src_traits else None
            is_locked = bool(src_traits.get("locked")) if src_traits else False
            is_faked = bool(src_traits.get("faked")) if src_traits else False

            ev = self._evidence.setdefault(
                src_id,
                {"fan": 0, "non_fan": 0, "co2": 0, "recv_fan": 0},
            )
            if vc in _FAN_EVIDENCE:
                ev["fan"] += 1
            elif vc in _CO2_EVIDENCE:
                ev["co2"] += 1
            elif vc in _NON_FAN_EVIDENCE and not (
                vc == (Verb.RQ, Code._2411) and is_faked
            ):
                ev["non_fan"] += 1

            # Receive-direction evidence: a real FAN is also the
            # *target* of requests from bound remotes and displays —
            # the same VC pairs that classify the sender as non-FAN.
            # A standalone CO2 sensor receives none.  Gateway-originated
            # probes (18: src, e.g. eavesdrop RQ 2411) don't count —
            # the reply (or its absence) is the evidence, not the
            # request itself.
            dst_id = msg.dst.id
            if (
                dst_id != "--:------"
                and dst_id != src_id
                and vc in _NON_FAN_EVIDENCE
                and not src_id.startswith("18:")
            ):
                self._evidence.setdefault(
                    dst_id,
                    {"fan": 0, "non_fan": 0, "co2": 0, "recv_fan": 0},
                )["recv_fan"] += 1

            # --- Direct EMR (RF kWh energy meter) promotion ---
            # Itho / Klimaatgarant VMS-02J52 RF kWh meters live under
            # both 29: and 37: prefixes and send 13/14-byte RP/I 2401
            # frames (decoded with energy_e1..e3) as well as 10E0 with
            # description "VMS-02J52".  Promoting on the decoded
            # energy_e1 key guarantees 2/4-byte OpenTherm 2401 frames
            # from OTB (10:) are never matched, and migrating legacy
            # cached VMS-02J52 entries from CO2 -> EMR happens
            # automatically unless the user locked the class.
            msg_data = getattr(msg, "data", None)
            src_prefix = getattr(msg.src, "type", None) or src_id[:2]
            if (
                not is_locked
                and current_class in _EMR_PROMOTABLE
                and is_energy_meter_frame(
                    src_prefix, msg_verb, msg.header.code, msg_data
                )
            ):
                causation = (
                    "Rule_HVAC_2401_EnergyMeter_to_EMR"
                    if msg.header.code == Code._2401
                    else "Rule_HVAC_10E0_VMS02J52_to_EMR"
                )
                self._emit(
                    TopologyChangedEvent(
                        action=TopologyAction.UPDATE_DEVICE_CLASS,
                        device_id=src_id,
                        metadata={"device_class": DevType.EMR},
                        causation=causation,
                    )
                )

            # --- Direct CO2 promotion ---
            # I 1298 is the CO2 level broadcast.  A standalone CO2
            # sensor sends it, but so does a FAN with an integrated
            # CO2 sensor (e.g. an Orcon HRV) — for those the broadcast
            # is a FAN feature, not a reclassification signature.
            # Promote to CO2 only when the device has never shown FAN
            # behaviour (fan broadcasts or servicing display-type
            # requests).  This handles the case where the device was
            # already promoted to DIS (e.g. via RQ 2411 active probing)
            # before the first I 1298 was received.
            # Only fires for devices with a specific HVAC class (REM,
            # DIS, HUM) — not the generic "hvac_device", unknown
            # devices, or FAN-typed devices, which are left to the
            # standard eavesdrop-gated VC pair promotion and the
            # FAN-contradiction path below.
            if (
                vc in _CO2_EVIDENCE
                and not is_locked
                and current_class in _CO2_PROMOTABLE
                and ev["fan"] == 0
            ):
                self._emit(
                    TopologyChangedEvent(
                        action=TopologyAction.UPDATE_DEVICE_CLASS,
                        device_id=src_id,
                        metadata={"device_class": DevType.CO2},
                        causation="Rule_HVAC_1298_Signature_to_CO2",
                    )
                )
            dst_traits = (
                self._device_class_lookup_cb(msg.dst.id)
                if self._device_class_lookup_cb and msg.dst.id != "--:------"
                else None
            )
            is_fan_target = (
                dst_traits is not None
                and dst_traits.get("class") == DevType.FAN
            ) or msg.dst.id.startswith("32:")

            is_physical_display_request = (
                vc == (Verb.RQ, Code._2411)
                and current_class == DevType.REM
                and is_fan_target
                and not is_faked
            )
            if is_physical_display_request and not is_locked:
                # A CO2 sensor with integrated remote buttons sends both
                # I 1298 (CO2 level) and RQ 2411 (display request).  The
                # CO2 evidence is definitive — no other HVAC device type
                # sends I 1298.  Promote to CO2 instead of DIS when CO2
                # evidence has been seen, to avoid mis-classifying a
                # hybrid CO2+REM as a display.
                target_class = DevType.CO2 if ev["co2"] > 0 else DevType.DIS
                causation = (
                    "Rule_HVAC_2411_Request_Source_to_CO2"
                    if ev["co2"] > 0
                    else "Rule_HVAC_2411_Request_Source_to_DIS"
                )
                self._emit(
                    TopologyChangedEvent(
                        action=TopologyAction.UPDATE_DEVICE_CLASS,
                        device_id=src_id,
                        metadata={"device_class": target_class},
                        causation=causation,
                    )
                )

            if (
                current_class == DevType.FAN
                and ev["non_fan"] >= _RECLASSIFY_THRESHOLD
                and ev["fan"] == 0
            ):
                if is_locked:
                    # User has explicitly locked this device's class.
                    # Log once at INFO level and do not emit a
                    # reclassification event — _locked means "don't
                    # touch this".
                    if not ev.get("warned_locked", False):
                        _LOGGER.info(
                            "Device %s is typed as FAN but behaves as "
                            "a DIS/REM (%d non-FAN packets, 0 FAN "
                            "packets) — class is locked by user, "
                            "not reclassifying",
                            src_id,
                            ev["non_fan"],
                        )
                        ev["warned_locked"] = True
                else:
                    # If CO2 evidence is present, promote to CO2
                    # instead of DIS — I 1298 is definitive for CO2.
                    target_class = (
                        DevType.CO2 if ev["co2"] > 0 else DevType.DIS
                    )
                    causation = (
                        "Rule_HVAC_Contradiction_FAN_to_CO2"
                        if ev["co2"] > 0
                        else "Rule_HVAC_Contradiction_FAN_to_DIS"
                    )
                    # Emit the reclassification event every time (the
                    # SSOT update is idempotent, and this ensures the
                    # discovery/config flow sees the suggestion even
                    # if it was missed on the first emit).
                    self._emit(
                        TopologyChangedEvent(
                            action=TopologyAction.UPDATE_DEVICE_CLASS,
                            device_id=src_id,
                            metadata={"device_class": target_class},
                            causation=causation,
                        )
                    )
                    # Warn only once per session to avoid log spam.
                    # The device object stays as FAN (notify-only
                    # strategy) so the class lookup keeps returning
                    # FAN — the warned flag prevents repeat warnings
                    # until the user accepts the change via the config
                    # flow (which reloads the integration and resets
                    # the handler).
                    if not ev.get("warned", False):
                        _LOGGER.warning(
                            "Device %s is typed as FAN but has only "
                            "sent RQ 31DA / I 22F1 (%d packets) and "
                            "never I/RP 31DA or I 31D9 — suggesting "
                            "reclassification to DIS (likely a "
                            "display/remote, not a ventilator).  Run "
                            "the discovery/config flow to accept this "
                            "change, or add '_locked: true' to "
                            "suppress this warning.",
                            src_id,
                            ev["non_fan"],
                        )
                        ev["warned"] = True

            # --- Quiet CO2 sensor: FAN-typed, broadcasts only I 1298 ---
            # A standalone CO2 sensor in the 32: domain never services
            # the fan domain — it sends no FAN signatures and receives
            # no fan-domain requests — while a FAN with an integrated
            # CO2 sensor always does at least one (broadcasts 31DA/31D9
            # or is polled by bound remotes/displays).  This catches
            # pure sensors that the non-FAN contradiction path cannot
            # reach (they never accumulate non_fan evidence).  Gated
            # on the broadcast count for stability (issue 1287).
            if (
                current_class == DevType.FAN
                and not is_locked
                and not is_faked
                and ev["co2"] >= _RECLASSIFY_THRESHOLD
                and ev["fan"] == 0
                and ev["recv_fan"] == 0
            ):
                self._emit(
                    TopologyChangedEvent(
                        action=TopologyAction.UPDATE_DEVICE_CLASS,
                        device_id=src_id,
                        metadata={"device_class": DevType.CO2},
                        causation="Rule_HVAC_Quiet_1298_FAN_to_CO2",
                    )
                )
                if not ev.get("warned_quiet_co2", False):
                    _LOGGER.warning(
                        "Device %s is typed as FAN but has only "
                        "broadcast I 1298 (%d packets) and never sent "
                        "FAN signatures or received fan-domain "
                        "requests — suggesting reclassification to "
                        "CO2 (likely a standalone CO2 sensor).  Run "
                        "the discovery/config flow to accept this "
                        "change, or add '_locked: true' to suppress "
                        "this warning.",
                        src_id,
                        ev["co2"],
                    )
                    ev["warned_quiet_co2"] = True
