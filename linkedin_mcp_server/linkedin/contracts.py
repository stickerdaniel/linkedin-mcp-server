"""Section contracts shared by every page workflow."""

from __future__ import annotations

from dataclasses import dataclass
import math
from pathlib import Path
from typing import Any
from urllib.parse import unquote

import anyio

from linkedin_mcp_server.linkedin.identifiers import (
    messaging_thread_url,
    normalize_person_identifier,
    normalize_thread_id,
    person_profile_url,
)
from linkedin_mcp_server.linkedin.link_metadata import Reference

# Returned as section text when a page comes back with its content gone and
# only LinkedIn's own navigation and footer left.
#
# Read carefully: that condition is a *guess* that the page was throttled, not
# an observation of one. It arrived in d8b4c62 with no cited evidence, LinkedIn
# documents no such behaviour, and nobody here has reproduced it deliberately —
# doing so would mean provoking a real throttle on a real account. The log line
# hedges with "likely" for the same reason.
#
# The same empty shell could also be a layout change, a resource this account
# cannot see, or a load that gave up. A session LinkedIn ended is the one
# alternative already ruled out elsewhere: every navigation checks the URL
# against the auth-blocker patterns first, and a redirect to /login, /authwall
# or /checkpoint raises before extraction is reached. That check stays on URLs
# deliberately — body text would be a per-locale guess, and this project's
# rule is that classification never depends on text values.
RATE_LIMITED_SECTION_TEXT = "[Rate limited] LinkedIn blocked this section. Try again later or request fewer sections."

# A submission is in flight from the moment the send is dispatched until the
# whole path has produced a result, cleanup included, and a cancellation in
# that window cannot be reported: it raises `CancelledError` past
# `except Exception`, and a cancelled scope discards whatever is returned from
# inside it. The tool's own deadline no longer lands there, because the send
# stops ahead of it and answers `send_unconfirmed` (#889). What is left is
# cancellation the server does not own, a client that cancels or goes away,
# and for that this line is the only record that a message may already have
# left.
SEND_INTERRUPTED_WARNING = (
    "Message submission was interrupted while in flight. The send outcome is "
    "unknown; check the conversation before retrying, as a retry may deliver "
    "the message twice."
)

POST_INTERRUPTED_WARNING = (
    "Post submission was interrupted while in flight. The publish outcome is "
    "unknown; check LinkedIn before retrying, as a retry may publish the post "
    "twice."
)


def before_the_reply_deadline(
    limit: float = math.inf, *, shield: bool = False
) -> anyio.CancelScope:
    """Bound work that runs while a send's answer waits to leave.

    The scope ends after ``limit`` seconds and never later than halfway to the
    deadline the call runs under, so what follows keeps the other half to hand
    the answer back before that deadline discards it (#889). A shielded scope
    ignores that deadline, so without this bound a slow cleanup outlasts it.
    Without a deadline, or once the call is already cancelled and its answer
    gone, only ``limit`` applies.
    """
    now = anyio.current_time()
    end = now + limit
    deadline = anyio.current_effective_deadline()
    if now < deadline < math.inf:
        end = min(end, now + (deadline - now) / 2)
    return anyio.CancelScope(deadline=end, shield=shield)


def rate_limited_section_error() -> dict[str, str]:
    """The ``section_errors`` entry for a section that came back empty.

    One shape for every caller, because the alternative is what this codebase
    did until now: most call sites dropped the sentinel and returned the
    section as simply absent. An agent reading an empty section with no error
    concludes there was nothing to find and calls again, which is the opposite
    of what a rate limit asks for. Being told is what lets a client back off.

    Note this reports the *heuristic's* verdict, with the caveats on
    ``RATE_LIMITED_SECTION_TEXT`` above, and does not make it more accurate.
    What it changes is that a wrong verdict is now visible and can be argued
    with, where a silently missing section could not be.
    """
    return {
        "error_type": "rate_limit",
        "error_message": RATE_LIMITED_SECTION_TEXT,
    }


