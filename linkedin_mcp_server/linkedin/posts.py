"""Content-search workflow behind the LinkedIn "Posts" tab."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import json
import re

from patchright.async_api import (
    Error as PlaywrightError,
    Locator,
    Page,
    Response,
    TimeoutError as PlaywrightTimeoutError,
)

from linkedin_mcp_server.linkedin.capture import (
    CaptureMode,
    CapturePlan,
    SectionCapture,
)
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
    normalize_message_text,
    post_action_result,
)
from linkedin_mcp_server.linkedin.link_metadata import Reference
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.search_urls import (
    CONTENT_SORT_BY_MAP,
    build_content_search_url,
)
from linkedin_mcp_server.linkedin.session import PageSession

POST_COMPOSE_URL = "https://www.linkedin.com/sharing/compose"
# LinkedIn renders the post composer inside a native <dialog open> whose editor
# is a contenteditable textbox. Every selector here uses generic tags and ARIA
# attributes (no layout classes, no hardcoded label values).
_EDITOR_IN_DIALOG_SELECTOR = '[role="textbox"][contenteditable="true"]'
_EDITOR_SELECTOR = f"dialog[open] {_EDITOR_IN_DIALOG_SELECTOR}"
_COMPOSE_DIALOG_SELECTOR = f"dialog[open]:has({_EDITOR_IN_DIALOG_SELECTOR})"
_OVERLAY_DIALOG_SELECTOR = f"dialog[open]:not(:has({_EDITOR_IN_DIALOG_SELECTOR}))"
_ATTACHED_MEDIA_IMG_SELECTOR = 'img[src^="blob:"], img[src^="data:"]'
# Restrict the fallback file-input search to the light DOM so it never pierces
# the messaging overlay's open shadow root (#interop-outlet).
_LIGHT_FILE_INPUT_SELECTOR = 'css:light=input[type="file"]'

# Explicit per-locale button label tables keyed by document.documentElement.lang
# primary subtag (AGENTS.md: LinkedIn Page Rules). Structural fallbacks handle
# locales absent from these tables.
_POST_BUTTON_LABELS: dict[str, tuple[str, ...]] = {
    "en": ("Post",),
    "pt": ("Publicar",),
    "es": ("Publicar",),
    "de": ("Posten", "Beitrag posten"),
    "fr": ("Publier",),
    "it": ("Pubblica",),
}
_MEDIA_BUTTON_LABELS: dict[str, tuple[str, ...]] = {
    "en": ("Media", "Add media", "Add a photo"),
    "pt": ("Mídia", "Adicionar mídia", "Adicionar uma foto"),
    "es": ("Contenido multimedia", "Añadir contenido multimedia", "Foto"),
    "de": ("Medien", "Medien hinzufügen"),
    "fr": ("Médias", "Ajouter un média"),
    "it": ("Contenuti multimediali", "Aggiungi contenuti multimediali"),
}
_MEDIA_NEXT_LABELS: dict[str, tuple[str, ...]] = {
    "en": ("Next", "Done"),
    "pt": ("Avançar", "Próximo", "Concluir", "Concluído"),
    "es": ("Siguiente", "Listo"),
    "de": ("Weiter", "Fertig"),
    "fr": ("Suivant", "Terminé"),
    "it": ("Avanti", "Fine"),
}
_START_POST_LABELS: dict[str, tuple[str, ...]] = {
    "en": ("Start a post",),
    "pt": ("Começar publicação",),
    "es": ("Crear publicación",),
    "de": ("Beitrag beginnen",),
    "fr": ("Commencer un post",),
    "it": ("Avvia un post",),
}

# Content search is an infinite scroll with no ``&start=`` pagination, so
# ``max_pages`` caps scroll depth instead of fetching discrete pages. One
# nominal "page" is this many scrolls.
_CONTENT_SCROLLS_PER_REQUESTED_PAGE = 5


def _retains_sort(landed_url: str, token: str) -> bool:
    try:
        values = parse_qs(urlsplit(landed_url).query, keep_blank_values=True).get(
            "sortBy", []
        )
        return len(values) == 1 and json.loads(values[0]) == [token]
    except ValueError:
        return False


class PostSearch:
    """Own the one workflow whose subject is LinkedIn post content.

    The section reader owns navigation and capture; the session supplies the
    settled URL so an ignored sort cannot look as though it was retained.
    """

    def __init__(self, session: PageSession, capture: SectionCapture):
        self._session = session
        self._capture = capture

    async def search_posts(
        self,
        keywords: str,
        date_posted: str | None = None,
        max_pages: int = 3,
        content_type: str | None = None,
        sort_by: str | None = None,
    ) -> dict[str, Any]:
        """Search LinkedIn posts/content and extract the results page.

        Reproduces the LinkedIn "Posts" content-search tab — the surface for
        catching informal "we're hiring" / "Buscamos ..." posts before a
        formal job listing exists.

        Args:
            keywords: Free-text query (e.g. "Buscamos Unity", "estamos contratando").
            date_posted: Optional recency filter, one of the keys of
                ``search_urls.CONTENT_DATE_POSTED_MAP``. Invalid values raise
                ``FilterValidationError`` (a ``ValueError`` subclass) rather
                than reaching LinkedIn, which would ignore them silently and
                return unfiltered results that look filtered.
            content_type: Optional "Content type" filter, one of the keys of
                ``search_urls.CONTENT_TYPE_MAP`` (e.g. "documents" for the
                PDFs and slide decks people upload). Refused when unknown,
                like ``date_posted``.
            sort_by: Optional ``date`` for Latest or
                ``relevance`` for Top match. Unknown values are refused;
                omission or a blank value keeps LinkedIn's default ordering.
            max_pages: Scroll depth, expressed in result "pages" of roughly
                ``_CONTENT_SCROLLS_PER_REQUESTED_PAGE`` scrolls each (default
                3). Content search is an infinite scroll with no per-page URL,
                so this caps how far the page is scrolled rather than fetching
                discrete ``&start=`` pages.

        Returns:
            {url, sections: {search_results: text}} plus optional ``references``
            (post authors, companies, linked jobs, and ``feed_post`` permalinks
            read from the payload responses) and ``section_errors``.
            Verified live: the results page renders no per-post permalink
            anchors in the DOM; the permalinks come from the JSON/document
            responses instead, in either ``/feed/update/<urn>/`` or
            ``/posts/<slug>`` form (both valid). The LLM should parse the raw
            text to extract each post's author, headline, body, date, and
            reaction counts.
            If the settled URL drops or changes an explicit sort, results are
            retained with a ``filters_dropped`` section error.
        """
        # Builds before it navigates, so a recency filter LinkedIn would
        # ignore is refused rather than answered with unfiltered results.
        url = build_content_search_url(
            keywords,
            date_posted=date_posted,
            content_type=content_type,
            sort_by=sort_by,
        )
        sort_token = (
            CONTENT_SORT_BY_MAP[sort_by.strip()]
            if sort_by and sort_by.strip()
            else None
        )
        max_scrolls = max(1, max_pages) * _CONTENT_SCROLLS_PER_REQUESTED_PAGE
        extracted = await self._capture.capture(
            url,
            section_name="search_results",
            plan=CapturePlan(
                CaptureMode.SEARCH_RESULTS | CaptureMode.POST_PERMALINKS,
                max_scrolls,
            ),
        )

        sections: dict[str, str] = {}
        references: dict[str, list[Reference]] = {}
        section_errors: dict[str, dict[str, Any]] = {}
        if extracted.text and extracted.text != RATE_LIMITED_SECTION_TEXT:
            sections["search_results"] = extracted.text
            if extracted.references:
                references["search_results"] = extracted.references
        elif extracted.text == RATE_LIMITED_SECTION_TEXT:
            section_errors["search_results"] = {
                "error_type": "rate_limit",
                "error_message": extracted.text,
            }
        elif extracted.error:
            section_errors["search_results"] = extracted.error

        if sort_token is not None and extracted.text != RATE_LIMITED_SECTION_TEXT:
            if extracted.error:
                section_errors["search_results"] = extracted.error
            elif not _retains_sort(self._session.page.url, sort_token):
                section_errors["search_results"] = {
                    "error_type": "filters_dropped",
                    "error_message": (
                        f"LinkedIn did not keep sortBy={json.dumps([sort_token])}; "
                        "the returned post order is not verified."
                    ),
                }

        result: dict[str, Any] = {"url": url, "sections": sections}
        if references:
            result["references"] = references
        if section_errors:
            result["section_errors"] = section_errors
        return result


class PostComposer:
    """Create and publish a LinkedIn post through /sharing/compose."""

    _POLL_INTERVAL_MS = 250
    _EDITOR_WAIT_TIMEOUT_MS = 20000
    _OVERLAY_DISMISS_POLLS = 10
    _MEDIA_WAIT_POLLS = 40
    _POST_ENABLE_POLLS = 20
    _PUBLISH_POLL_INTERVAL_MS = 500
    _PUBLISH_TEXT_POLLS = 30
    _PUBLISH_IMAGE_POLLS = 60
    _FILE_CHOOSER_TIMEOUT_MS = 10000
    _ATTACH_SETTLE_MS = 500

    def __init__(self, session: PageSession, navigator: PageNavigator):
        self._session = session
        self._navigator = navigator

    @staticmethod
    def _compose_scope(page: Page) -> Locator:
        return page.locator(_COMPOSE_DIALOG_SELECTOR).first

    @staticmethod
    def _overlay_dialogs(page: Page) -> Locator:
        return page.locator(_OVERLAY_DIALOG_SELECTOR)

    @staticmethod
    async def _page_lang(page: Page) -> str:
        try:
            raw = await page.evaluate(
                "() => (document.documentElement?.lang || '').trim().toLowerCase()"
            )
        except PlaywrightError:
            return ""
        if not isinstance(raw, str):
            return ""
        return raw.split("-", 1)[0].split("_", 1)[0]

    async def _dismiss_blocking_dialogs(self, page: Page) -> None:
        """Close promotional/upsell <dialog open> overlays sitting above the composer."""
        overlays = self._overlay_dialogs(page)
        for _ in range(5):
            count = await overlays.count()
            if count == 0:
                return
            dlg = overlays.last
            dismissed = False
            # Promotional dialogs put the close control as the first labeled button.
            close_btn = dlg.locator("button[aria-label]").first
            if await close_btn.count() > 0:
                try:
                    await close_btn.click(timeout=3000)
                    dismissed = True
                except PlaywrightError:
                    dismissed = False
            if not dismissed:
                try:
                    await page.keyboard.press("Escape")
                except PlaywrightError:
                    return
            for _ in range(self._OVERLAY_DISMISS_POLLS):
                await page.wait_for_timeout(self._POLL_INTERVAL_MS)
                if await overlays.count() < count:
                    break
            else:
                return

    @staticmethod
    async def _find_post_button(compose_scope: Locator, lang: str) -> Locator | None:
        for label in _POST_BUTTON_LABELS.get(lang, ()):
            loc = compose_scope.get_by_role("button", name=label, exact=True)
            if await loc.count() > 0:
                return loc.last
        # Structural fallback: icon controls in the compose dialog carry
        # aria-label; the primary submit button has visible text and no aria-label.
        unlabeled = compose_scope.locator("button:not([aria-label])")
        if await unlabeled.count() > 0:
            return unlabeled.last
        return None

    @staticmethod
    async def _find_media_button(compose_scope: Locator, lang: str) -> Locator | None:
        for label in _MEDIA_BUTTON_LABELS.get(lang, ()):
            loc = compose_scope.get_by_role("button", name=label, exact=True)
            if await loc.count() > 0:
                return loc.first
        for label in _MEDIA_BUTTON_LABELS.get(lang, ()):
            loc = compose_scope.get_by_role("button", name=label)
            if await loc.count() > 0:
                return loc.first
        # Structural fallback for unlisted locales: the first labeled button in
        # the composer is Dismiss at the top-right; the second is Media in the
        # toolbar.
        labeled = compose_scope.locator("button[aria-label]")
        if await labeled.count() >= 2:
            return labeled.nth(1)
        return None

    @staticmethod
    async def _find_media_next_button(
        media_dialog: Locator, lang: str
    ) -> Locator | None:
        for label in _MEDIA_NEXT_LABELS.get(lang, ()):
            loc = media_dialog.get_by_role("button", name=label, exact=True)
            if await loc.count() > 0:
                return loc.last
        # Structural fallback: every icon button in the Media Editor dialog
        # carries aria-label, leaving only Back and Next/Done unlabeled.
        unlabeled = media_dialog.locator("button:not([aria-label])")
        if await unlabeled.count() > 0:
            return unlabeled.last
        return None

    @staticmethod
    async def _click_with_fallback(locator: Locator) -> str:
        """Prefer a trusted Playwright click, falling back to DOM click on overflow."""
        try:
            await locator.scroll_into_view_if_needed(timeout=3000)
        except PlaywrightError:
            pass
        try:
            await locator.click(timeout=5000)
            return "playwright_click"
        except PlaywrightError:
            await locator.evaluate("el => el.click()")
            return "dom_click"

    @staticmethod
    async def _has_attached_image(
        compose_scope: Locator,
        initial_compose_imgs: int,
        initial_blob_imgs: int,
    ) -> bool:
        blob_imgs = compose_scope.locator(_ATTACHED_MEDIA_IMG_SELECTOR)
        blob_count = await blob_imgs.count()
        if blob_count > initial_blob_imgs:
            try:
                loaded = await blob_imgs.last.evaluate(
                    "el => Boolean(el.complete && el.naturalWidth > 0)"
                )
                return bool(loaded)
            except PlaywrightError:
                return False
        return (
            blob_count == initial_blob_imgs
            and await compose_scope.locator("img").count() > initial_compose_imgs
        )

    async def _attach_image(
        self,
        page: Page,
        compose_scope: Locator,
        media_btn: Locator,
        resolved_path: str,
        lang: str,
    ) -> str | None:
        """Attach *resolved_path* to *compose_scope* and confirm the media editor dialog.

        Returns ``None`` on success, or an error message if attachment failed.
        """
        await self._dismiss_blocking_dialogs(page)
        initial_overlay_count = await self._overlay_dialogs(page).count()
        initial_compose_imgs = await compose_scope.locator("img").count()
        initial_blob_imgs = await compose_scope.locator(
            _ATTACHED_MEDIA_IMG_SELECTOR
        ).count()
        initial_light_inputs = await page.locator(_LIGHT_FILE_INPUT_SELECTOR).count()

        # Chromium requires a trusted user gesture to open the native file chooser,
        # so never fall back to untrusted el.click() for the Media trigger.
        async def _trusted_click_media() -> None:
            try:
                await media_btn.scroll_into_view_if_needed(timeout=3000)
            except PlaywrightError:
                pass
            try:
                await media_btn.click(timeout=5000)
            except PlaywrightError:
                await self._dismiss_blocking_dialogs(page)
                await media_btn.click(force=True, timeout=5000)

        try:
            async with page.expect_file_chooser(
                timeout=self._FILE_CHOOSER_TIMEOUT_MS
            ) as fc_info:
                await _trusted_click_media()
            file_chooser = await fc_info.value
            await file_chooser.set_files(resolved_path)
        except PlaywrightTimeoutError:
            light_inputs = page.locator(_LIGHT_FILE_INPUT_SELECTOR)
            if await light_inputs.count() <= initial_light_inputs:
                dialog_inputs = page.locator('dialog[open] input[type="file"]')
                if await dialog_inputs.count() == 0:
                    return "LinkedIn did not open a file chooser after clicking Media."
                await dialog_inputs.last.set_input_files(resolved_path)
            else:
                await light_inputs.last.set_input_files(resolved_path)

        # Wait for either the secondary Media Editor dialog or a direct attachment
        # inside the compose dialog.
        media_dialog_opened = False
        for _ in range(self._MEDIA_WAIT_POLLS):
            if await self._overlay_dialogs(page).count() > initial_overlay_count:
                media_dialog_opened = True
                break
            if await self._has_attached_image(
                compose_scope, initial_compose_imgs, initial_blob_imgs
            ):
                break
            await page.wait_for_timeout(self._POLL_INTERVAL_MS)

        if media_dialog_opened:
            media_dialog = self._overlay_dialogs(page).last
            next_btn: Locator | None = None
            for _ in range(self._MEDIA_WAIT_POLLS):
                candidate = await self._find_media_next_button(media_dialog, lang)
                if (
                    candidate is not None
                    and await candidate.is_visible()
                    and not await candidate.is_disabled()
                ):
                    next_btn = candidate
                    break
                await page.wait_for_timeout(self._POLL_INTERVAL_MS)

            if next_btn is None:
                return (
                    "Media editor confirmation button (Next/Done) did not become ready."
                )

            await self._click_with_fallback(next_btn)

            closed = False
            for _ in range(self._MEDIA_WAIT_POLLS):
                await page.wait_for_timeout(self._POLL_INTERVAL_MS)
                if await self._overlay_dialogs(page).count() <= initial_overlay_count:
                    closed = True
                    break
            if not closed:
                return "Media editor dialog did not close after confirming the image."

        attached = False
        for _ in range(self._MEDIA_WAIT_POLLS):
            if await self._has_attached_image(
                compose_scope, initial_compose_imgs, initial_blob_imgs
            ):
                attached = True
                break
            await page.wait_for_timeout(self._POLL_INTERVAL_MS)

        if not attached:
            if media_dialog_opened:
                return "Media editor closed, but image preview did not attach inside the post composer."
            return "Media editor did not open and image did not attach after selecting file."

        await page.wait_for_timeout(self._ATTACH_SETTLE_MS)
        return None

    async def _wait_for_composer_editor(self, page: Page, lang: str) -> bool:
        editor_loc = page.locator(_EDITOR_SELECTOR).first
        try:
            await editor_loc.wait_for(
                state="visible", timeout=self._EDITOR_WAIT_TIMEOUT_MS
            )
            return True
        except PlaywrightTimeoutError:
            pass

        # If /sharing/compose settled on the feed without auto-opening ShareBox,
        # click the locale-matched "Start a post" button in main and retry once.
        main = page.locator("main")
        for label in _START_POST_LABELS.get(lang, ()):
            trigger = main.get_by_role("button", name=label).first
            if await trigger.count() == 0:
                continue
            try:
                await self._dismiss_blocking_dialogs(page)
                await trigger.click(timeout=5000)
                await editor_loc.wait_for(
                    state="visible", timeout=self._EDITOR_WAIT_TIMEOUT_MS
                )
                return True
            except PlaywrightError:
                return False
        return False

    async def create_post(
        self,
        text: str,
        *,
        confirm_post: bool = False,
        image_path: str | None = None,
    ) -> dict[str, Any]:
        """Navigate to the post composer, optionally attach *image_path*, type *text*, and publish if confirmed."""
        normalized = normalize_message_text(text)
        char_count = len(normalized)
        has_image = image_path is not None

        await self._navigator._navigate_to_page(POST_COMPOSE_URL)
        page = self._session.page
        lang = await self._page_lang(page)

        if not await self._wait_for_composer_editor(page, lang):
            return post_action_result(
                page.url,
                "composer_unavailable",
                "LinkedIn post composer editor did not become visible.",
                posted=False,
                retry_safe=True,
                character_count=char_count,
                has_image=has_image,
            )

        await self._dismiss_blocking_dialogs(page)

        compose_scope = self._compose_scope(page)
        if await compose_scope.count() == 0 or not await compose_scope.is_visible():
            return post_action_result(
                page.url,
                "composer_unavailable",
                "LinkedIn post composer dialog was not visible.",
                posted=False,
                retry_safe=True,
                character_count=char_count,
                has_image=has_image,
            )

        editor = compose_scope.locator(_EDITOR_IN_DIALOG_SELECTOR).first
        if await editor.count() == 0:
            return post_action_result(
                page.url,
                "composer_unavailable",
                "LinkedIn post composer editor was not found inside the dialog.",
                posted=False,
                retry_safe=True,
                character_count=char_count,
                has_image=has_image,
            )

        post_btn = await self._find_post_button(compose_scope, lang)
        if post_btn is None:
            return post_action_result(
                page.url,
                "composer_unavailable",
                "LinkedIn Post button was not found in the composer.",
                posted=False,
                retry_safe=True,
                character_count=char_count,
                has_image=has_image,
            )

        media_btn: Locator | None = None
        if has_image:
            media_btn = await self._find_media_button(compose_scope, lang)
            if media_btn is None:
                return post_action_result(
                    page.url,
                    "composer_unavailable",
                    "LinkedIn Media upload button was not found in the composer.",
                    posted=False,
                    retry_safe=True,
                    character_count=char_count,
                    has_image=has_image,
                )

        # Refuse an occupied editor without mutating the user's existing draft.
        existing_draft = normalize_message_text(await editor.inner_text())
        if existing_draft:
            return post_action_result(
                page.url,
                "composer_occupied",
                "LinkedIn post composer already contains a draft; clear it before posting.",
                posted=False,
                retry_safe=True,
                character_count=char_count,
                has_image=has_image,
            )

        if not confirm_post:
            return post_action_result(
                page.url,
                "preview",
                "Post preview ready. Call again with confirm_post=True to publish.",
                posted=False,
                retry_safe=True,
                character_count=char_count,
                has_image=has_image,
            )

        # Attach media before typing text so long posts or hashtag/mention popups
        # cannot obstruct the Media button or interfere with the file chooser.
        if image_path is not None:
            assert media_btn is not None
            resolved_path = str(Path(image_path.strip()).expanduser().resolve())
            attach_error = await self._attach_image(
                page, compose_scope, media_btn, resolved_path, lang
            )
            if attach_error is not None:
                return post_action_result(
                    page.url,
                    "post_failed",
                    attach_error,
                    posted=False,
                    retry_safe=True,
                    character_count=char_count,
                    has_image=True,
                )

        await self._dismiss_blocking_dialogs(page)
        try:
            await editor.click(timeout=5000)
        except PlaywrightError:
            await self._dismiss_blocking_dialogs(page)
            await editor.focus()
            await editor.click(force=True)
        lines = normalized.split("\n")
        for idx, line in enumerate(lines):
            if line:
                await page.keyboard.insert_text(line)
            if idx < len(lines) - 1:
                await page.keyboard.press("Enter")

        # Read back the inserted text to confirm it matches the approved text
        # before clicking Post.
        actual_text = normalize_message_text(await editor.inner_text())
        if actual_text != normalized:
            return post_action_result(
                page.url,
                "post_failed",
                "Inserted post text did not match the approved text.",
                posted=False,
                retry_safe=True,
                character_count=char_count,
                has_image=has_image,
            )

        # Wait briefly for LinkedIn to enable Post after typing text / attaching media.
        post_enabled = False
        for _ in range(self._POST_ENABLE_POLLS):
            if not await post_btn.is_disabled():
                post_enabled = True
                break
            await page.wait_for_timeout(self._POLL_INTERVAL_MS)

        if not post_enabled:
            return post_action_result(
                page.url,
                "post_failed",
                "Post button remained disabled after entering post text.",
                posted=False,
                retry_safe=True,
                character_count=char_count,
                has_image=has_image,
            )

        if not await compose_scope.is_visible():
            return post_action_result(
                page.url,
                "composer_unavailable",
                "LinkedIn post composer closed unexpectedly before submission.",
                posted=False,
                retry_safe=True,
                character_count=char_count,
                has_image=has_image,
            )

        publish_responses: list[str] = []

        def _record_publish_response(resp: Response) -> None:
            url_path = urlsplit(resp.url).path
            lower = url_path.lower()
            if resp.status >= 400 or any(
                token in lower
                for token in (
                    "upload",
                    "media",
                    "share",
                    "post",
                    "ugc",
                    "rsc-action",
                )
            ):
                if len(publish_responses) < 10:
                    publish_responses.append(
                        f"{resp.status} {resp.request.method} {url_path[:80]}"
                    )

        # From the moment submission is attempted, any browser disconnect or
        # post-click error must return outcome_unknown with retry_safe=False so
        # callers do not retry and double-publish.
        last_url = page.url
        click_mode = "playwright_click"
        page.on("response", _record_publish_response)
        try:
            click_mode = await self._click_with_fallback(post_btn)
            publish_polls = (
                self._PUBLISH_IMAGE_POLLS if has_image else self._PUBLISH_TEXT_POLLS
            )
            for _ in range(publish_polls):
                await page.wait_for_timeout(self._PUBLISH_POLL_INTERVAL_MS)
                last_url = page.url
                if "/sharing/compose" not in last_url:
                    return post_action_result(
                        last_url,
                        "posted",
                        "Post published successfully.",
                        posted=True,
                        retry_safe=False,
                        character_count=char_count,
                        has_image=has_image,
                    )
                if (
                    await compose_scope.count() == 0
                    or not await compose_scope.is_visible()
                ):
                    return post_action_result(
                        last_url,
                        "posted",
                        "Post published successfully.",
                        posted=True,
                        retry_safe=False,
                        character_count=char_count,
                        has_image=has_image,
                    )
        except Exception as exc:
            return post_action_result(
                last_url,
                "outcome_unknown",
                (
                    "Post submission was attempted, but observing the result failed "
                    f"({type(exc).__name__}). Check LinkedIn before retrying."
                ),
                posted=False,
                retry_safe=False,
                character_count=char_count,
                has_image=has_image,
            )
        finally:
            try:
                page.remove_listener("response", _record_publish_response)
            except Exception:
                pass

        diag_parts: list[str] = [f"click={click_mode}"]
        try:
            if await post_btn.count() > 0:
                diag_parts.append(f"post_disabled={await post_btn.is_disabled()}")
            overlays = self._overlay_dialogs(page)
            overlay_count = await overlays.count()
            if overlay_count > 0:
                overlay_txt = re.sub(
                    r"\s+", " ", (await overlays.last.inner_text()).strip()
                )[:120]
                diag_parts.append(f"overlays={overlay_count}({overlay_txt!r})")
            alerts = page.locator('[role="alert"]')
            alert_count = await alerts.count()
            if alert_count > 0:
                alert_texts = []
                for i in range(min(alert_count, 3)):
                    t = re.sub(r"\s+", " ", (await alerts.nth(i).inner_text()).strip())
                    if t:
                        alert_texts.append(t[:120])
                if alert_texts:
                    diag_parts.append(f"alerts={alert_texts!r}")
        except PlaywrightError:
            pass
        if publish_responses:
            diag_parts.append(f"responses={publish_responses!r}")

        diag = "; ".join(diag_parts)
        return post_action_result(
            last_url,
            "outcome_unknown",
            (
                "Post button was clicked, but the compose dialog stayed open. "
                f"Check LinkedIn before retrying. ({diag})"
            ),
            posted=False,
            retry_safe=False,
            character_count=char_count,
            has_image=has_image,
        )
