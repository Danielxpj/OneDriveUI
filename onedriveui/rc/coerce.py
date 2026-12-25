"""Coercing the fields of an rc reply, shared by ``rc.ops`` and ``rc.stats``.

Every rc field is optional and read with ``.get()``, so these two take whatever
came back and answer a usable value: absent or junk becomes the default, never
an exception. Code that must *raise* on junk calls ``int()`` itself.
"""

from __future__ import annotations

from typing import Any

__all__ = ["as_int", "as_str"]


def as_int(value: Any, default: int = 0) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def as_str(value: Any, default: str = "") -> str:
    return default if value is None else str(value)