def list_incomplete_section_error(reason: str) -> dict[str, str]:
    """The ``section_errors`` entry for a list read before it showed its end.

    The text that loaded is kept beside it, as for a job posting without its
    description: a caller that sees a full-looking list with no error would
    take it as the whole list.
    """
    return {
        "error_type": "list_incomplete",
        "error_message": f"{reason.strip()} The text was kept but may be incomplete.",
    }


def unsettled_page_section_error(seconds: float) -> dict[str, str]:
    """The ``section_errors`` entry for a page still loading when the read stopped.

    The text that loaded is kept beside it, as for a job posting without its
    description: a caller that sees a full-looking page with no error would
    take it as the whole page.
    """
    return {
        "error_type": "page_incomplete",
        "error_message": (
            f"The page was still loading after {seconds:.0f} s. The text was "
            "kept but may be incomplete; calling again may return more."
        ),
    }


class _Omitted:
    """A result field the caller did not pass."""


_OMITTED = _Omitted()


def message_action_result(
    url: str,
    status: str,
    message: str,
    *,
    recipient_selected: bool = False,
    sent: bool = False,
    retry_safe: bool = True,
    thread_id: str | None | _Omitted = _OMITTED,
) -> dict[str, Any]:
    """Build a structured response for the send_message tool.

    ``sent`` is true only when the narrowly defined message-list UI transition
    was observed after submission. It does not prove delivery or that the
    recipient read the message. A caller keying a retry on it alone can re-send
    a message that may already have arrived, which is what ``retry_safe`` exists
    to say: it is false from the moment a submission is attempted, and true only
    while nothing can have left the composer.

    ``thread_id`` is present only when the caller passes it, including when
    the value is null. A confirmed send passes the conversation the message
    was observed in, or null when that page stayed on the compose route.
    """
    result = {
        "url": url,
        "status": status,
        "message": message,
        "recipient_selected": recipient_selected,
        "sent": sent,
        "retry_safe": retry_safe,
    }
    if not isinstance(thread_id, _Omitted):
        result["thread_id"] = thread_id
    return result


# ECMAScript WhiteSpace without the characters a message may not contain (tab,
# VT and FF are C0 controls). LinkedIn trims the composed text with JavaScript's
# `trim()` before sending, so a blank line and the ends of a message are judged
# by this set, never by Python's `str.isspace()`, which disagrees both ways:
# it counts U+001C-U+001F and U+0085 and misses U+FEFF.
_JS_WHITESPACE = frozenset(
    "\u0020\u00a0\ufeff\u1680"
    "\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007\u2008\u2009\u200a"
    "\u202f\u205f\u3000"
)
# Line structure is LF alone. These three are line or paragraph separators of
# their own (and U+0085 is one that JavaScript's `trim()` keeps while Python's
# `strip()` removes it), so they are refused rather than guessed at.
_REFUSED_SEPARATORS = frozenset("\u0085\u2028\u2029")


def _refused_character(character: str) -> bool:
    code = ord(character)
    return (
        (code < 32 and character not in "\r\n")
        or code == 127
        or character in _REFUSED_SEPARATORS
    )


def normalize_message_text(message: str) -> str:
    """Return the text LinkedIn would send for an accepted *message*.

    Callers refuse the message with ``refuse_an_invalid_message`` first, so no
    refused character reaches this. CRLF and a lone CR end a line like LF. A
    line made only of whitespace becomes empty, and the whole message is
    trimmed at both ends, as LinkedIn's own send does. Interior empty lines and
    spaces inside or at the edges of interior lines are kept.
    """
    text = message.replace("\r\n", "\n").replace("\r", "\n")
    lines = [
        "" if all(character in _JS_WHITESPACE for character in line) else line
        for line in text.split("\n")
    ]
    edges = "".join(_JS_WHITESPACE) + "\n"
    return "\n".join(lines).strip(edges)


