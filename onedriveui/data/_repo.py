"""Plumbing shared by the two repositories, ``repo_files`` and ``repo_sync``.

Like them, this module deliberately does not import ``bus``.
"""

from __future__ import annotations

import sqlite3
from typing import Any

from onedriveui.data import db
from onedriveui.data.writer import WRITER, DbWriter

__all__ = ["enum_or", "ro_or_default", "writer_or_default"]


def writer_or_default(writer: DbWriter | None) -> DbWriter:
    """The writer to submit to. Explicit beats the singleton, for tests."""
    return writer if writer is not None else WRITER


def ro_or_default(conn: sqlite3.Connection | None) -> sqlite3.Connection:
    """This thread's read-only connection, unless one was supplied."""
    return conn if conn is not None else db.open_ro()


def enum_or(cls: type, value: Any, fallback: Any) -> Any:
    """Coerce a stored string back to its enum, defaulting on an unknown one.

    A row written by a newer version must not crash an older one; an unknown
    verb rendering as ``MODIFIED`` is a cosmetic loss, a traceback is not.
    """
    if value is None:
        return fallback
    try:
        return cls(value)
    except ValueError:
        return fallback
