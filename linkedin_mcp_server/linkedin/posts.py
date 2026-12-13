"""Content-search workflow behind the LinkedIn "Posts" tab."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import json

from patchright.async_api import TimeoutError as PlaywrightTimeoutError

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
_EDITOR_SELECTOR = (
    'dialog[open] [role="textbox"][contenteditable="true"], '
    '.share-creation-state [role="textbox"][contenteditable="true"], '
    '[data-testid="ui-core-tiptap-text-editor-wrapper"] [role="textbox"]'
)
_POST_BUTTON_SELECTOR = (
    'dialog[open] button:has-text("Post"), '
    'dialog[open] button:has-text("Publicar"), '
    "button.share-actions__primary-action"
)
_MEDIA_BUTTON_SELECTOR = (
    'dialog[open] button[aria-label="Media"], '
    'dialog[open] button[aria-label="Mídia"]'
)
_MEDIA_NEXT_SELECTOR = (
    'dialog[open] button:has-text("Next"), '
    'dialog[open] button:has-text("Done"), '
    'dialog[open] button:has-text("Avançar"), '
    'dialog[open] button:has-text("Concluir")'
)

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

    def __init__(self, session: PageSession, navigator: PageNavigator):
        self._session = session
        self._navigator = navigator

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

        editor = page.locator(_EDITOR_SELECTOR).first
        try:
            await editor.wait_for(state="visible", timeout=10000)
        except PlaywrightTimeoutError:
            return post_action_result(
                page.url,
                "composer_unavailable",
                "LinkedIn post composer editor did not become visible.",
                posted=False,
                retry_safe=True,
                character_count=char_count,
                has_image=has_image,
            )

        post_btn = page.locator(_POST_BUTTON_SELECTOR).last
        if await post_btn.count() == 0:
            return post_action_result(
                page.url,
                "composer_unavailable",
                "LinkedIn Post button was not found in the composer.",
                posted=False,
                retry_safe=True,
                character_count=char_count,
                has_image=has_image,
            )

        media_btn = page.locator(_MEDIA_BUTTON_SELECTOR).first
        if has_image and await media_btn.count() == 0:
            return post_action_result(
                page.url,
                "composer_unavailable",
                "LinkedIn Media upload button was not found in the composer.",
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

        await editor.click()
        lines = normalized.split("\n")
        for idx, line in enumerate(lines):
            if line:
                await page.keyboard.insert_text(line)
            if idx < len(lines) - 1:
                await page.keyboard.press("Enter")

        if image_path is not None:
            resolved_path = str(Path(image_path.strip()).expanduser().resolve())
            initial_imgs = await page.locator("dialog[open] img").count()
            async with page.expect_file_chooser(timeout=10000) as fc_info:
                await media_btn.click()
            file_chooser = await fc_info.value
            await file_chooser.set_files(resolved_path)

            # LinkedIn opens a secondary Media Editor dialog with a "Next"/"Done"
            # button; we must click it so the media attaches to the compose dialog
            # before clicking Post.
            next_btn = page.locator(_MEDIA_NEXT_SELECTOR).last
            try:
                await next_btn.wait_for(state="visible", timeout=10000)
                for _ in range(20):
                    if not await next_btn.is_disabled():
                        break
                    await page.wait_for_timeout(250)
                await next_btn.click()
                # Wait for the secondary media dialog to close and attach to compose.
                for _ in range(20):
                    await page.wait_for_timeout(300)
                    if await page.locator("dialog[open]").count() <= 1:
                        break
                await page.wait_for_timeout(1000)
            except PlaywrightTimeoutError:
                pass

            if await page.locator("dialog[open] img").count() <= initial_imgs:
                return post_action_result(
                    page.url,
                    "post_failed",
                    "Image upload did not attach to the post composer.",
                    posted=False,
                    retry_safe=True,
                    character_count=char_count,
                    has_image=True,
                )

        await page.wait_for_timeout(300)
        if await post_btn.is_disabled():
            return post_action_result(
                page.url,
                "post_failed",
                "Post button remained disabled after entering post text.",
                posted=False,
                retry_safe=True,
                character_count=char_count,
                has_image=has_image,
            )

        # A long post with an image preview can push the footer button past the
        # 720px viewport edge inside the fixed dialog, so dispatch the DOM click
        # directly instead of relying on viewport hit-testing.
        await post_btn.evaluate("el => el.click()")

        # Wait for LinkedIn to close the compose dialog or navigate away.
        try:
            await page.locator("dialog[open]").first.wait_for(
                state="hidden", timeout=10000
            )
            return post_action_result(
                page.url,
                "posted",
                "Post published successfully.",
                posted=True,
                retry_safe=False,
                character_count=char_count,
                has_image=has_image,
            )
        except PlaywrightTimeoutError:
            if "/sharing/compose" not in page.url:
                return post_action_result(
                    page.url,
                    "posted",
                    "Post published successfully.",
                    posted=True,
                    retry_safe=False,
                    character_count=char_count,
                    has_image=has_image,
                )
            return post_action_result(
                page.url,
                "outcome_unknown",
                (
                    "Post button was clicked, but the compose dialog stayed open. "
                    "Check LinkedIn before retrying."
                ),
                posted=False,
                retry_safe=False,
                character_count=char_count,
                has_image=has_image,
            )