def reply_action_result(
    url: str,
    status: str,
    message: str,
    *,
    thread_id: str,
    participant: str | None,
    recipient_selected: bool = False,
    sent: bool = False,
    retry_safe: bool = True,
) -> dict[str, Any]:
    """``message_action_result`` for reply_to_conversation, plus its thread.

    ``participant`` is the name the thread's title showed, or None where it
    could not be read; it is reported, never used to decide anything.
    """
    return {
        **message_action_result(
            url,
            status,
            message,
            recipient_selected=recipient_selected,
            sent=sent,
            retry_safe=retry_safe,
        ),
        "thread_id": thread_id,
        "participant": participant,
    }


def _invalid_message_reason(message: str, subject: str = "Message") -> str | None:
    if not message.strip():
        return f"{subject} must contain non-whitespace characters."
    if any(_refused_character(character) for character in message):
        # Keep the browser-side insertion contract to plain message text and
        # line breaks. Reject every other C0 control, DEL and the Unicode
        # separators before a session is acquired, so no control input can
        # reach the contenteditable surface.
        return f"{subject} must not contain control characters other than line breaks."
    if not normalize_message_text(message):
        return f"{subject} must contain non-whitespace characters."
    return None


def invalid_note_reason(note: str) -> str | None:
    """Why an invitation note would be refused, by the rules for a message."""
    return _invalid_message_reason(note, "Note")


MAX_POST_LENGTH = 3000
ALLOWED_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png", ".gif", ".webp"}


def invalid_image_path_reason(image_path: str) -> str | None:
    """Why an image_path would be refused before opening the browser."""
    raw = image_path.strip()
    if not raw:
        return "image_path must not be empty."
    path = Path(raw).expanduser()
    if not path.exists() or not path.is_file():
        return f"Image file does not exist: {image_path}"
    if path.suffix.lower() not in ALLOWED_IMAGE_EXTENSIONS:
        allowed = ", ".join(sorted(ALLOWED_IMAGE_EXTENSIONS))
        return f"Unsupported image format '{path.suffix}'. Allowed: {allowed}."
    if path.stat().st_size == 0:
        return f"Image file is empty: {image_path}"
    return None


def invalid_post_reason(text: str) -> str | None:
    """Why a post body would be refused before opening the browser."""
    reason = _invalid_message_reason(text, "Post text")
    if reason is not None:
        return reason
    normalized = normalize_message_text(text)
    if len(normalized) > MAX_POST_LENGTH:
        return f"Post text exceeds LinkedIn's {MAX_POST_LENGTH}-character limit."
    return None


def post_action_result(
    url: str,
    status: str,
    message: str,
    *,
    posted: bool = False,
    retry_safe: bool = True,
    character_count: int = 0,
    has_image: bool = False,
) -> dict[str, Any]:
    """Return the normalized response dict for create_post."""
    return {
        "url": url,
        "status": status,
        "message": message,
        "posted": posted,
        "retry_safe": retry_safe,
        "character_count": character_count,
        "has_image": has_image,
    }


def refuse_an_invalid_message(
    linkedin_username: str, message: str
) -> dict[str, Any] | None:
    """Return the shared browser-free refusal for an unsafe message."""
    reason = _invalid_message_reason(message)
    if reason is None:
        return None
    return message_action_result(
        person_profile_url(normalize_person_identifier(linkedin_username), "/"),
        "invalid_message",
        reason,
    )


def refuse_an_invalid_reply(thread_id: str, message: str) -> dict[str, Any] | None:
    """The same refusal for a reply, addressed to the thread."""
    reason = _invalid_message_reason(message)
    if reason is None:
        return None
    thread_id = unquote(normalize_thread_id(thread_id))
    return reply_action_result(
        messaging_thread_url(thread_id, "/"),
        "invalid_message",
        reason,
        thread_id=thread_id,
        participant=None,
    )


@dataclass
class ExtractedSection:
    """Text and compact references extracted from a loaded LinkedIn section."""

    text: str
    references: list[Reference]
    error: dict[str, Any] | None = None


class FilterValidationError(ValueError):
    """Invalid ``search_people`` filter input (network token / URN shape).

    Subclassing ``ValueError`` keeps backward-compatible behaviour for
    direct extractor callers (``pytest.raises(ValueError)`` matches), while
    letting the MCP tool wrapper catch this case precisely and surface the
    actionable message past ``mask_error_details``.
    """
