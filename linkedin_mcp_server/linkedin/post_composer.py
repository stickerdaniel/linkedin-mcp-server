"""Browser-UI LinkedIn post composition and publishing workflow.

Uses the rendered LinkedIn feed composer (``https://www.linkedin.com/feed/``)
with locale-independent structural selectors and ``document.execCommand('insertText')``
so multi-paragraph posts and Unicode formatting survive LinkedIn's editor
without Voyager or other private APIs.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import time
from typing import Any

from patchright.async_api import Page, TimeoutError as PlaywrightTimeoutError

from linkedin_mcp_server.core.exceptions import LinkedInOperationError
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.post_formatter import (
    LINKEDIN_POST_MAX_CHARS,
    BulletStyle,
    MediaKind,
    PostFormatStyle,
    build_raw_post,
    format_linkedin_post,
    validate_media_paths,
)
from linkedin_mcp_server.linkedin.session import PageSession

logger = logging.getLogger(__name__)

_FEED_URL = "https://www.linkedin.com/feed/"
_COMPOSER_OPEN_TIMEOUT_MS = 10_000
_COMPOSER_SUBMIT_TIMEOUT_MS = 15_000
_MEDIA_UPLOAD_TIMEOUT_MS = 30_000
_FILE_CHOOSER_TIMEOUT_MS = 1_500

_FIND_START_POST_BUTTON_JS = r"""() => {
    const visible = el => {
        if (!el) return false;
        const style = getComputedStyle(el);
        return (
            style.visibility !== 'hidden' &&
            style.display !== 'none' &&
            style.visibility !== 'collapse' &&
            !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
        );
    };
    const main = document.querySelector('main');
    if (!main) return {status: 'no_main'};

    // The share box sits at the top of <main> above any feed item ([data-urn])
    // or <article>. Its primary trigger is a wide visible <button> without
    // aria-haspopup or aria-expanded.
    const buttons = Array.from(main.querySelectorAll('button')).filter(btn => {
        if (!visible(btn)) return false;
        if (btn.disabled || (btn.getAttribute('aria-disabled') || '').toLowerCase() === 'true') {
            return false;
        }
        if (btn.closest('aside') || btn.closest('[data-urn]') || btn.closest('article')) {
            return false;
        }
        if (btn.hasAttribute('aria-haspopup') || btn.hasAttribute('aria-expanded')) {
            return false;
        }
        return btn.offsetWidth >= 150;
    });

    if (buttons.length === 0) return {status: 'not_found'};
    buttons[0].click();
    return {status: 'clicked'};
}"""

# The composer is a contenteditable [role="textbox"] inside [role="dialog"];
# URL navigation and innerText cannot focus or insert text into the editor.
_WRITE_POST_EDITOR_JS = r"""(arg) => {
    const visible = el => {
        if (!el) return false;
        const style = getComputedStyle(el);
        return (
            style.visibility !== 'hidden' &&
            style.display !== 'none' &&
            style.visibility !== 'collapse' &&
            !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
        );
    };
    const normalizeLines = text =>
        String(text || '').replace(/\r\n/g, '\n').replace(/\r/g, '\n').trim();

    const dialogs = Array.from(document.querySelectorAll('[role="dialog"]')).filter(visible);
    const dialog = dialogs.find(d => d.querySelector('[role="textbox"][contenteditable="true"]'));
    if (!dialog) return {status: 'no_dialog'};

    const editors = Array.from(
        dialog.querySelectorAll('[role="textbox"][contenteditable="true"]')
    ).filter(visible);
    if (editors.length !== 1) return {status: 'no_editor', count: editors.length};

    const editor = editors[0];
    if ((editor.innerText || '').replace(/\s+/g, ' ').trim()) {
        return {status: 'occupied'};
    }

    editor.focus();
    if (document.activeElement !== editor) {
        return {status: 'focus_failed'};
    }

    if (
        typeof document.queryCommandSupported !== 'function' ||
        !document.queryCommandSupported('insertText') ||
        typeof document.execCommand !== 'function'
    ) {
        return {status: 'unsupported'};
    }

    const inserted = document.execCommand('insertText', false, arg.text);
    const observed = normalizeLines(editor.innerText);
    const expected = normalizeLines(arg.text);

    return {
        status: inserted ? 'written' : 'insert_failed',
        matched: observed === expected,
        observedLength: observed.length,
    };
}"""

_SUBMIT_POST_JS = r"""() => {
    const visible = el => {
        if (!el) return false;
        const style = getComputedStyle(el);
        return (
            style.visibility !== 'hidden' &&
            style.display !== 'none' &&
            style.visibility !== 'collapse' &&
            !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
        );
    };
    const dialogs = Array.from(document.querySelectorAll('[role="dialog"]')).filter(visible);
    const dialog = dialogs.find(d => d.querySelector('[role="textbox"][contenteditable="true"]'));
    if (!dialog) return {status: 'no_dialog'};

    // In LinkedIn's post composer dialog, the submit button is the last visible
    // non-popup button at the bottom of the dialog (after media/schedule/etc.).
    const buttons = Array.from(dialog.querySelectorAll('button')).filter(btn => {
        if (!visible(btn)) return false;
        if (btn.hasAttribute('aria-haspopup') || btn.hasAttribute('aria-expanded')) {
            return false;
        }
        return true;
    });
    if (buttons.length === 0) return {status: 'no_button'};

    const submitBtn = buttons[buttons.length - 1];
    if (
        submitBtn.disabled ||
        (submitBtn.getAttribute('aria-disabled') || '').toLowerCase() === 'true'
    ) {
        return {status: 'disabled'};
    }
    submitBtn.click();
    return {status: 'clicked'};
}"""

# Dialog open/close and [role="alert"] error state live only in [role="dialog"],
# because LinkedIn keeps /feed/ as the URL while the composer modal is open.
_CHECK_DIALOG_STATE_JS = r"""() => {
    const visible = el => {
        if (!el) return false;
        const style = getComputedStyle(el);
        return (
            style.visibility !== 'hidden' &&
            style.display !== 'none' &&
            style.visibility !== 'collapse' &&
            !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
        );
    };
    const dialogs = Array.from(document.querySelectorAll('[role="dialog"]')).filter(visible);
    const composer = dialogs.find(d => d.querySelector('[role="textbox"][contenteditable="true"]'));
    if (!composer) return {open: false, alert: null};
    const alertEl = composer.querySelector('[role="alert"]');
    const alertText = alertEl && visible(alertEl) ? (alertEl.innerText || '').trim() : null;
    return {open: true, alert: alertText || null};
}"""

# File inputs carry no visible text and are hidden inside [role="dialog"], so
# matching accept attributes requires inspecting input[type="file"] in the DOM.
_FIND_MATCHING_FILE_INPUT_JS = r"""(kind) => {
    const visible = el => {
        if (!el) return false;
        const style = getComputedStyle(el);
        return (
            style.visibility !== 'hidden' &&
            style.display !== 'none' &&
            style.visibility !== 'collapse' &&
            !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
        );
    };
    const matchesKind = accept => {
        const value = (accept || '').toLowerCase();
        if (kind === 'image') return value.includes('image') || value.includes('.png') || value.includes('.jpg');
        if (kind === 'video') return value.includes('video') || value.includes('.mp4') || value.includes('.mov');
        if (kind === 'document') {
            return value.includes('pdf') || value.includes('.doc') || value.includes('.ppt') || value.includes('application/');
        }
        return false;
    };
    const dialogs = Array.from(document.querySelectorAll('[role="dialog"]')).filter(visible);
    for (let dIdx = 0; dIdx < dialogs.length; dIdx++) {
        const inputs = Array.from(dialogs[dIdx].querySelectorAll('input[type="file"]'));
        for (let iIdx = 0; iIdx < inputs.length; iIdx++) {
            const accept = inputs[iIdx].getAttribute('accept') || '';
            if (matchesKind(accept)) {
                return {found: true, dialogIndex: dIdx, inputIndex: iIdx, accept};
            }
        }
    }
    return {found: false};
}"""

# Toolbar buttons inside [role="dialog"] have no URLs or locale-stable text,
# so counting enabled non-popup buttons requires inspecting the dialog DOM.
_TOOLBAR_BUTTON_COUNT_JS = r"""() => {
    const visible = el => {
        if (!el) return false;
        const style = getComputedStyle(el);
        return (
            style.visibility !== 'hidden' &&
            style.display !== 'none' &&
            style.visibility !== 'collapse' &&
            !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
        );
    };
    const dialogs = Array.from(document.querySelectorAll('[role="dialog"]')).filter(visible);
    const dialog = dialogs.find(d => d.querySelector('[role="textbox"][contenteditable="true"]'));
    if (!dialog) return 0;
    const buttons = Array.from(dialog.querySelectorAll('button')).filter(btn => {
        if (!visible(btn)) return false;
        if (btn.disabled || (btn.getAttribute('aria-disabled') || '').toLowerCase() === 'true') {
            return false;
        }
        if (btn.hasAttribute('aria-haspopup') || btn.hasAttribute('aria-expanded')) {
            return false;
        }
        return true;
    });
    // Exclude the first button (top-right close/visibility) and last button (Submit).
    return Math.max(0, buttons.length - 1);
}"""

# Media/document toolbar buttons are icon-only controls inside [role="dialog"]
# with locale-dependent labels and no href, so they are probed structurally.
_CLICK_TOOLBAR_BUTTON_JS = r"""(index) => {
    const visible = el => {
        if (!el) return false;
        const style = getComputedStyle(el);
        return (
            style.visibility !== 'hidden' &&
            style.display !== 'none' &&
            style.visibility !== 'collapse' &&
            !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
        );
    };
    const dialogs = Array.from(document.querySelectorAll('[role="dialog"]')).filter(visible);
    const dialog = dialogs.find(d => d.querySelector('[role="textbox"][contenteditable="true"]'));
    if (!dialog) return false;
    const buttons = Array.from(dialog.querySelectorAll('button')).filter(btn => {
        if (!visible(btn)) return false;
        if (btn.disabled || (btn.getAttribute('aria-disabled') || '').toLowerCase() === 'true') {
            return false;
        }
        if (btn.hasAttribute('aria-haspopup') || btn.hasAttribute('aria-expanded')) {
            return false;
        }
        return true;
    });
    if (index < 0 || index >= buttons.length - 1) return false;
    buttons[index].click();
    return true;
}"""

# Media upload progressbar, error alerts, attachment previews, and sub-step
# Next/Done buttons live only in [role="dialog"] without URL or text stability.
_SETTLE_MEDIA_SUBSTEP_JS = r"""(docTitle) => {
    const visible = el => {
        if (!el) return false;
        const style = getComputedStyle(el);
        return (
            style.visibility !== 'hidden' &&
            style.display !== 'none' &&
            style.visibility !== 'collapse' &&
            !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length)
        );
    };
    const dialogs = Array.from(document.querySelectorAll('[role="dialog"]')).filter(visible);
    if (dialogs.length === 0) return {state: 'no_dialog'};

    const composer = dialogs.find(d => {
        const tb = d.querySelector('[role="textbox"][contenteditable="true"]');
        return tb && visible(tb);
    });
    if (composer) {
        const alertEl = composer.querySelector('[role="alert"]');
        if (alertEl && visible(alertEl) && (alertEl.innerText || '').trim()) {
            return {state: 'alert', alert: (alertEl.innerText || '').trim()};
        }
        const progressEl = composer.querySelector('[role="progressbar"]');
        if (progressEl && visible(progressEl)) {
            return {state: 'uploading'};
        }
        const hasAttachmentPreview = Array.from(
            composer.querySelectorAll('img, video, iframe, embed, object')
        ).some(visible);
        const buttons = Array.from(composer.querySelectorAll('button')).filter(btn => {
            if (!visible(btn)) return false;
            if (btn.hasAttribute('aria-haspopup') || btn.hasAttribute('aria-expanded')) return false;
            return true;
        });
        const submit = buttons.length ? buttons[buttons.length - 1] : null;
        const submitReady = !!(
            hasAttachmentPreview &&
            submit &&
            !submit.disabled &&
            (submit.getAttribute('aria-disabled') || '').toLowerCase() !== 'true'
        );
        return {state: 'composer_ready', submitReady};
    }

    // A media/document sub-step dialog is active: optionally fill document title
    // and click the last enabled action button (Next / Done).
    const activeDialog = dialogs[dialogs.length - 1];
    const subAlert = activeDialog.querySelector('[role="alert"]');
    if (subAlert && visible(subAlert) && (subAlert.innerText || '').trim()) {
        return {state: 'alert', alert: (subAlert.innerText || '').trim()};
    }
    if (docTitle) {
        const textInputs = Array.from(
            activeDialog.querySelectorAll('input[type="text"], input:not([type])')
        ).filter(visible);
        if (textInputs.length === 1 && !textInputs[0].value) {
            textInputs[0].focus();
            textInputs[0].value = docTitle;
            textInputs[0].dispatchEvent(new Event('input', {bubbles: true}));
            textInputs[0].dispatchEvent(new Event('change', {bubbles: true}));
        }
    }
    const buttons = Array.from(activeDialog.querySelectorAll('button')).filter(btn => {
        if (!visible(btn)) return false;
        if (btn.hasAttribute('aria-haspopup') || btn.hasAttribute('aria-expanded')) return false;
        return true;
    });
    const nextBtn = buttons.length ? buttons[buttons.length - 1] : null;
    if (
        nextBtn &&
        !nextBtn.disabled &&
        (nextBtn.getAttribute('aria-disabled') || '').toLowerCase() !== 'true'
    ) {
        nextBtn.click();
        return {state: 'advanced_substep'};
    }
    return {state: 'waiting_substep'};
}"""


class PostComposer:
    """Own LinkedIn feed post creation through the browser UI."""

    def __init__(self, session: PageSession, navigator: PageNavigator) -> None:
        self._session = session
        self._navigator = navigator

    @property
    def _page(self) -> Page:
        return self._session.page

    async def _wait_for_composer_dialog(self) -> bool:
        deadline = time.monotonic() + _COMPOSER_OPEN_TIMEOUT_MS / 1_000
        while time.monotonic() < deadline:
            state = await self._page.evaluate(_CHECK_DIALOG_STATE_JS)
            if isinstance(state, dict) and state.get("open"):
                return True
            await asyncio.sleep(0.1)
        return False

    async def _wait_for_composer_close(self) -> tuple[bool, str | None]:
        deadline = time.monotonic() + _COMPOSER_SUBMIT_TIMEOUT_MS / 1_000
        last_alert: str | None = None
        while time.monotonic() < deadline:
            state = await self._page.evaluate(_CHECK_DIALOG_STATE_JS)
            if isinstance(state, dict):
                if not state.get("open"):
                    return True, None
                if state.get("alert"):
                    last_alert = str(state["alert"])
            await asyncio.sleep(0.15)
        return False, last_alert

    async def _set_matching_file_input(
        self, media_kind: MediaKind, file_strs: list[str]
    ) -> bool:
        match = await self._page.evaluate(_FIND_MATCHING_FILE_INPUT_JS, media_kind)
        if not isinstance(match, dict) or not match.get("found"):
            return False
        dialog_idx = int(match["dialogIndex"])
        input_idx = int(match["inputIndex"])
        locator = (
            self._page.locator('[role="dialog"]')
            .nth(dialog_idx)
            .locator('input[type="file"]')
            .nth(input_idx)
        )
        await locator.set_input_files(file_strs)
        return True

    async def _attach_media(
        self,
        media_kind: MediaKind,
        paths: list[Path],
        *,
        document_title: str | None = None,
    ) -> bool:
        """Attach validated image, video, or document files to the open composer."""
        file_strs = [str(p) for p in paths]
        attached = await self._set_matching_file_input(media_kind, file_strs)

        if not attached:
            btn_count = await self._page.evaluate(_TOOLBAR_BUTTON_COUNT_JS)
            count = int(btn_count) if isinstance(btn_count, int) else 0
            # Scan toolbar buttons from right to left (media/doc controls sit near
            # the bottom toolbar rather than the top header).
            for idx in range(count - 1, -1, -1):
                try:
                    async with self._page.expect_file_chooser(
                        timeout=_FILE_CHOOSER_TIMEOUT_MS
                    ) as fc_info:
                        clicked = await self._page.evaluate(
                            _CLICK_TOOLBAR_BUTTON_JS, idx
                        )
                        if not clicked:
                            continue
                    chooser = await fc_info.value
                    # Verify whether the file input revealed matches media_kind,
                    # or accept if no specific input accept attribute was found.
                    matched = await self._page.evaluate(
                        _FIND_MATCHING_FILE_INPUT_JS, media_kind
                    )
                    if isinstance(matched, dict) and matched.get("found"):
                        await chooser.set_files(file_strs)
                        attached = True
                        break
                except PlaywrightTimeoutError:
                    # Clicking may have opened a document/media sub-modal with its
                    # own <input type="file"> instead of a native file chooser.
                    if await self._set_matching_file_input(media_kind, file_strs):
                        attached = True
                        break
                except Exception:
                    logger.debug(
                        "Toolbar button %d did not accept %s",
                        idx,
                        media_kind,
                        exc_info=True,
                    )

        if not attached:
            raise LinkedInOperationError(
                f"Could not find a {media_kind} upload control in LinkedIn's post composer."
            )

        deadline = time.monotonic() + _MEDIA_UPLOAD_TIMEOUT_MS / 1_000
        while time.monotonic() < deadline:
            res = await self._page.evaluate(_SETTLE_MEDIA_SUBSTEP_JS, document_title)
            if isinstance(res, dict):
                if res.get("state") == "alert":
                    raise LinkedInOperationError(
                        f"LinkedIn rejected {media_kind} attachment: {res.get('alert')}"
                    )
                if res.get("state") == "composer_ready" and res.get("submitReady"):
                    return True
            await asyncio.sleep(0.25)
        return False

    async def create_post(
        self,
        content: str,
        *,
        confirm_post: bool = False,
        format_markdown: bool = True,
        style: PostFormatStyle = "unicode",
        bullet_style: BulletStyle = "bullet",
        media_paths: list[str] | None = None,
        document_title: str | None = None,
    ) -> dict[str, Any]:
        """Format (optionally) and preview or publish a LinkedIn post.

        When ``confirm_post`` is False, formats the content, opens the LinkedIn
        post composer, inserts the text (and optional media/PDF attachments) to
        verify they survive LinkedIn's editor, and closes the composer without
        publishing. When ``confirm_post`` is True, clicks Post and waits for
        the composer dialog to close.
        """
        media_kind, resolved_media = validate_media_paths(media_paths)

        if format_markdown:
            formatted = format_linkedin_post(
                content, style=style, bullet_style=bullet_style
            )
        else:
            formatted = build_raw_post(content)

        if not formatted.within_limit:
            raise ValueError(
                f"Post is {formatted.character_count} characters, exceeding LinkedIn's "
                f"{LINKEDIN_POST_MAX_CHARS}-character limit."
            )

        await self._navigator._navigate_to_page(_FEED_URL)
        await self._session.check_rate_limit()
        await self._page.wait_for_selector("main")

        clicked = await self._page.evaluate(_FIND_START_POST_BUTTON_JS)
        if not isinstance(clicked, dict) or clicked.get("status") != "clicked":
            raise LinkedInOperationError(
                "Could not locate the 'Start a post' button on the LinkedIn feed."
            )

        if not await self._wait_for_composer_dialog():
            raise LinkedInOperationError(
                "LinkedIn post composer dialog did not open after clicking 'Start a post'."
            )

        write_res = await self._page.evaluate(
            _WRITE_POST_EDITOR_JS, {"text": formatted.formatted_text}
        )
        if not isinstance(write_res, dict) or write_res.get("status") != "written":
            status = (
                write_res.get("status") if isinstance(write_res, dict) else "unknown"
            )
            raise LinkedInOperationError(
                f"Failed to insert post text into LinkedIn composer ({status})."
            )

        editor_verified = bool(write_res.get("matched", False))

        attachments_verified: bool | None = None
        attachments: list[dict[str, str]] = []
        if media_kind is not None and resolved_media:
            attachments_verified = await self._attach_media(
                media_kind, resolved_media, document_title=document_title
            )
            attachments = [
                {"path": str(p), "name": p.name, "kind": media_kind}
                for p in resolved_media
            ]

        base_result: dict[str, Any] = {
            "url": self._page.url,
            "formatted_text": formatted.formatted_text,
            "character_count": formatted.character_count,
            "remaining_characters": formatted.remaining_characters,
            "within_limit": formatted.within_limit,
            "line_count": formatted.line_count,
            "see_more_preview": formatted.see_more_preview,
            "hashtags": formatted.hashtags,
            "warnings": formatted.warnings,
            "editor_verified": editor_verified,
        }
        if attachments:
            base_result["attachments"] = attachments
            base_result["attachments_verified"] = attachments_verified

        if not confirm_post:
            try:
                await self._page.keyboard.press("Escape")
            except Exception:
                logger.debug("Could not press Escape after preview", exc_info=True)
            return {
                **base_result,
                "status": "preview",
                "posted": False,
                "retry_safe": True,
            }

        if attachments and not attachments_verified:
            return {
                **base_result,
                "status": "attachment_failed",
                "posted": False,
                "retry_safe": True,
                "error": "Requested attachment did not finish uploading or rendering in the composer; post was not submitted.",
            }

        submit_res = await self._page.evaluate(_SUBMIT_POST_JS)
        if not isinstance(submit_res, dict) or submit_res.get("status") != "clicked":
            status = (
                submit_res.get("status") if isinstance(submit_res, dict) else "unknown"
            )
            return {
                **base_result,
                "status": f"submit_{status}",
                "posted": False,
                "retry_safe": True,
            }

        closed, alert = await self._wait_for_composer_close()
        if not closed:
            return {
                **base_result,
                "status": "post_failed",
                "posted": False,
                "retry_safe": False,
                "error": alert
                or "Post composer did not close after clicking Post; check LinkedIn before retrying.",
            }

        return {
            **base_result,
            "status": "posted",
            "posted": True,
            "retry_safe": False,
        }
