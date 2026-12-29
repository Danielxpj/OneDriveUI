"""Ask a question that may never be answered, and give up on time.

A system call on a FUSE mount has no timeout: while rclone does not answer, the
calling thread stays in the kernel, and nothing in the process can call it back.
So such a call is made on a thread of its own and only waited for so long.

The thread is a daemon and there is at most one per question. While one is still
in the kernel, asking the same question again returns the default at once: a
mount that hangs costs one thread and one wait, not one of each per tick.
"""

from __future__ import annotations

import logging
import threading
import time
from collections.abc import Callable, Hashable
from typing import Any

log = logging.getLogger(__name__)

__all__ = ["ask", "unanswered"]


class _Question:
    __slots__ = ("answered", "asked_at", "error", "late", "value")

    def __init__(self) -> None:
        self.answered = threading.Event()
        self.asked_at = time.monotonic()
        self.value: Any = None
        self.error: BaseException | None = None
        self.late = False


_open: dict[Hashable, _Question] = {}
_lock = threading.Lock()


def ask(key: Hashable, call: Callable[[], Any], *, timeout_s: float,
        default: Any) -> Any:
    """``call()``, or ``default`` when it has not returned in ``timeout_s``.

    Args:
        key: What makes two questions the same one.
        call: The blocking call. It runs on another thread.
        timeout_s: The longest this waits, counted from when it was first asked.
        default: The answer while there is none.

    Raises:
        BaseException: Whatever ``call`` raised, if it did so in time.
    """
    with _lock:
        question = _open.get(key)
        fresh = question is None
        if question is None:
            question = _open[key] = _Question()
    if fresh:
        try:
            threading.Thread(target=_answer, args=(key, question, call),
                             name=f"ask-{key}", daemon=True).start()
        except RuntimeError:            # no more threads, or shutting down
            with _lock:
                _open.pop(key, None)
            question.answered.set()
            return default

    left = question.asked_at + timeout_s - time.monotonic()
    if not question.answered.wait(max(0.0, left)):
        if not question.late:
            question.late = True
            log.warning("%s: no answer in %.1f s; going on without it", key,
                        timeout_s)
        return default
    if question.error is not None:
        raise question.error
    return question.value


def unanswered(key: Hashable) -> float:
    """For how many seconds this question has been waiting; 0 when it is not."""
    with _lock:
        question = _open.get(key)
    return 0.0 if question is None else time.monotonic() - question.asked_at


def _answer(key: Hashable, question: _Question, call: Callable[[], Any]) -> None:
    try:
        question.value = call()
    except BaseException as exc:  # noqa: BLE001 - raised where it was asked
        question.error = exc
    finally:
        with _lock:
            _open.pop(key, None)
        question.answered.set()
    if question.late:
        log.warning("%s: answered after %.1f s", key,
                    time.monotonic() - question.asked_at)
