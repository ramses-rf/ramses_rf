"""RAMSES RF - HVAC vendor strategies.

Vendor-specific behaviour for HVAC ventilation systems.  Each
strategy owns its vendor's fan mode maps, payload quirks, binding
codes, and classification heuristics.

See :doc:`roadmap item 5 <https://github.com/ramses-rf/ramses_rf/issues/1093>`.
"""

from __future__ import annotations

from ramses_rf.strategies.base import (
    AirflowControlStrategy,
    HvacStrategy,
    HvacStrategyBase,
    VentilationControlStrategy,
)
from ramses_rf.strategies.climarad import ClimaRadStrategy
from ramses_rf.strategies.itho import IthoStrategy
from ramses_rf.strategies.meltem import MeltemStrategy, is_meltem_model
from ramses_rf.strategies.nuaire import NuaireStrategy
from ramses_rf.strategies.orcon import OrconHrc350Strategy, OrconStrategy
from ramses_rf.strategies.vasco import VascoStrategy

__all__ = [
    "ClimaRadStrategy",
    "HvacStrategy",
    "HvacStrategyBase",
    "IthoStrategy",
    "MeltemStrategy",
    "NuaireStrategy",
    "OrconHrc350Strategy",
    "OrconStrategy",
    "VascoStrategy",
    "AirflowControlStrategy",
    "VentilationControlStrategy",
    "best_hvac_strategy",
    "model_hvac_strategy",
]

#: Strategy classes indexed by scheme name
_STRATEGY_BY_SCHEME: dict[str, type[HvacStrategyBase]] = {
    "climarad": ClimaRadStrategy,
    "itho": IthoStrategy,
    "meltem": MeltemStrategy,
    "nuaire": NuaireStrategy,
    "orcon": OrconStrategy,
    "vasco": VascoStrategy,
}

#: Orcon 10E0 models that take the HRC-350 (first-domain) 31E0 demand.
#: Matched exactly: a VMD-15RMS86-2 takes the second-domain layout
#: (ramses-rf/ramses_rf#1187), while a VMD-15RMS86 ignores it.
_ORCON_HRC350_EXACT_MODELS: frozenset[str] = frozenset({"VMD-15RMS86"})


def best_hvac_strategy(
    device_id: str,
    scheme: str | None = None,
    codes_seen: list[str] | None = None,
    model: str | None = None,
) -> HvacStrategy:
    """Select the best HVAC strategy for a device.

    Explicit schemes take precedence. Evidence-based selection using
    ``device_id`` and ``codes_seen`` will be added when validated traffic
    samples are available; the current fallback remains Orcon.

    :param device_id: The HVAC device ID.
    :type device_id: str
    :param scheme: Explicit vendor scheme from the device traits.
    :type scheme: str | None
    :param codes_seen: Protocol codes observed for the device.
    :type codes_seen: list[str] | None
    :param model: Device model reported by 10E0, if available.
    :type model: str | None
    :returns: The selected HVAC strategy.
    :rtype: HvacStrategy
    """
    # Model-decisive units first: some units report a vendor-neutral RF
    # module that would otherwise fall back to Orcon (e.g. Meltem M-WRG
    # units carry an Orcon module but behave differently), so the model
    # selects the strategy even when no scheme is configured (issue 1407).
    if model_strategy := model_hvac_strategy(model, scheme):
        return model_strategy

    if (
        scheme == "orcon"
        and model
        and (
            model.upper().startswith("VMD-15RMS64")
            or model.upper() in _ORCON_HRC350_EXACT_MODELS
        )
    ):
        return OrconHrc350Strategy()

    strategy_cls = _STRATEGY_BY_SCHEME.get(scheme or "", OrconStrategy)
    return strategy_cls()


def model_hvac_strategy(
    model: str | None, scheme: str | None = None
) -> HvacStrategy | None:
    """Select a strategy from the 10E0 model alone, if the model is decisive.

    An explicit scheme for another vendor still wins over the model.

    :param model: Device model reported by 10E0, if available.
    :type model: str | None
    :param scheme: Explicit vendor scheme from the device traits.
    :type scheme: str | None
    :returns: The model's strategy, or None if the model isn't decisive.
    :rtype: HvacStrategy | None
    """
    if is_meltem_model(model) and scheme in (None, "", "orcon", "meltem"):
        return MeltemStrategy()
    return None
