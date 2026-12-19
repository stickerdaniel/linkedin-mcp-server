"""Workflows for content search and personal post activity."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit

import json

from linkedin_mcp_server.config.schema import DEFAULT_TOOL_TIMEOUT_SECONDS
from linkedin_mcp_server.linkedin.capture import (
    CaptureMode,
    CapturePlan,
    SectionCapture,
    deep_scroll_budget,
)
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
    ExtractedSection,
    FilterValidationError,
    validate_date_range,
)
from linkedin_mcp_server.linkedin.feed_payload import (
    filter_post_references,
    post_reference_stats,
)
from linkedin_mcp_server.linkedin.identifiers import (
    normalize_person_identifier,
    person_profile_url,
)
from linkedin_mcp_server.linkedin.search_urls import build_content_search_url
from linkedin_mcp_server.linkedin.session import PageSession

# A requested search page is a scroll budget, since content search has no
# per-page URL.
_CONTENT_SCROLLS_PER_REQUESTED_PAGE = 5
ACTIVITY_TYPE_SEGMENTS: dict[str, str] = {
    "all": "all",
    "posts": "shares",
    "comments": "comments",
    "reactions": "reactions",
}


def _retains_facet(values: list[str], requested: str) -> bool:
    try:
        return len(values) == 1 and json.loads(values[0]) == json.loads(requested)
    except ValueError:
        return False


def _post_result(
    url: str, section_name: str, extracted: ExtractedSection, until: str | None
) -> dict[str, Any]:
    sections: dict[str, str] = {}
    result: dict[str, Any] = {"url": url, "sections": sections}
    if extracted.text == RATE_LIMITED_SECTION_TEXT:
        result["section_errors"] = {
            section_name: {
                "error_type": "rate_limit",
                "error_message": extracted.text,
            }
        }
        return result

    references = []
    if extracted.text:
        sections[section_name] = extracted.text
        references = filter_post_references(extracted.references, until)
        if references:
            result["references"] = {section_name: references}
    if extracted.error:
        result["section_errors"] = {section_name: extracted.error}

    metadata = extracted.metadata
    if (
        metadata is not None
        and not metadata.get("throttled")
        and (
            not extracted.error
            or extracted.error.get("error_type") == "filters_dropped"
        )
    ):
        result["pagination"] = {
            "scrolls_done": metadata.get("scrolls_done"),
            "posts_found": metadata.get("posts_found"),
            "oldest_date": metadata.get("oldest_date"),
            "newest_date": metadata.get("newest_date"),
            "reason": metadata.get("reason"),
        }
        if len(references) != len(extracted.references):
            result["pagination"].update(post_reference_stats(references))
    return result


class PostSearch:
    """Read LinkedIn post search results and personal activity."""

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
        from_member: str | list[str] | None = None,
        since_date: str | None = None,
        until_date: str | None = None,
        max_posts: int | None = None,
        tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Read content search results with optional date and author filters."""
        since, until = validate_date_range(since_date, until_date)
        url = build_content_search_url(
            keywords,
            date_posted=date_posted,
            content_type=content_type,
            sort_by=sort_by,
            from_member=from_member,
        )
        extracted = await self._capture.capture(
            url,
            section_name="search_results",
            plan=CapturePlan(
                CaptureMode.SEARCH_RESULTS
                | CaptureMode.POST_PERMALINKS
                | CaptureMode.DEEP_SCROLL,
                max_scrolls=max(1, max_pages) * _CONTENT_SCROLLS_PER_REQUESTED_PAGE,
                permalink_cap=(
                    200 if since or max_posts else min(200, max(50, max_pages * 15))
                ),
                include_published_at=True,
                max_posts=max_posts,
                since_date=since,
                until_date=until,
                stop_on_since_date=bool(sort_by and sort_by.strip() == "date"),
                deadline=self._session.monotonic() + deep_scroll_budget(tool_timeout),
            ),
        )

        result = _post_result(url, "search_results", extracted, until)
        if "section_errors" not in result and not (extracted.metadata or {}).get(
            "throttled"
        ):
            requested = parse_qs(urlsplit(url).query)
            facets = [key for key in ("sortBy", "fromMember") if key in requested]
            if facets:
                landed = parse_qs(
                    urlsplit(self._session.page.url).query, keep_blank_values=True
                )
                dropped = [
                    key
                    for key in facets
                    if not _retains_facet(landed.get(key, []), requested[key][0])
                ]
                if dropped:
                    result["section_errors"] = {
                        "search_results": {
                            "error_type": "filters_dropped",
                            "error_message": (
                                "LinkedIn did not retain the requested "
                                f"{', '.join(dropped)} filter values."
                            ),
                        }
                    }
        return result

    async def get_person_posts(
        self,
        username: str,
        activity_type: str = "all",
        max_posts: int | None = None,
        max_scrolls: int | None = None,
        since_date: str | None = None,
        until_date: str | None = None,
        tool_timeout: float = DEFAULT_TOOL_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        """Read one recent activity tab directly."""
        username = normalize_person_identifier(username)
        segment = ACTIVITY_TYPE_SEGMENTS.get(activity_type.strip().lower())
        if segment is None:
            raise FilterValidationError(
                f"Invalid activity_type {activity_type!r}. "
                f"Choose one of {', '.join(ACTIVITY_TYPE_SEGMENTS)}."
            )
        since, until = validate_date_range(since_date, until_date)
        url = person_profile_url(username, f"/recent-activity/{segment}/")
        effective_scrolls = (
            max_scrolls
            if max_scrolls is not None
            else (30 if (since or (max_posts and max_posts > 30)) else 15)
        )
        permalink_cap = (
            200 if max_posts or since or (max_scrolls and max_scrolls > 15) else 50
        )
        extracted = await self._capture.capture(
            url,
            section_name="posts",
            plan=CapturePlan(
                CaptureMode.ACTIVITY
                | CaptureMode.POST_PERMALINKS
                | CaptureMode.DEEP_SCROLL,
                max_scrolls=effective_scrolls,
                permalink_cap=permalink_cap,
                include_published_at=True,
                max_posts=max_posts,
                since_date=since,
                until_date=until,
                stop_on_since_date=segment == "shares",
                deadline=self._session.monotonic() + deep_scroll_budget(tool_timeout),
            ),
        )
        return _post_result(url, "posts", extracted, until)
