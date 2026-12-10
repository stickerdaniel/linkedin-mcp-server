"""Content-search workflow behind the LinkedIn "Posts" tab."""

from __future__ import annotations

import re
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
    comment_action_result,
    normalize_message_text,
)
from linkedin_mcp_server.linkedin.link_metadata import Reference
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.search_urls import (
    CONTENT_SORT_BY_MAP,
    build_content_search_url,
)
from linkedin_mcp_server.linkedin.session import PageSession

_POST_URN_RE = re.compile(r"^urn:li:(activity|share|ugcPost):\d+$")
_COMMENT_TRIGGER_SELECTOR = (
    'button[aria-label="Comment"], '
    'button[aria-label="Comentar"], '
    'button:has-text("Comment")'
)
_COMMENT_EDITOR_SELECTOR = (
    '[role="textbox"][contenteditable="true"][aria-label*="comment" i], '
    '[role="textbox"][contenteditable="true"][aria-label*="coment" i], '
    '.comments-comment-box [role="textbox"][contenteditable="true"], '
    'main [role="textbox"][contenteditable="true"]'
)
_COMMENT_SUBMIT_SELECTOR = (
    'button:text-is("Comment"), '
    'button:text-is("Comentar"), '
    "button.comments-comment-box__submit-button"
)


def normalize_post_url(post_url: str) -> str:
    """Normalize a LinkedIn post URL, relative path, or URN to a canonical URL."""
    raw = post_url.strip()
    if not raw:
        raise ValueError("post_url must not be empty.")
    if _POST_URN_RE.match(raw):
        return f"https://www.linkedin.com/feed/update/{raw}/"
    if raw.startswith("/feed/update/") or raw.startswith("/posts/"):
        return f"https://www.linkedin.com{raw}"
    parsed = urlsplit(raw)
    if parsed.scheme in {"http", "https"} and parsed.netloc in {
        "linkedin.com",
        "www.linkedin.com",
    }:
        if parsed.path.startswith("/feed/update/") or parsed.path.startswith("/posts/"):
            return f"https://www.linkedin.com{parsed.path}"
    raise ValueError(
        "post_url must be a LinkedIn post URL (/feed/update/... or /posts/...) or post URN."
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
    """Compose comments on LinkedIn posts."""

    def __init__(self, session: PageSession, navigator: PageNavigator):
        self._session = session
        self._navigator = navigator

    async def comment_on_post(
        self, post_url: str, text: str, *, confirm_comment: bool = False
    ) -> dict[str, Any]:
        """Navigate to *post_url*, type *text* in the comment box, and submit if confirmed."""
        canonical_url = normalize_post_url(post_url)
        normalized = normalize_message_text(text)
        char_count = len(normalized)

        await self._navigator._navigate_to_page(canonical_url)
        page = self._session.page

        editor = page.locator(_COMMENT_EDITOR_SELECTOR).first
        if await editor.count() == 0 or not await editor.is_visible():
            trigger = page.locator(_COMMENT_TRIGGER_SELECTOR).first
            if await trigger.count() > 0:
                await trigger.click()

        try:
            await editor.wait_for(state="visible", timeout=10000)
        except PlaywrightTimeoutError:
            return comment_action_result(
                page.url,
                "composer_unavailable",
                "LinkedIn comment editor did not become visible on this post.",
                commented=False,
                retry_safe=True,
                character_count=char_count,
            )

        if not confirm_comment:
            return comment_action_result(
                page.url,
                "preview",
                "Comment preview ready. Call again with confirm_comment=True to submit.",
                commented=False,
                retry_safe=True,
                character_count=char_count,
            )

        await editor.click()
        lines = normalized.split("\n")
        for idx, line in enumerate(lines):
            if line:
                await page.keyboard.insert_text(line)
            if idx < len(lines) - 1:
                await page.keyboard.press("Enter")

        await page.wait_for_timeout(300)
        submit_btn = page.locator(_COMMENT_SUBMIT_SELECTOR).last
        try:
            await submit_btn.wait_for(state="visible", timeout=5000)
        except PlaywrightTimeoutError:
            return comment_action_result(
                page.url,
                "comment_failed",
                "LinkedIn comment submit button did not appear.",
                commented=False,
                retry_safe=True,
                character_count=char_count,
            )

        if await submit_btn.is_disabled():
            return comment_action_result(
                page.url,
                "comment_failed",
                "Comment submit button remained disabled after entering text.",
                commented=False,
                retry_safe=True,
                character_count=char_count,
            )

        await submit_btn.click()

        # LinkedIn clears the comment editor once the comment is submitted.
        for _ in range(20):
            await page.wait_for_timeout(500)
            current = (await editor.inner_text()).strip()
            if not current:
                return comment_action_result(
                    page.url,
                    "commented",
                    "Comment submitted successfully.",
                    commented=True,
                    retry_safe=False,
                    character_count=char_count,
                )

        return comment_action_result(
            page.url,
            "outcome_unknown",
            (
                "Comment button was clicked, but the editor did not clear. "
                "Check LinkedIn before retrying."
            ),
            commented=False,
            retry_safe=False,
            character_count=char_count,
        )
