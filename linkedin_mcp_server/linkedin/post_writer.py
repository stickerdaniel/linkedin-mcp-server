"""Preview and publish plain-text personal posts through the rendered composer.

Adapted from Said Hammane's implementation in upstream PR #1334,
commit 86afc38ce7ba6cf636c1ae78d02d9bcb48dcb514.
"""

from __future__ import annotations

import asyncio
import re
import secrets
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urljoin, urlsplit
from weakref import WeakKeyDictionary

from patchright.async_api import BrowserContext

from linkedin_mcp_server.core.destination import linkedin_element
from linkedin_mcp_server.core.tab_retention import (
    allow_tool_tab_renewal,
    retain_tool_tab,
)
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession

# Composer action text is the only available signal on some LinkedIn variants.
# Unsupported locales/variants fail closed; these tables do not imply live coverage.
LABELS = {
    "en": {"publish": "Post", "audience": "Anyone"},
    "fr": {"publish": "Publier", "audience": "Tout le monde"},
}


# Navigation can discard an operator's editor or upload before the destination
# composer checks ever see it. Read only these state signals, never its content;
# ordinary post images/video outside an editor are not unsaved attachments.
EXISTING_POST_WORK_JS = r"""() => {
    const visible = el => el.isConnected && el.getClientRects().length > 0
        && getComputedStyle(el).visibility !== 'hidden';
    if ([...document.querySelectorAll('dialog[open],[role="dialog"]')].some(visible))
        return {blocked: true, reason: 'visible_dialog'};
    const files = [...document.querySelectorAll('input[type="file"]')]
        .some(el => el.files && el.files.length);
    if (files) return {blocked: true, reason: 'selected_files'};
    const editors = [...document.querySelectorAll('[contenteditable="true"],textarea,[role="textbox"]')]
        .filter(visible);
    if (editors.some(el => String(el.value ?? el.innerText ?? '').trim()))
        return {blocked: true, reason: 'unsaved_text'};
    // Media-only inline drafts have no innerText. Limit this check to editors:
    // ordinary feed media and empty BR placeholders are not unsaved work.
    if (editors.some(el => el.querySelector('img,video,audio,iframe,object,embed,canvas,'
        + 'fieldset,table,[role="radiogroup"],[role="radio"],a[download]')))
        return {blocked: true, reason: 'unsaved_media'};
    return {blocked: false};
}"""


