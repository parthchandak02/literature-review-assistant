"""Model tiers: name each kind of model once, point every agent at a tier.

config/settings.yaml lists the tiers under ``llm.model_tiers``:

    llm:
      model_tiers:
        fast: "<provider>:<model>"     # bulk screening, search, ranking
        smart: "<provider>:<model>"    # extraction, quality, writing
        vision: "<provider>:<model>"   # PDF tables and figures

and any model field anywhere in settings.yaml can say ``"tier:fast"`` instead of a model id. Changing one tier
line switches every agent on it. An environment variable ``LITREVIEW_MODEL_<TIER>`` (for example
``LITREVIEW_MODEL_SMART=<provider>:<model>``) overrides a tier without editing the file.
"""

from __future__ import annotations

import os
from typing import Any

TIER_PREFIX = "tier:"
ENV_PREFIX = "LITREVIEW_MODEL_"


def tier_table(raw_settings: dict[str, Any]) -> dict[str, str]:
    """Tiers from settings.yaml, with LITREVIEW_MODEL_<TIER> environment overrides applied."""
    llm = raw_settings.get("llm") if isinstance(raw_settings.get("llm"), dict) else {}
    tiers = {str(k): str(v) for k, v in (llm.get("model_tiers") or {}).items()}
    for key, value in os.environ.items():
        if key.startswith(ENV_PREFIX) and value.strip():
            tiers[key[len(ENV_PREFIX) :].lower()] = value.strip()
    return tiers


def resolve_model_tiers(raw_settings: dict[str, Any]) -> dict[str, Any]:
    """Replace every ``"tier:<name>"`` string in the settings with that tier's model id (returns a new dict)."""
    tiers = tier_table(raw_settings)

    def resolve(value: Any, path: str) -> Any:
        if isinstance(value, dict):
            return {k: resolve(v, f"{path}.{k}" if path else str(k)) for k, v in value.items()}
        if isinstance(value, list):
            return [resolve(v, f"{path}[{i}]") for i, v in enumerate(value)]
        if isinstance(value, str) and value.startswith(TIER_PREFIX):
            name = value[len(TIER_PREFIX) :].strip().lower()
            if name not in tiers:
                known = ", ".join(sorted(tiers)) or "none defined"
                raise ValueError(f"settings.yaml {path}: unknown model tier '{name}' (tiers: {known})")
            return tiers[name]
        return value

    return resolve(raw_settings, "")
