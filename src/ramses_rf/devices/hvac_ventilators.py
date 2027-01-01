"""RAMSES RF - HVAC Ventilator & Gateway Devices."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import timedelta as td
from typing import Any, cast

from ramses_rf import exceptions as exc
from ramses_rf.address import HGI_DEV_ADDR, Address
from ramses_rf.commands.core import Command as Intent
from ramses_rf.const import (
    HEARTBEAT_TIMEOUT_FAN,
    HEARTBEAT_TIMEOUT_FILTER,
    SZ_AIR_QUALITY,
    SZ_AIR_QUALITY_BASIS,
    SZ_BYPASS_MODE,
    SZ_BYPASS_POSITION,
    SZ_BYPASS_STATE,
    SZ_CO2_LEVEL,
    SZ_EXHAUST_FAN_SPEED,
    SZ_EXHAUST_FLOW,
    SZ_EXHAUST_TEMP,
    SZ_FAN_INFO,
    SZ_FAN_MODE,
    SZ_FAN_RATE,
    SZ_FILTER_DIRTY,
    SZ_FILTER_REMAINING,
    SZ_FILTER_REMAINING_PERCENT,
    SZ_FROST_CYCLE,
    SZ_HAS_FAULT,
    SZ_INDOOR_HUMIDITY,
    SZ_INDOOR_TEMP,
    SZ_OUTDOOR_HUMIDITY,
    SZ_OUTDOOR_TEMP,
    SZ_POST_HEAT,
    SZ_PRE_HEAT,
    SZ_REMAINING_MINS,
    SZ_REQUEST_REASON,
    SZ_REQUEST_SPEED,
    SZ_SPEED_CAPABILITIES,
    SZ_SUPPLY_FAN_SPEED,
    SZ_SUPPLY_FLOW,
    SZ_SUPPLY_TEMP,
    SZ_TEMPERATURE,
    DevType,
)
from ramses_rf.enums import Action
from ramses_rf.helpers import shrink
from ramses_rf.messages import Message
from ramses_rf.models import DeviceTraits, HvacState
from ramses_rf.models.hvac_schemas import (
    _2411_ENCODABLE_DATA_TYPES,
    _2411_PARAMS_SCHEMA,
    FanParamInfo,
)
from ramses_rf.payloads.hvac import HvacFanParamPayload
from ramses_rf.typing import SchemaT
from ramses_tx import Priority
from ramses_tx.typing import DeviceIdT

from .dev_base import DeviceHvac, HgiGateway

# TODO: Switch this module to utilise the (run-time) decorator design pattern...
# - https://refactoring.guru/design-patterns/decorator/python/example
# - will probably need setattr()?
# BaseComponents: FAN (HRU, PIV, EXT), SENsor (CO2, HUM, TEMp), SWItch (RFS gateway?)
# - a device could be a combination of above (e.g. Spider Gateway)
# Track binding for SWI (HA service call) & SEN (HA trigger) to FAN/other

# Challenges:
# - may need two-tier system (HVAC -> FAN|SEN|SWI -> command class)
# - thus, Composite design pattern may be more appropriate


_LOGGER = logging.getLogger(__name__)


class FilterChange(DeviceHvac):  # FAN: 10D0
    """The filter state sensor (10D0)."""

    _SLUG: str = DevType.FAN
    _HEARTBEAT_TIMEOUT: td = HEARTBEAT_TIMEOUT_FILTER

    _supports_10d0: bool = False

    def __init__(  # type: ignore[explicit-any]  # passthrough to super
        self, *args: Any, traits: DeviceTraits | None = None, **kwargs: Any
    ) -> None:
        """Initialize the FilterChange class and start daily polling.

        :param args: Positional arguments passed to the parent class
        :param traits: Strictly typed traits object for device creation
        :param kwargs: Keyword arguments passed to the parent class
        """
        super().__init__(*args, traits=traits, **kwargs)
        if not hasattr(self, "hvac_state"):
            self.hvac_state = HvacState()

    async def filter_remaining(self) -> int | None:
        """Return the remaining days until filter change is needed.

        :return: Number of days remaining until filter change, or None if
                 not available
        :rtype: int | None
        """
        return self.hvac_state.filter_remaining_days

    async def filter_remaining_percent(self) -> float | None:
        """Return the remaining filter life as a percentage.

        :return: Percentage of filter life remaining (0-100), or None if
                 not available
        :rtype: float | None
        """
        return self.hvac_state.filter_remaining_percent


class RfsGateway(DeviceHvac):  # RFS: (spIDer gateway)
    """The spIDer gateway base class."""

    _SLUG: str = DevType.RFS

    def __init__(  # type: ignore[explicit-any]  # passthrough to super
        self, *args: Any, traits: DeviceTraits | None = None, **kwargs: Any
    ) -> None:
        """Initialize the RFS gateway.

        :param args: Positional arguments passed to the parent class
        :param traits: Strictly typed traits object for device creation
        :param kwargs: Keyword arguments passed to the parent class
        """
        super().__init__(*args, traits=traits, **kwargs)
        if not hasattr(self, "hvac_state"):
            self.hvac_state = HvacState()

        self._child_id = "hv"  # NOTE: domain_id


class HvacVentilator(FilterChange):  # FAN: RP/31DA, I/31D[9A], 2411
    """The FAN (ventilation) class.

    The cardinal codes are 31D9, 31DA.  Signature is RP/31DA.

    Also handles 2411 parameter messages for configuration.
    Since 2411 is not supported by all vendors, discovery is used to
    determine if it is supported.
    Since more than 1 different parameters can be sent on 2411 messages,
    we process these in the dedicated _handle_2411_message method.
    """

    # Itho Daalderop (NL)
    # Heatrae Sadia (UK)
    # Nuaire (UK), e.g. DRI-ECO-PIV
    # Orcon/Ventiline
    # ClimaRad (NL)
    # Vasco (B)

    _SLUG: str = DevType.FAN
    # FANs broadcast 31D9/31DA every ~90 seconds, so 15 minutes of
    # silence (~10 missed broadcasts) indicates the device is offline.
    _HEARTBEAT_TIMEOUT: td = HEARTBEAT_TIMEOUT_FAN

    # FAN-specific instance attributes (initialized in _init_fan_state)
    _supports_2411: bool
    _params_2411: dict[str, float]
    _params_2411_schema: dict[str, FanParamInfo]
    _initialized_callback: Callable[[], None] | None
    _param_update_callback: Callable[[str, Any], None] | None  # type: ignore[explicit-any]  # heterogeneous 2411 value
    _hgi: HgiGateway | None
    _bound_devices: dict[str, str]
    _remote_ids: set[DeviceIdT]
    _sensor_ids: set[DeviceIdT]

    def __init__(  # type: ignore[explicit-any]  # passthrough to super
        self, *args: Any, traits: DeviceTraits | None = None, **kwargs: Any
    ) -> None:
        """Initialize the HvacVentilator.

        :param args: Positional arguments passed to the parent class
        :param traits: Strictly typed traits object for device creation
        :param kwargs: Keyword arguments passed to the parent class
        """
        super().__init__(*args, traits=traits, **kwargs)
        self._init_fan_state()

    def _init_fan_state(self) -> None:
        """Initialize FAN-specific instance attributes (idempotent)."""
        self.__dict__.setdefault("_supports_2411", False)
        self.__dict__.setdefault("_params_2411", {})
        self.__dict__.setdefault("_params_2411_schema", {})
        self.__dict__.setdefault("_initialized_callback", None)
        self.__dict__.setdefault("_param_update_callback", None)
        self.__dict__.setdefault("_hgi", None)
        self.__dict__.setdefault("_bound_devices", {})
        self.__dict__.setdefault("_remote_ids", set())
        self.__dict__.setdefault("_sensor_ids", set())
        if not hasattr(self, "hvac_state"):
            self.hvac_state = HvacState()

    def _update_schema(  # type: ignore[explicit-any]  # schema-tree kwargs
        self, **schema: Any
    ) -> None:
        """Update this FAN with its remotes/sensors membership from schema.

        Unlike heating Parent/Child, this does NOT use the shared
        ``Parent``/``_apply_topology_link`` machinery — it's a
        lightweight, HVAC-specific membership list that records which
        REM/CO2 devices belong to this FAN.

        Also sets ``_parent_fan`` if applicable, so that
        ramses_cc can group them using the schema.

        :param schema: Keyword arguments representing the FAN schema
                       (expects ``remotes`` and/or ``sensors`` keys).
        :type schema: Any
        """
        from ramses_rf.schemas import (
            SCH_VCS,
            SZ_REMOTES,
            SZ_SENSORS,
        )

        schema = shrink(SCH_VCS(schema))
        for dev_id in schema.get(SZ_REMOTES, []):
            child = self._gateway.device_registry.get_device(
                dev_id
            )  # ensure exists
            self._remote_ids.add(cast(DeviceIdT, dev_id))
            # 6d: set bidirectional parent link on the child
            if hasattr(child, "_parent_fan"):
                child._parent_fan = self
        for dev_id in schema.get(SZ_SENSORS, []):
            child = self._gateway.device_registry.get_device(
                dev_id
            )  # ensure exists
            self._sensor_ids.add(cast(DeviceIdT, dev_id))
            # 6d: set bidirectional parent link on the child
            if hasattr(child, "_parent_fan"):
                child._parent_fan = self

    async def schema(self) -> SchemaT:
        """Return the FAN's schema (remotes/sensors membership).

        :returns: A schema dictionary with remotes and sensors lists.
        :rtype: SchemaT
        """
        from ramses_rf.schemas import (
            SZ_REMOTES,
            SZ_SENSORS,
        )

        result: SchemaT = {}
        if self._remote_ids:
            result[SZ_REMOTES] = sorted(self._remote_ids)
        if self._sensor_ids:
            result[SZ_SENSORS] = sorted(self._sensor_ids)
        return result

    def set_initialized_callback(
        self, callback: Callable[[], None] | None
    ) -> None:
        """Set a callback to be executed when next message is received.

        The callback will be used exactly once to indicate that the
        device is fully functional. In ramses_cc, 2411 entities are
        created - on the fly - only for devices that support them.

        :param callback: A callable that takes no arguments and returns
            None. If None, any existing callback will be cleared.
        :type callback: Callable[[], None] | None
        :raises ValueError: If the callback is not callable and not None
        """
        if callback is not None and not callable(callback):
            raise ValueError("Callback must be callable or None")

        self._initialized_callback = callback
        if callback is not None:
            _LOGGER.debug("Initialization callback set for %s", self.id)

    def _handle_initialized_callback(self) -> None:
        """Handle the initialization callback.

        This method is called when the device has been fully initialized and
        is ready to process commands. It triggers any registered initialization
        callbacks and performs necessary setup for 2411 parameter support.

        The callback fires on the first message from the device, before 2411
        support is confirmed.  This is intentional: the callback's job is to
        trigger 2411 discovery (ramses_cc sends RQ 2411 packets), so it must
        fire before ``supports_2411`` is set.  See ramses_cc issue 851.
        """
        if self._initialized_callback is not None:
            _LOGGER.debug("FAN device initialized: %s", self.id)
            if callable(self._initialized_callback):
                try:
                    self._initialized_callback()
                except Exception as ex:
                    _LOGGER.warning("Error in initialized_callback: %s", ex)
                finally:
                    # Clear the callback so it's only called once
                    self._initialized_callback = None

    def set_param_update_callback(  # type: ignore[explicit-any]  # heterogeneous 2411 value
        self, callback: Callable[[str, Any], None] | None
    ) -> None:
        """Set a callback to be called when 2411 parameters are updated.

        This method registers a callback function that will be invoked
        whenever a 2411 parameter is updated. The callback receives the
        parameter ID and its new value as arguments.

        Since 2411 parameters are configuration entities, we are not
        polling for them and we update them immediately after receiving a
        2411 message. We don't wait for them, we only process when we see
        a 2411 response for our device. The request may have come from
        another REM or DIS, but we will update to that as well.

        :param callback: A callable that will be invoked with (param_id, value)
                         when a 2411 parameter is updated, or None to clear
                         the current callback
        :type callback: Callable[[str, Any], None] | None
        """
        self._param_update_callback = callback

    def _handle_param_update(  # type: ignore[explicit-any]  # heterogeneous 2411 value
        self, parameter_id: str, value: Any
    ) -> None:
        """Handle a parameter update and notify listeners.

        This method processes parameter updates and notifies any registered
        callbacks of the change. It ensures thread safety and handles any
        exceptions that may occur during callback execution.

        :param parameter_id: The ID of the parameter that was updated
        :type parameter_id: str
        :param value: The new value of the parameter
        :type value: float
        """
        if callable(self._param_update_callback):
            try:
                self._param_update_callback(parameter_id, value)
            except Exception as ex:
                _LOGGER.warning("Error in param_update_callback: %s", ex)

    @property
    def supports_2411(self) -> bool:
        """Return whether this device supports 2411 parameters.

        :return: True if the device supports 2411 parameters, False otherwise
        :rtype: bool
        """
        return self._supports_2411

    @property
    def supports_10d0(self) -> bool:
        """Return whether this device supports 10D0 Filter RP.

        :return: True if the device supports 10D0 filter state, False otherwise
        :rtype: bool
        """
        return self._supports_10d0

    @property
    def hgi(self) -> HgiGateway | None:
        """Return the HGI (Home Gateway Interface) device if available.

        The HGI device provides additional functionality for certain operations.

        :return: The HGI device instance, or None if not available
        :rtype: float | None
        """
        if (
            self._hgi is None
            and self._gateway
            and hasattr(self._gateway, "hgi")
        ):
            self._hgi = self._gateway.hgi
        return self._hgi

    async def async_probe_10d0_support(self) -> bool:
        """Send initial 10D0 RQ to probe for Filter Remaining support.

        This method is called by ramses_cc during FAN device initialization to
        probe for 10D0 (Filter) support before entity creation.

        :return: True if probe was sent successfully (not if device supports 10D0)
        :rtype: bool
        """
        if self._supports_10d0:
            return True  # Already confirmed

        # Send RQ 10D0 Filter Remaining to probe support
        try:
            intent = Intent(
                src=Address(self.hgi.id) if self.hgi else HGI_DEV_ADDR,
                dst=Address(self.id),
                action=Action.GET_HVAC_FAN_10D0,
                data={},
            )
            await self._gateway.dispatcher.send(intent)
            _LOGGER.debug("Sent 10D0 discovery probe to %s", self.id)
            return True

        except Exception as ex:
            _LOGGER.debug("Failed to send 10D0 probe to %s: %s", self.id, ex)
            return False

    async def async_probe_2411_support(self) -> bool:
        """Send initial 2411 RQ to probe for parameter support.

        This restores the discovery behavior that was removed in ramses_rf 0.58.3.
        Sends RQ for param 0x07, the lowest parameter ID mapped in every
        vendor table (including Meltem's disjoint Kennzahl namespace, where
        the previously used 0x01 does not exist).  If the device responds,
        _supports_2411 will be set to True by the response handler
        (_handle_2411_message).

        This method is called by ramses_cc during FAN device initialization to
        probe for 2411 parameter support before entity creation.

        :return: True if probe was sent successfully (not if device supports 2411)
        :rtype: bool

        .. note::
           See ramses_cc issue 851 for context on why this is needed.
        """
        if self._supports_2411:
            return True  # Already confirmed

        # Send RQ for param 0x07 to probe support
        try:
            intent = Intent(
                src=Address(self.hgi.id) if self.hgi else HGI_DEV_ADDR,
                dst=Address(self.id),
                action=Action.GET_FAN_PARAM,
                data={
                    "param_id": "07"
                },  # Param 0x07 (mapped in every vendor table, incl. Meltem)
            )
            await self._gateway.dispatcher.send(intent)
            _LOGGER.debug("Sent 2411 discovery probe to %s", self.id)
            return True

        except Exception as ex:
            _LOGGER.debug("Failed to send 2411 probe to %s: %s", self.id, ex)
            return False

    def get_2411_param(self, parameter_id: str) -> float | None:
        """Get a 2411 parameter value.

        :param parameter_id: The parameter ID to retrieve.
        :type parameter_id: str
        :return: The parameter value if found, None otherwise
        :rtype: float | None
        """
        return self._params_2411.get(parameter_id)

    def set_2411_param(self, parameter_id: str, value: float) -> bool:
        """Set a 2411 parameter value.

        :param parameter_id: The parameter ID to retrieve.
        :type parameter_id: str
        :param value: The parameter value to set.
        :type value: float
        :return: True if the parameter was set, False otherwise
        :rtype: bool
        """
        if not self._supports_2411:
            _LOGGER.warning(
                "Device %s doesn't support 2411 parameters", self.id
            )
            return False

        self._params_2411[parameter_id] = value
        return True

    def get_fan_param(self, parameter_id: str) -> float | None:
        """Retrieve a fan parameter value from the device's message store.

        This wrapper method gets a specific parameter value for a FAN device
        stored in _params_2411 dict. It first makes sure we use the proper
        param_id format.

        :param parameter_id: The parameter ID to retrieve.
        :type parameter_id: str
        :return: The parameter value if found, None otherwise
        :rtype: float | None
        """
        # Ensure param_id is uppercase and strip leading zeros for
        # consistency with get_fan_param
        param_id = (
            str(parameter_id).upper().lstrip("0") or "0"
        )  # Handle case where param_id is "0"

        param_value = self.get_2411_param(param_id)
        if param_value is not None:
            return param_value
        else:
            _LOGGER.debug("Parameter %s not found for %s", param_id, self.id)
            return None

    def _handle_2411_message(self, msg: Message) -> None:
        """Handle incoming 2411 parameter messages.

        This method processes 2411 parameter update messages, updates the
        device's message store, and triggers any registered parameter update
        callbacks. It handles parameter value normalization and validation.

        :param msg: The incoming 2411 message
        :type msg: Message to process
        """
        if not hasattr(msg, "payload") or not isinstance(msg.payload, dict):
            _LOGGER.debug("Invalid 2411 message format: %s", msg)
            return

        self._store_2411_param_schema(msg)

        param_id = msg.payload.get("parameter")
        param_value = msg.payload.get("value")

        if not param_id or param_value is None:
            _LOGGER.debug(
                "Missing parameter ID or value in 2411 message: %s", msg
            )
            return

        # Normalize param_id: uppercase and strip leading zeros for
        # consistency with get_fan_param
        param_id = str(param_id).upper().lstrip("0") or "0"

        # Mark that we support 2411 parameters
        if not self._supports_2411:
            self._supports_2411 = True
            _LOGGER.debug("Device %s supports 2411 parameters", self.id)

        # Normalize the value if needed
        if param_id == "75" and isinstance(param_value, (int, float)):
            param_value = round(float(param_value), 1)
        elif param_id in ("52", "95"):  # Percentage parameters
            # Keep precision for percentages
            param_value = round(float(param_value), 3)

        # Store in params
        old_value = self.get_2411_param(param_id)
        self.set_2411_param(param_id, param_value)

        # Log the update
        _LOGGER.debug(
            "Updated 2411 parameter %s: %s (was: %s) for %s",
            param_id,
            param_value,
            old_value,
            self.id,
        )

        # call the 2411 parameter update callback
        self._handle_param_update(param_id, param_value)

    def _store_2411_param_schema(self, msg: Message) -> None:
        """Cache the device-reported parameter definition from a 2411 frame.

        A fan states each parameter's data_type/min/max/precision in its RP
        and I 2411 payloads. That definition is authoritative for this
        device and takes precedence over the static `_2411_PARAMS_SCHEMA`
        when the parameter is written (they can differ per device family,
        e.g. param 52 is a timer on some models and sensor sensitivity on
        others). See https://github.com/ramses-rf/ramses_rf/issues/1332.

        Incomplete replies (short N/A payloads, sentinel fields) and data
        types the command builders cannot encode are ignored, so a write
        falls back to the static schema instead of failing.

        :param msg: The incoming 2411 message
        :type msg: Message
        """
        if (
            msg.src.id != self.id
        ):  # only the fan's own frames are authoritative
            return
        try:
            definition = HvacFanParamPayload.from_bytes(
                bytes.fromhex(msg.raw_payload)
            )
        except (TypeError, ValueError):
            return
        if (
            definition._raw_3b is not None
            or definition.min_value_scaled is None
            or definition.max_value_scaled is None
            or not definition.precision_scaled
            or f"{definition.data_type:02X}" not in _2411_ENCODABLE_DATA_TYPES
        ):
            return

        param_id = f"{definition.parameter_id:02X}"
        static = _2411_PARAMS_SCHEMA.get(param_id)
        self._params_2411_schema[param_id] = FanParamInfo(
            description=(
                static.description if static else f"Parameter {param_id}"
            ),
            min_value=float(definition.min_value_scaled),
            max_value=float(definition.max_value_scaled),
            precision=float(definition.precision_scaled),
            data_type=f"{definition.data_type:02X}",
            data_unit=static.data_unit if static else "",
        )

    def get_2411_param_schema(self, param_id: str) -> FanParamInfo | None:
        """Return the device-reported parameter definition, if observed.

        :param param_id: The parameter ID, with or without leading zeros
            ("7" and "07" both resolve to "07").
        :type param_id: str
        :returns: The cached device-reported schema, or None.
        :rtype: FanParamInfo | None
        """
        try:
            key = f"{int(str(param_id), 16):02X}"
        except ValueError:
            return None
        return self._params_2411_schema.get(key)

    def add_bound_device(self, device_id: str, device_type: str) -> None:
        """Add a bound device to this FAN.

        This method registers a REM or DIS device as bound to this FAN device.
        Bound devices are required for certain operations like setting
        parameters.

        A bound device is needed to be able to send 2411 parameter Set
        messages, or the device will not accept and respond to them.
        In HomeAssistant, ramses_cc, you can set a bound device in the device
        configuration.

        System schema and known devices example:

        .. code-block::

            "32:153289":
              bound: "37:168270"
              class: FAN
            "37:168270":
              class: REM
              faked: true

        :param device_id: The unique identifier of the device to bind
        :type device_id: str
        :param device_type: The type of device (must be 'REM' or 'DIS')
        :type device_type: str
        :raises ValueError: If the device type is not 'REM' or 'DIS'
        """
        if device_type not in (DevType.REM, DevType.DIS):
            _LOGGER.warning(
                "Cannot bind device %s of type %s to FAN %s: must be REM or DIS",
                device_id,
                device_type,
                self.id,
            )
            return

        self._bound_devices[device_id] = device_type
        _LOGGER.info(
            "Bound %s device %s to FAN %s", device_type, device_id, self.id
        )

    def remove_bound_device(self, device_id: str) -> None:
        """Remove a bound device from this FAN.

        This method unregisters a previously bound device from this FAN.

        :param device_id: The unique identifier of the device to unbind
        :type device_id: str
        """
        if device_id in self._bound_devices:
            device_type = self._bound_devices.pop(device_id)
            _LOGGER.info(
                "Removed bound %s device %s from FAN %s",
                device_type,
                device_id,
                self.id,
            )

    def get_bound_rem(self) -> str | None:
        """Get the first bound REM/DIS device ID for this FAN.

        This method retrieves the device ID of the first bound REM or DIS
        device. Bound devices are required for certain operations like setting
        parameters.

        :return: The device ID of the first bound REM or DIS device, or None
                 if none found
        :rtype: str | None
        """
        if not self._bound_devices:
            _LOGGER.debug("No bound devices found for FAN %s", self.id)
            return None

        # Find first REM or DIS device
        for device_id, device_type in self._bound_devices.items():
            if device_type in (DevType.REM, DevType.DIS):
                _LOGGER.debug(
                    "Found bound %s device %s for FAN %s",
                    device_type,
                    device_id,
                    self.id,
                )
                return device_id

        _LOGGER.debug("No bound REM or DIS devices found for FAN %s", self.id)
        return None

    async def set_fan_mode(self, fan_mode: str | int) -> Message | None:
        """Set the operating mode/speed of the ventilator.

        :param fan_mode: The desired fan mode (e.g., 'low', 'medium', 'high',
                         'boost').
        :return: The sent message, or None if not sent.
        :raises CommandInvalid: If unable to determine a valid source ID.
        """
        # 22F1 commands to a FAN typically must originate from a bound Remote
        # (REM). We attempt to impersonate the first bound REM. If none
        # exists, fallback to HGI — unless the strategy requires a bound
        # remote: such units silently ignore writes from the gateway's own
        # 18: address, so the HGI fallback would be a write to the void
        # (e.g. Meltem M-WRG, ramses-rf issue 1407).
        src_id = self.get_bound_rem()

        if not src_id:
            if (
                getattr(self.get_strategy(), "requires_bound_remote", False)
                is True
            ):
                raise exc.CommandInvalid(
                    f"{self}: Cannot set fan mode: this unit only accepts "
                    "writes from a bound remote (REM/DIS), but none is "
                    "bound — bind a remote first"
                )
            if self.hgi:
                src_id = self.hgi.id
            else:
                raise exc.CommandInvalid(
                    f"{self}: Cannot set fan mode without a bound REM or HGI"
                )

        _LOGGER.debug(
            "Sending set_fan_mode '%s' to %s via src %s",
            fan_mode,
            self.id,
            src_id,
        )

        intent = Intent(
            src=Address(cast(DeviceIdT, src_id)),
            dst=Address(self.id),
            action=Action.SET_FAN_MODE,
            data={"fan_mode": fan_mode, "strategy": self.get_strategy()},
        )
        # Ventilators do not ack 22F1 commands — the REM→FAN direction is
        # one-way.  wait_for_reply=True causes a timeout on every call
        # (issue 995).  Fire-and-forget instead.
        return await self._gateway.dispatcher.send(
            intent, priority=Priority.HIGH, wait_for_reply=False
        )

    async def air_quality(self) -> float | None:
        """Return the current air quality measurement.

        :return: The air quality measurement as a float, or None if not
                 available
        :rtype: float | None
        """
        return self.hvac_state.air_quality

    async def air_quality_base(self) -> float | None:
        """Return the base air quality measurement.

        This represents the baseline or raw air quality measurement before any
        processing or normalization.

        :return: The base air quality measurement, or None if not available
        :rtype: float | None
        """
        return self.hvac_state.air_quality_basis

    async def bypass_mode(self) -> str | None:
        """Return bypass mode as on|off|auto."""
        return self.hvac_state.bypass_mode

    async def bypass_position(self) -> float | str | None:
        """Return bypass position (0.0 to 1.0) or fault string.

        Position info is found in 22F7 and in 31DA. The most recent packet
        is returned.

        :return: bypass position as percentage: 0.0 (closed) or 1.0 (open),
                 on error: "x_faulted"
        """
        return self.hvac_state.bypass_position

    async def bypass_state(self) -> str | None:
        """Return bypass state as on/off."""
        return self.hvac_state.bypass_state

    async def co2_level(self) -> int | None:
        """Return the CO2 level in parts per million (ppm).

        :return: The CO2 level in ppm, or None if not available
        :rtype: int | None
        """
        return self.hvac_state.co2_level

    async def exhaust_fan_speed(self) -> float | None:
        """Return exhaust fan speed as percentage (0.0 to 1.0).

        Some fans (Vasco, Itho) use Code._31D9 for speed + mode,
        Orcon sends SZ_EXHAUST_FAN_SPEED in 31DA. See parser for details.
        """
        return self.hvac_state.exhaust_fan_speed

    async def exhaust_flow(self) -> float | None:
        """Return the current exhaust air flow rate.

        :return: The exhaust air flow rate in m³/h, or None if not available
        :rtype: float | None
        """
        return self.hvac_state.exhaust_flow

    async def exhaust_temp(self) -> float | None:
        """Return the current exhaust air temperature.

        :return: The exhaust air temperature in degrees Celsius, or None if not
                 available
        :rtype: float | None
        """
        return self.hvac_state.exhaust_temp

    async def fan_rate(self) -> str | None:
        """Lookup fan mode description from _22F4 message payload.

        Returns e.g. "low", "medium", "boost" for Orcon, Vasco,
        ClimaRad.
        """
        return self.hvac_state.fan_rate

    async def fan_mode(self) -> str | None:
        """Lookup fan mode description from _22F4 message payload.

        Returns e.g. "auto", "manual", "off" for Orcon, Vasco,
        ClimaRad.
        """
        return self.hvac_state.fan_mode

    async def fan_info(self) -> str | None:
        """Extract fan info description from _31D9 or _31DA payload.

        E.g. "speed 2, medium". Some manufacturers (Orcon, Vasco)
        include the fan mode (auto, manual), others don't (Itho).
        """
        return self.hvac_state.fan_info

    async def indoor_humidity(self) -> float | None:
        """Extract indoor humidity from _12A0 or _31DA payload.

        :return: Float RH value from 0.0 to 1.0 (100%).
        :rtype: float | None
        """
        return self.hvac_state.indoor_humidity

    async def indoor_temp(self) -> float | None:
        """Return the current indoor temperature.

        :return: The indoor temperature in degrees Celsius, or None if not
                 available
        :rtype: float | None
        """
        return self.hvac_state.indoor_temp

    async def outdoor_humidity(self) -> float | None:
        """Return the outdoor relative humidity.

        Handles special case for Ventura devices that send humidity data in
        12A0 messages.

        :return: The outdoor relative humidity as a percentage (0-100),
                 or None if not available
        :rtype: float | None
        """
        return self.hvac_state.outdoor_humidity

    async def outdoor_temp(self) -> float | None:
        """Return the outdoor temperature in Celsius.

        :return: The outdoor temperature in degrees Celsius, or None if not
                 available
        :rtype: float | None
        """
        return self.hvac_state.outdoor_temp

    async def post_heat(self) -> int | None:
        """Return the post-heat status.

        :return: The post-heat status as an integer, or None if not available
        :rtype: int | None
        """
        return self.hvac_state.post_heat

    async def pre_heat(self) -> int | None:
        """Return the pre-heat status.

        :return: The pre-heat status as an integer, or None if not available
        :rtype: int | None
        """
        return self.hvac_state.pre_heat

    async def remaining_mins(self) -> int | None:
        """Return the remaining minutes for the current operation.

        :return: The remaining minutes as an integer, or None if not available
        :rtype: int | None
        """
        return self.hvac_state.remaining_mins

    async def request_fan_speed(self) -> float | None:
        """Return the requested fan speed.

        :return: The requested fan speed as a percentage, or None if not
                 available
        :rtype: float | None
        """
        return self.hvac_state.request_fan_speed

    async def request_src(self) -> str | None:
        """Return source sensor of auto speed request.

        For example: IDL, CO2, or HUM.
        """
        return self.hvac_state.request_reason

    async def speed_cap(self) -> int | None:
        """Return the speed capabilities of the fan.

        :return: The speed capabilities as an integer, or None if not
                 available.
        :rtype: int | None
        """
        return self.hvac_state.speed_capabilities

    async def supply_fan_speed(self) -> float | None:
        """Return the supply fan speed.

        :return: The supply fan speed as a percentage, or None if not available
        :rtype: float | None
        """
        return self.hvac_state.supply_fan_speed

    async def supply_flow(self) -> float | None:
        """Return the supply air flow rate.

        :return: The supply air flow rate in m³/h, or None if not available
        :rtype: float | None
        """
        return self.hvac_state.supply_flow

    async def supply_temp(self) -> float | None:
        """Return the supply air temperature.

        Handles special case for Ventura devices that send temperature data
        in 12A0 messages.

        :return: The supply air temperature in Celsius, or None if not
                 available
        :rtype: float | None
        """
        return self.hvac_state.supply_temp

    async def status(self) -> SchemaT:
        """Return the status of the ventilation device."""
        base_status = await super().status()
        cqrs_status = {
            SZ_AIR_QUALITY: await self.air_quality(),
            SZ_AIR_QUALITY_BASIS: await self.air_quality_base(),
            SZ_BYPASS_MODE: await self.bypass_mode(),
            SZ_BYPASS_POSITION: await self.bypass_position(),
            SZ_BYPASS_STATE: await self.bypass_state(),
            SZ_CO2_LEVEL: await self.co2_level(),
            SZ_EXHAUST_FAN_SPEED: await self.exhaust_fan_speed(),
            SZ_EXHAUST_FLOW: await self.exhaust_flow(),
            SZ_EXHAUST_TEMP: await self.exhaust_temp(),
            SZ_FAN_INFO: await self.fan_info(),
            SZ_FAN_MODE: await self.fan_mode(),
            SZ_FAN_RATE: await self.fan_rate(),
            SZ_FILTER_DIRTY: await self.filter_dirty(),
            SZ_FILTER_REMAINING: await self.filter_remaining(),
            SZ_FILTER_REMAINING_PERCENT: await self.filter_remaining_percent(),
            SZ_FROST_CYCLE: await self.frost_cycle(),
            SZ_HAS_FAULT: await self.has_fault(),
            SZ_INDOOR_HUMIDITY: await self.indoor_humidity(),
            SZ_INDOOR_TEMP: await self.indoor_temp(),
            SZ_OUTDOOR_HUMIDITY: await self.outdoor_humidity(),
            SZ_OUTDOOR_TEMP: await self.outdoor_temp(),
            SZ_POST_HEAT: await self.post_heat(),
            SZ_PRE_HEAT: await self.pre_heat(),
            SZ_REMAINING_MINS: await self.remaining_mins(),
            SZ_REQUEST_REASON: await self.request_src(),
            SZ_REQUEST_SPEED: await self.request_fan_speed(),
            SZ_SPEED_CAPABILITIES: await self.speed_cap(),
            SZ_SUPPLY_FAN_SPEED: await self.supply_fan_speed(),
            SZ_SUPPLY_FLOW: await self.supply_flow(),
            SZ_SUPPLY_TEMP: await self.supply_temp(),
            SZ_TEMPERATURE: await self.temperature(),
        }

        # Emulate the pre-0.60 behaviour by only exposing populated payload keys
        merged_status = {
            **base_status,
            **{k: v for k, v in cqrs_status.items() if v is not None},
        }

        shim_status: SchemaT = {}
        for key, value in merged_status.items():
            # Ensure Enums are serialised to strings to prevent leakage
            k_str = str(getattr(key, "value", key))

            # Safely unbox lists containing Enums (e.g. speed_capabilities)
            if isinstance(value, list):
                v_clean = [getattr(item, "value", item) for item in value]
            else:
                v_clean = getattr(value, "value", value)

            shim_status[k_str] = v_clean

            # Pre-0.60 shim: map newer CQRS keys back to pre-0.60 downstream keys
            if k_str in ("indoor_temperature", "indoor_temp"):
                shim_status["temperature"] = v_clean

        return shim_status

    async def temperature(self) -> float | None:  # Celsius
        """Return the current temperature in Celsius.

        Handles special cases.

        :return: The temperature in degrees Celsius, or None if not available
        :rtype: float | None
        """
        return self.hvac_state.temperature

    async def filter_dirty(self) -> bool | None:
        """Return the dirty filter diagnostic flag.

        :return: True if the filter is dirty, False if clean, or None if
                 unavailable.
        :rtype: bool | None
        """
        return self.hvac_state.filter_dirty

    async def frost_cycle(self) -> bool | None:
        """Return the frost cycle diagnostic flag.

        :return: True if the frost cycle is active, False otherwise, or None
                 if unavailable.
        :rtype: bool | None
        """
        return self.hvac_state.frost_cycle

    async def has_fault(self) -> bool | None:
        """Return the hardware fault diagnostic flag.

        :return: True if a fault is active, False otherwise, or None if
                 unavailable.
        :rtype: bool | None
        """
        return self.hvac_state.has_fault


# class HvacFanHru(HvacVentilator):
#     """A Heat recovery unit (aka: HRU, WTW)."""
#     _SLUG: str = DEV_TYPE.HRU
# class HvacFanCve(HvacVentilator):
#     """An extraction unit (aka: CVE, CVD)."""
#     _SLUG: str = DEV_TYPE.CVE
# class HvacFanPiv(HvacVentilator):
#     """A positive input ventilation unit (aka: PIV)."""
#     _SLUG: str = DEV_TYPE.PIV