# Run the final checks and click in ONE document evaluation: an awaited locator
# check followed by click permits a different composer/audience to slip between.
# Semantic media controls and selected files must be inspected because an empty
# rich-text box does not prove that the post is plain text. Unsupported markup
# fails closed; only author links before and outside the editor can hold avatars.
COMPOSER_GUARD_JS = r"""(button, args) => {
    const {dialog, editor, author, audience, action, text, deadline, activationDeadline, click, write = false} = args;
    const visible = el => !!el && el.isConnected && el.getClientRects().length > 0;
    const all = selector => [...dialog.querySelectorAll(selector)].filter(visible);
    const inspect = filled => {
        if (!visible(dialog) || !visible(editor) || !visible(button)
            || button.closest('dialog,[role="dialog"]') !== dialog
            || editor.closest('dialog,[role="dialog"]') !== dialog)
            return {ok: false, reason: 'composer_replaced'};
        const dialogs = [...document.querySelectorAll('dialog[open],[role="dialog"]')].filter(visible);
        if (dialogs.length !== 1 || dialogs[0] !== dialog
            || (button.getAttribute('aria-label') || button.innerText).trim() !== action)
            return {ok: false, reason: 'composer_changed'};
        const buttons = all('button,[role="button"]');
        const actions = buttons.filter(el =>
            (el.getAttribute('aria-label') || el.innerText).trim() === action);
        if (actions.length !== 1 || actions[0] !== button)
            return {ok: false, reason: 'composer_changed'};
        const authors = all('a[href*="/in/"]');
        if (all('a[href*="/company/"],a[href*="/school/"],a[href*="/showcase/"]').length)
            return {ok: false, reason: 'organization_actor'};
        if (!authors.length || authors.some(el => {
            const url = new URL(el.href);
            return url.origin !== 'https://www.linkedin.com' || url.search || url.hash
                || url.origin + url.pathname.replace(/\/$/, '') + '/' !== author;
        })) return {ok: false, reason: 'author_changed'};
        const audiences = buttons.filter(el =>
            (el.getAttribute('aria-label') || el.innerText).trim() === audience);
        if (audiences.length !== 1) return {ok: false, reason: 'audience_changed'};
        const body = editor.innerText;
        if (all('[contenteditable="true"][role="textbox"]').length !== 1
            || (filled ? body !== text : body.trim() !== ''))
            return {ok: false, reason: 'text_changed'};
        const media = [...dialog.querySelectorAll('video,audio,iframe,object,embed,canvas,fieldset,table,'
            + '[role="radiogroup"],[role="radio"],a[download]')];
        // A restored draft can link an image to the approved author too. Only
        // links before and outside the editor belong to its author header.
        const authorHeaderLinks = authors.filter(a => !editor.contains(a)
            && !a.contains(editor)
            && (a.compareDocumentPosition(editor) & Node.DOCUMENT_POSITION_FOLLOWING));
        const images = [...dialog.querySelectorAll('img')]
            .filter(el => !authorHeaderLinks.some(a => a.contains(el)));
        const files = [...dialog.querySelectorAll('input[type="file"]')]
            .some(el => el.files && el.files.length);
        if (media.length || images.length || files)
            return {ok: false, reason: 'unsupported_attachment'};
        if (Date.now() >= deadline) return {ok: false, reason: 'preview_expired'};
        if (click && (button.disabled || button.getAttribute('aria-disabled') === 'true'
            || Date.now() >= activationDeadline))
            return {ok: false, reason: 'publish_disabled'};
        return {ok: true};
    };
    let state = inspect(click);
    if (!state.ok) return state;
    if (write) {
        // Focus can synchronously restore an operator's draft. Check again
        // after focus, then replace only the still-empty placeholder selection
        // in this same event-loop turn. Native insertText keeps editor input
        // events/undo semantics, as in the message composer.
        editor.focus();
        state = inspect(false);
        if (!state.ok) return state;
        if (document.activeElement !== editor || !editor.isContentEditable)
            return {ok: false, reason: 'focus_changed'};
        const selection = window.getSelection();
        if (!selection) return {ok: false, reason: 'selection_unavailable'};
        const range = document.createRange();
        range.selectNodeContents(editor);
        selection.removeAllRanges();
        selection.addRange(range);
        if (document.activeElement !== editor)
            return {ok: false, reason: 'focus_changed'};
        // insertText splits multiline input into block nodes, whose innerText
        // can add extra paragraph breaks. Escaped text plus BR nodes preserves
        // the approved line breaks without treating the post as HTML.
        const html = text.replace(/&/g, '&amp;').replace(/</g, '&lt;')
            .replace(/>/g, '&gt;').replace(/"/g, '&quot;').replace(/'/g, '&#39;')
            .replace(/\n/g, '<br>');
        const inserted = text.includes('\n')
            ? document.execCommand('insertHTML', false, html)
            : document.execCommand('insertText', false, text);
        if (!inserted)
            return {ok: false, reason: 'insertion_failed'};
        state = inspect(true);
        if (!state.ok) return state;
    }
    if (click) button.click();
    return {ok: true};
}"""


@dataclass
class PostDraft:
    text: str
    author_url: str
    expires: float
    attempted: bool = False


@dataclass
class PostState:
    drafts: dict[str, PostDraft]
    lock: asyncio.Lock


# The runtime renews the tab between calls. A new browser context loses the
# previous context's previews, while a routine tab renewal keeps them.
_STATES: WeakKeyDictionary[BrowserContext, PostState] = WeakKeyDictionary()
_POST_ACTIVATION_SECONDS = 2.0
_POST_ACTIVATION_POLL = 0.05


