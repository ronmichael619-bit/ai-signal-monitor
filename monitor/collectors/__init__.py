"""Collector registry.

Import failures are contained here too: a collector whose dependency is missing
is logged and left out, rather than taking down the run that needs the others.
"""

from __future__ import annotations

import importlib
import logging
from typing import Any

log = logging.getLogger(__name__)

REGISTRY: list[tuple[str, str]] = [
    ("monitor.collectors.gpu_prices", "GpuPriceCollector"),
    ("monitor.collectors.openrouter", "OpenRouterCollector"),
    ("monitor.collectors.market", "MarketCollector"),
    ("monitor.collectors.silicondata", "SiliconDataCollector"),
    ("monitor.collectors.nebius_spot", "NebiusSpotCollector"),
]


def build_all(config: dict[str, Any], env: dict[str, str]) -> list:
    collectors = []
    for module_path, class_name in REGISTRY:
        try:
            module = importlib.import_module(module_path)
            collectors.append(getattr(module, class_name)(config, env))
        except Exception as exc:  # noqa: BLE001
            log.warning("could not load %s.%s: %s", module_path, class_name, exc)
    return collectors
