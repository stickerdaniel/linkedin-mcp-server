"""Keep a browser tab when a tool encounters operator work."""

from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass


@dataclass
class _TabRetention:
    retain: bool = False


# The tool may run in a child task. Both tasks see the same per-call record,
# and only the serializing middleware uses it to decide tab renewal.
_current: ContextVar[_TabRetention | None] = ContextVar("tab_retention", default=None)


@contextmanager
def track_tab_retention() -> Generator[None]:
    token = _current.set(_TabRetention())
    try:
        yield
    finally:
        _current.reset(token)


def retain_tool_tab() -> None:
    record = _current.get()
    if record is not None:
        record.retain = True


def allow_tool_tab_renewal() -> None:
    record = _current.get()
    if record is not None:
        record.retain = False


def tool_tab_is_retained() -> bool:
    record = _current.get()
    return record is not None and record.retain