def profile_url(value: str) -> str:
    parsed = urlsplit(value)
    if (
        parsed.scheme != "https"
        or parsed.netloc != "www.linkedin.com"
        or not re.fullmatch(r"/in/[^/%]+/?", parsed.path)
        or parsed.path.rstrip("/") == "/in/me"
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("Cannot verify the personal author profile.")
    return "https://www.linkedin.com" + parsed.path.rstrip("/") + "/"


def _normalize_line_breaks(text: str) -> str:
    # The editor exposes LF line endings. Normalize before the preview is
    # approved so insertion never has to change already-approved text.
    return text.replace("\r\n", "\n").replace("\r", "\n")


def validate_post_text(text: str) -> None:
    """Refuse text the plain-text composer cannot insert without changing."""
    text = _normalize_line_breaks(text)
    try:
        units = len(text.encode("utf-16-le")) // 2
    except UnicodeEncodeError as exc:
        raise ValueError("Post text must contain valid Unicode.") from exc
    if not text.strip() or units > 3000:
        raise ValueError("Post text must contain 1–3000 UTF-16 units.")
    if any(
        (ord(char) < 32 and char not in "\r\n") or ord(char) == 127 for char in text
    ):
        raise ValueError(
            "Post text must not contain control characters other than line breaks."
        )


class PostComposerOccupied(ValueError):
    """The tool must leave open browser work in place."""


class PostWriter:
    """Keep bounded, expiring, single-attempt previews per extractor session."""

    def __init__(
        self,
        session: PageSession,
        navigator: PageNavigator,
        *,
        resolve_author: Callable[[], Awaitable[str]] | None = None,
    ):
        self._session = session
        self._navigator = navigator
        self._resolve_author = resolve_author

    @property
    def _state(self) -> PostState:
        return _STATES.setdefault(
            self._session.page.context, PostState({}, asyncio.Lock())
        )

    async def prepare_post(self, text: str) -> dict[str, Any]:
        """Bind a preview to the signed-in author without opening the composer."""
        validate_post_text(text)
        if self._resolve_author is None:
            raise ValueError("Cannot resolve the authenticated personal author.")
        await self._refuse_existing_work()
        allow_tool_tab_renewal()
        return self.prepare(text, await self._resolve_author())

    async def _refuse_existing_work(self) -> None:
        """Preserve operator edits before either author lookup or composition."""
        if (
            self._session.page.url == "about:blank"
            and await self._session.is_empty_blank_page()
        ):
            return
        existing_work = await self._session.run_on_linkedin(EXISTING_POST_WORK_JS)
        if (
            not isinstance(existing_work, dict)
            or existing_work.get("blocked") is not False
        ):
            retain_tool_tab()
            raise PostComposerOccupied(
                "Existing browser work cannot be safely replaced. Save or close "
                "open dialogs, editors and uploads before preparing or publishing. "
                "No navigation or post was attempted."
            )

    def prepare(self, text: str, author_url: str) -> dict[str, Any]:
        # LinkedIn counts UTF-16 units, not Python code points, for text limits.
        text = _normalize_line_breaks(text)
        validate_post_text(text)
        author_url = profile_url(author_url)
        now = time.monotonic()
        kept = {
            key: value
            for key, value in self._state.drafts.items()
            if value.expires > now and not value.attempted
        }
        self._state.drafts.clear()
        self._state.drafts.update(kept)
        if len(self._state.drafts) >= 20:
            raise ValueError("Too many pending previews; wait for their expiry.")
        token = secrets.token_urlsafe(24)
        self._state.drafts[token] = PostDraft(text, author_url, now + 600)
        return {
            "status": "preview",
            "draft_id": token,
            "text": text,
            "author_url": author_url,
            "audience": "anyone",
            "expires_in_seconds": 600,
            "published": False,
        }

    async def publish(
        self, draft_id: str, approved_text: str, *, confirmed: bool = False
    ) -> dict[str, Any]:
        async with self._state.lock:
            draft = self._state.drafts.get(draft_id)
            if draft is not None and draft.attempted:
                raise ValueError("Attempt already made. Inspect LinkedIn; never retry.")
            if draft is None or draft.expires <= time.monotonic():
                raise ValueError(
                    "Unknown or expired preview. Inspect LinkedIn before preparing "
                    "another preview if a prior attempt had an unknown outcome."
                )
            if not confirmed:
                return {"status": "confirmation_required", "published": False}
            if approved_text != draft.text:
                raise ValueError("Approved text differs from the exact preview.")
            page = self._session.page
            # Translate the monotonic expiry once for the atomic browser-side
            # deadline check, which also covers transport delay before evaluation.
            deadline = (time.time() + draft.expires - time.monotonic()) * 1000
            await self._refuse_existing_work()
            # The destination can restore work at any stage, including focus.
            # Keep that tab until the publisher verifies that it left the editor.
            retain_tool_tab()
            await self._navigator._navigate_to_page(
                "https://www.linkedin.com/feed/?shareActive=true"
            )
            await self._session.check_rate_limit()
            locale = (await page.locator("html").get_attribute("lang") or "").split(
                "-"
            )[0]
            if locale not in LABELS:
                raise ValueError("Unsupported composer language; no post attempted.")
            labels = LABELS[locale]
            # A rich-text editor and its owner/action must be read from the DOM;
            # body text alone cannot attribute a composer or perform a write.
            dialog = page.locator('dialog[open]:visible, [role="dialog"]:visible')
            await dialog.wait_for(state="visible", timeout=10000)
            if await dialog.count() != 1:
                raise ValueError("Expected exactly one visible composer dialog.")
            if await dialog.locator(
                'a[href*="/company/"],a[href*="/school/"],a[href*="/showcase/"]'
            ).count():
                raise ValueError(
                    "Unsupported composer: an organization actor is present."
                )
            authors = await dialog.locator('a[href*="/in/"]').evaluate_all(
                "els => els.map(e => e.href)"
            )
            if not authors:
                raise ValueError(
                    "Unsupported composer: its author has no verifiable profile link. "
                    "No text was entered and no post was submitted."
                )
            if any(profile_url(url) != draft.author_url for url in authors):
                raise ValueError(
                    "Composer author differs from the approved personal profile."
                )
            audience = dialog.get_by_role("button", name=labels["audience"], exact=True)
            await audience.wait_for(state="visible", timeout=10000)
            if await audience.count() != 1:
                raise ValueError("Cannot verify the approved Anyone audience.")
            editor = dialog.locator('[contenteditable="true"][role="textbox"]:visible')
            await editor.wait_for(state="visible", timeout=10000)
            if await editor.count() != 1 or (await editor.inner_text()).strip():
                raise ValueError("Composer is ambiguous or already contains a draft.")
            button = dialog.get_by_role("button", name=labels["publish"], exact=True)
            await button.wait_for(state="visible", timeout=10000)
            if await button.count() != 1:
                raise ValueError("Cannot uniquely identify the publish action.")
            # Record before any composer mutation: cancellation or transport errors
            # must not permit a second click after an uncertain first attempt.
            if draft.expires <= time.monotonic():
                raise ValueError("Preview expired while waiting for the composer.")
            try:
                async with (
                    linkedin_element(dialog) as checked_dialog,
                    linkedin_element(editor) as checked_editor,
                    linkedin_element(button) as checked_button,
                ):
                    args = {
                        "dialog": checked_dialog,
                        "editor": checked_editor,
                        "author": draft.author_url,
                        "audience": labels["audience"],
                        "action": labels["publish"],
                        "text": "",
                        "deadline": deadline,
                        "click": False,
                    }
                    valid = await checked_button.evaluate(COMPOSER_GUARD_JS, args)
                    if not valid["ok"]:
                        raise ValueError(f"Composer refused: {valid['reason']}")
                    if draft.expires <= time.monotonic():
                        raise ValueError("Preview expired before filling.")
                    draft.attempted = True
                    valid = await checked_button.evaluate(
                        COMPOSER_GUARD_JS,
                        {**args, "text": draft.text, "write": True},
                    )
                    if not valid["ok"]:
                        return {
                            "status": "not_submitted",
                            "reason": valid["reason"],
                            "published": False,
                            "retry_allowed": False,
                        }
                    if draft.expires <= time.monotonic():
                        return {
                            "status": "not_submitted",
                            "reason": "preview_expired",
                            "published": False,
                            "retry_allowed": False,
                        }
                    activation_end = time.monotonic() + _POST_ACTIVATION_SECONDS
                    args = {
                        **args,
                        "text": draft.text,
                        "click": True,
                        "activationDeadline": (time.time() + _POST_ACTIVATION_SECONDS)
                        * 1000,
                    }
                    while True:
                        valid = await checked_button.evaluate(COMPOSER_GUARD_JS, args)
                        if valid["ok"] or valid["reason"] != "publish_disabled":
                            break
                        remaining = (
                            min(activation_end, draft.expires) - time.monotonic()
                        )
                        if remaining <= 0:
                            if draft.expires <= time.monotonic():
                                valid["reason"] = "preview_expired"
                            break
                        # A disabled result proves that no click happened.
                        # Recheck the same pinned elements before trying again.
                        await asyncio.sleep(min(_POST_ACTIVATION_POLL, remaining))
                    if not valid["ok"]:
                        return {
                            "status": "not_submitted",
                            "reason": valid["reason"],
                            "published": False,
                            "retry_allowed": False,
                        }
                # Only an observed navigation to a new post permalink confirms
                # publication. Dialog closure or a generic toast is insufficient.
                await page.wait_for_url(
                    re.compile(
                        r"^https://www\.linkedin\.com/feed/update/urn:li:(activity|share):\d+/?(?:\?.*)?$"
                    ),
                    timeout=10000,
                )
                article = page.locator("main article")
                if await article.count() != 1:
                    return {
                        "status": "outcome_unknown",
                        "published": None,
                        "retry_allowed": False,
                    }
                rendered = " ".join(await article.locator("p").all_inner_texts())
                if " ".join(draft.text.split()) != " ".join(rendered.split()):
                    return {
                        "status": "outcome_unknown",
                        "published": None,
                        "retry_allowed": False,
                    }
                post_authors = await article.locator(
                    'header a[href*="/in/"]'
                ).evaluate_all("els => els.map(e => e.href)")
                if [profile_url(url) for url in post_authors] != [draft.author_url]:
                    return {
                        "status": "outcome_unknown",
                        "published": None,
                        "retry_allowed": False,
                    }
                allow_tool_tab_renewal()
                return {
                    "status": "published",
                    "published": True,
                    "url": urljoin(page.url, urlsplit(page.url).path),
                    "retry_allowed": False,
                }
            except ValueError:
                if not draft.attempted:
                    raise
                return {
                    "status": "outcome_unknown",
                    "published": None,
                    "retry_allowed": False,
                }
            except Exception as exc:
                return {
                    "status": "outcome_unknown",
                    "published": None,
                    "retry_allowed": False,
                    "error_type": type(exc).__name__,
                }
