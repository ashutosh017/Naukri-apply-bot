"""Platform registry.

Every module in this package that does not start with `_` (except `spec`) is a platform and
must expose `SPEC` (a PlatformSpec) and `Bot` (its apply bot class). Discovery is lazy so that
`src.store` can use the registry without importing the bots, which import `src.store`.
"""

from __future__ import annotations

import importlib
import pkgutil
from functools import lru_cache
from types import ModuleType
from typing import Any

from src.platforms.spec import PlatformSpec

__all__ = ["PlatformSpec", "all_platforms", "get_bot_class", "get_platform", "platform_ids"]

_NON_PLATFORM_MODULES = frozenset({"spec"})


@lru_cache(maxsize=1)
def _modules() -> dict[str, ModuleType]:
    found: list[ModuleType] = []
    for info in pkgutil.iter_modules(__path__):
        if info.name.startswith("_") or info.name in _NON_PLATFORM_MODULES:
            continue
        module = importlib.import_module(f"{__name__}.{info.name}")
        for attr in ("SPEC", "Bot"):
            if not hasattr(module, attr):
                raise RuntimeError(f"Platform module {module.__name__} must define {attr}")
        found.append(module)

    found.sort(key=lambda m: (m.SPEC.order, m.SPEC.id))
    by_id: dict[str, ModuleType] = {}
    for module in found:
        if module.SPEC.id in by_id:
            raise RuntimeError(f"Duplicate platform id {module.SPEC.id!r}")
        by_id[module.SPEC.id] = module
    return by_id


def all_platforms() -> list[PlatformSpec]:
    return [module.SPEC for module in _modules().values()]


def platform_ids() -> list[str]:
    return list(_modules())


def get_platform(platform_id: str) -> PlatformSpec:
    module = _modules().get((platform_id or "").strip().lower())
    if module is None:
        raise ValueError(f"Invalid platform {platform_id!r}")
    return module.SPEC


def get_bot_class(platform_id: str) -> Any:
    # Looked up on each call so tests can patch `src.platforms.<id>.Bot`.
    return _modules()[get_platform(platform_id).id].Bot
