"""What LinkedIn answered with, kept for the length of one tool call.

A call that fails on something `raise_tool_error` does not classify reaches the
client as "Error calling tool", because the server masks unclassified errors.
When LinkedIn refused some of the requests the page made during that call, the
failure is most likely throttling, but nothing read a response status, so the
client was told nothing and the failure read as a parser bug.

So every response's status is recorded by a listener installed on the page at
browser start, and cleared as each tool call starts. The record is evidence
only: it raises nothing and retries nothing, and a call that succeeds is
untouched by it. `raise_tool_error` appends it to a failure that happened
anyway. Classifying a refused navigation as a rate limit is a separate
question, and is left to the navigation code.

Only the status, the URL and a numeric ``Retry-After`` are read. No body is
read and nothing is sent.

Global rather than per-page, like the browser it observes: one process drives
one shared page, and `raise_tool_error` is reached through call paths that
carry no record of their own.

Status 999 sits beside 429 because LinkedIn answers with it for the same
reason under a different name -- its "Request denied" for traffic it decides is
not a person.
"""

from __future__ import annotations

import logging
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit
from weakref import WeakKeyDictionary, WeakSet

from .destination import is_linkedin_landing

logger = logging.getLogger(__name__)

THROTTLED_STATUSES = frozenset({429, 999})


@dataclass(frozen=True, slots=True)
class ThrottleHit:
    """One response LinkedIn refused to serve."""

    status: int
    url: str
    retry_after: int | None = None


_latest: ThrottleHit | None = None
_statuses: set[int] = set()
_count: int = 0
_watched: WeakSet[Any] = WeakSet()

# Which call each request was sent during. The record is cleared as a call
# starts, but a request the previous call sent can still be answered after
# that, and its refusal is no evidence about the call that is running now.
_call: int = 0
_sent_during: WeakKeyDictionary[Any, int] = WeakKeyDictionary()


def watch_responses(page: Any) -> None:
    """Record the status of every response this page receives."""
    try:
        if page in _watched:
            return
        _watched.add(page)
    except TypeError:
        # A page that cannot be weak-referenced is still worth watching; the
        # only cost of registering twice is a doubled count.
        logger.debug("Page is not weak-referenceable; watching it anyway")
    page.on("request", _note_request)
    page.on("response", _record)


def unwatch_responses(page: Any) -> None:
    """Stop recording a page that no call works on any more.

    A retired tab that failed to close can still send requests, and they
    would be tagged with the running call and count as its refusals.
    """
    page.remove_listener("request", _note_request)
    page.remove_listener("response", _record)
    _watched.discard(page)


# Whether the running task is a call that owns the browser. The record
# describes that call only: a browserless call such as get_session_status runs
# beside it, never clears the record, and must not report the refusals of the
# browser call it overlaps or follows.
_owns_the_browser: ContextVar[bool] = ContextVar("owns_the_browser", default=False)


@contextmanager
def browser_call_record() -> Generator[None]:
    """Start a fresh record for the browser call this block runs.

    Entered by the serializing middleware around the tool body, once it holds
    the browser, so only that call and what it awaits can read the record.
    """
    reset_throttle_record()
    token = _owns_the_browser.set(True)
    try:
        yield
    finally:
        _owns_the_browser.reset(token)


def reset_throttle_record() -> None:
    """Forget the previous call's evidence."""
    global _call, _count, _latest
    _call += 1
    _count = 0
    _latest = None
    _statuses.clear()


def throttled_count() -> int:
    """How many responses were throttled during this call."""
    return _count


def response_retry_after(response: Any) -> int | None:
    """Return numeric ``Retry-After`` seconds from one throttled LinkedIn response.

    Inspects only the given response (for example, a navigation's own document
    response) without reading or mutating the call-wide throttle record.
    """
    if response is None:
        return None
    try:
        status = response.status
        if isinstance(status, bool) or not isinstance(status, int):
            return None
        if status not in THROTTLED_STATUSES:
            return None
        url = response.url
        if not isinstance(url, str) or not is_linkedin_landing(url):
            return None
    except Exception:
        return None
    return _retry_after(response)


def throttle_evidence() -> str | None:
    """One sentence naming this call's throttling, or None when there was none.

    None outside a browser call, whose record belongs to another call.
    """
    last = _latest
    if last is None or not _owns_the_browser.get():
        return None

    statuses = " and ".join(f"HTTP {status}" for status in sorted(_statuses))
    asked = (
        f" LinkedIn asked for {last.retry_after} seconds."
        if last.retry_after is not None
        else ""
    )
    return (
        f"LinkedIn answered {statuses} to {_count} "
        f"{'request' if _count == 1 else 'requests'} during this call, most "
        f"recently {_path(last.url)}. LinkedIn was throttling this session, "
        f"so wait before retrying.{asked}"
    )


def _path(url: str) -> str:
    """The path alone: a throttled URL's query carries ids and no diagnosis.

    Never the URL itself, which would bring the query along: a URL with no
    path is the root, and one that does not parse names nothing useful.
    """
    try:
        return urlsplit(url).path or "/"
    except ValueError:
        return "/"


def _retry_after(response: Any) -> int | None:
    """``Retry-After`` in seconds, when the header carries a plain number.

    The HTTP-date form is left unread: it is rare from LinkedIn, and a date
    parsed against a clock that may be wrong is worse than no answer.
    """
    try:
        raw = response.headers.get("retry-after")
    except Exception:  # noqa: BLE001
        return None
    if not raw:
        return None
    try:
        seconds = int(str(raw).strip())
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def _note_request(request: Any) -> None:
    """Tag a request with the call it was sent during. Never raises."""
    try:
        _sent_during[request] = _call
    except TypeError:
        # Not weak-referenceable: its response is then taken as this call's,
        # which is what every response was before requests were tagged.
        pass


def _sent_before_this_call(response: Any) -> bool:
    """Whether the response answers a request an earlier call sent."""
    try:
        sent = _sent_during.get(response.request)
    except TypeError:
        return False
    return sent is not None and sent != _call


def _record(response: Any) -> None:
    """Note one response. Registered on the page; never raises into Playwright."""
    global _count, _latest

    try:
        status = int(response.status)
        if status not in THROTTLED_STATUSES:
            return
        url = str(response.url)
        # Another host's 429 is no word from LinkedIn: a proxy or captive
        # portal answering for it would be misreported as LinkedIn's wait.
        if not is_linkedin_landing(url) or _sent_before_this_call(response):
            return
        hit = ThrottleHit(status=status, url=url, retry_after=_retry_after(response))
    except Exception:
        logger.debug("Could not read a response status", exc_info=True)
        return

    _count += 1
    _latest = hit
    _statuses.add(status)
