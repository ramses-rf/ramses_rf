"""RAMSES RF - Cross-domain shared opcode payload dispatchers.

This module holds domain-neutral master payload dispatchers for
RAMSES-II opcodes shared across multiple unrelated domains (for example
Opcode 2401, used by both OpenTherm bridges and Itho/Klimaatgarant RF
kWh energy meters).  Concrete variant dataclasses live in their
respective domain modules.
"""

from __future__ import annotations

from typing import ClassVar

from ramses_tx.const import Code

from .base import PayloadBase
from .registry import register_payload


@register_payload(Code._2401)
class Opcode2401Payload(PayloadBase):
    """Domain-neutral master payload dispatcher for Opcode 2401.

    Dispatches 13-byte and 14-byte ``0x00``-prefixed frames to the HVAC
    RF energy meter variant (``HvacEnergyMeterPayload``) and all other
    frames (2/4-byte OpenTherm operational parameters) to the OpenTherm
    variant (``OpenThermParamsPayload``).
    """

    VARIANTS: ClassVar[tuple[type[PayloadBase], ...]] = ()
    _HVAC_VARIANT: ClassVar[type[PayloadBase] | None] = None
    _OPENTHERM_VARIANT: ClassVar[type[PayloadBase] | None] = None

    @classmethod
    def from_bytes(cls, raw_data: bytes) -> PayloadBase | list[PayloadBase]:
        """Unpack Opcode 2401 payload, by its length and prefix.

        :param raw_data: Raw binary byte string.
        :type raw_data: bytes
        :returns: Unpacked concrete variant dataclass instance.
        :rtype: PayloadBase | list[PayloadBase]
        :raises NotImplementedError: If variants have not been
            registered yet.
        """
        if (
            len(raw_data) in (13, 14)
            and raw_data[0] == 0x00
            and cls._HVAC_VARIANT is not None
        ):
            return cls._HVAC_VARIANT.from_bytes(raw_data)
        if cls._OPENTHERM_VARIANT is not None:
            return cls._OPENTHERM_VARIANT.from_bytes(raw_data)
        raise NotImplementedError("No variants registered for Opcode 2401")

    def to_bytes(self) -> bytes:
        """Pack payload base default method.

        :raises NotImplementedError: Master dispatcher must dispatch to
            variant.
        """
        raise NotImplementedError("Use concrete variant sub-dataclass")
