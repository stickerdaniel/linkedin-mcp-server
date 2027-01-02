"""Tests for the post content-search owner."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlencode, urlparse
from unittest.mock import ANY, AsyncMock, call, patch

import json

import pytest

from linkedin_mcp_server.core.exceptions import InvalidReferenceError
from linkedin_mcp_server.linkedin import posts as posts_module
from linkedin_mcp_server.linkedin.capture import (
    CaptureMode,
    CapturePlan,
    SectionCapture,
)
from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
    ExtractedSection,
    FilterValidationError,
    rate_limited_section_error,
)
from linkedin_mcp_server.linkedin.link_metadata import Reference
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.posts import PostSearch
from linkedin_mcp_server.linkedin.session import PageSession


def _search(page) -> PostSearch:
    """Wire the post-search owner the way the facade does."""
    session = PageSession(page)
    navigator = PageNavigator(session)
    return PostSearch(
        session, SectionCapture(session, navigator, PageContentReader(session))
    )


@pytest.mark.parametrize("method", ["search_posts", "get_person_posts"])
@pytest.mark.parametrize(
    ("tool_timeout", "expected_deadline"),
    [(180.0, 190.0), (300.0, 190.0), (20.0, 117.0)],
)
async def test_post_reads_cap_the_capture_deadline(
    mock_page, method, tool_timeout, expected_deadline
):
    search = _search(mock_page)
    with (
        patch.object(PageSession, "monotonic", return_value=100.0),
        patch.object(
            search._capture, "capture", return_value=extracted("Posts")
        ) as capture,
    ):
        await getattr(search, method)("alice", tool_timeout=tool_timeout)

    capture.assert_awaited_once()
    capture_call = capture.await_args
    assert capture_call is not None
    assert capture_call.kwargs["plan"].deadline == expected_deadline


def extracted(
    text: str,
    references: list[Reference] | None = None,
    error: dict | None = None,
    metadata: dict[str, Any] | None = None,
) -> ExtractedSection:
    """Create an ExtractedSection for tests."""
    return ExtractedSection(
        text=text, references=references or [], error=error, metadata=metadata
    )


_PAGINATION = {
    "scrolls_done": 7,
    "posts_found": 40,
    "oldest_date": "2024-01-01",
    "newest_date": "2025-02-01",
    "reason": "max_posts",
}


@pytest.fixture
def dated_references() -> tuple[list[Reference], list[Reference]]:
    newer: Reference = {
        "kind": "feed_post",
        "url": "/posts/new",
        "published_at": "2025-02-01T00:00:00Z",
    }
    kept: list[Reference] = [
        {
            "kind": "feed_post",
            "url": "/posts/within-range",
            "published_at": "2024-01-31T23:59:59Z",
        },
        {"kind": "feed_post", "url": "/posts/undated"},
        {"kind": "person", "url": "/in/someone/"},
    ]
    return [newer, *kept], kept


class TestSearchPosts:
    @pytest.mark.parametrize(
        ("sort_by", "token"),
        [
            ("date", "date_posted"),
            ("relevance", "relevance"),
        ],
    )
    async def test_requested_sort_reaches_capture_and_survives_settled_url(
        self, mock_page, sort_by, token
    ):
        search = _search(mock_page)
        reference: Reference = {
            "kind": "feed_post",
            "url": "/feed/update/urn:li:activity:123/",
        }

        async def capture(url, **kwargs):
            mock_page.url = url
            return extracted("Need an SRE", [reference])

        with patch.object(search._capture, "capture", side_effect=capture) as read:
            result = await search.search_posts("SRE", sort_by=sort_by)

        assert parse_qs(urlparse(read.call_args.args[0]).query)["sortBy"] == [
            f'["{token}"]'
        ]
        assert result["sections"] == {"search_results": "Need an SRE"}
        assert result["references"] == {"search_results": [reference]}
        assert "section_errors" not in result

    async def test_semantically_equivalent_settled_sort_is_retained(self, mock_page):
        search = _search(mock_page)

        async def capture(url, **kwargs):
            mock_page.url = (
                "https://www.linkedin.com/search/results/content/"
                "?origin=FACETED_SEARCH&sortBy=%5B%20%22date_posted%22%20%5D&keywords=SRE"
            )
            return extracted("Need an SRE")

        with patch.object(search._capture, "capture", side_effect=capture):
            result = await search.search_posts("SRE", sort_by=" date ")

        assert result["sections"] == {"search_results": "Need an SRE"}
        assert "section_errors" not in result

    @pytest.mark.parametrize("retained", [True, False])
    async def test_an_empty_success_still_reports_whether_requested_sort_was_kept(
        self, mock_page, retained
    ):
        search = _search(mock_page)

        async def capture(url, **kwargs):
            mock_page.url = (
                url
                if retained
                else "https://www.linkedin.com/search/results/content/?keywords=SRE"
            )
            return extracted("")

        with patch.object(search._capture, "capture", side_effect=capture):
            result = await search.search_posts("SRE", sort_by="date")

        assert result["sections"] == {}
        assert "references" not in result
        if retained:
            assert "section_errors" not in result
        else:
            assert (
                result["section_errors"]["search_results"]["error_type"]
                == "filters_dropped"
            )

    @pytest.mark.parametrize(
        "settled_query",
        [
            "keywords=SRE",
            "sortBy=%5B%22relevance%22%5D",
            "sortBy=date_posted",
            "sortBy=%5B%22date_posted%22%2C%22relevance%22%5D",
            "sortBy=%5B%22date_posted%22%5D&sortBy=%5B%22relevance%22%5D",
            "sortBy=%5B%22date_posted%22%5D&sortBy=%5B%22date_posted%22%5D",
            "sortBy=",
            "sortBy=%5B",
        ],
        ids=[
            "missing",
            "changed",
            "not-json",
            "two-values",
            "repeated",
            "repeated-same",
            "empty",
            "malformed",
        ],
    )
    async def test_a_dropped_or_invalid_settled_sort_warns_without_losing_results(
        self, mock_page, settled_query
    ):
        search = _search(mock_page)
        reference: Reference = {"kind": "feed_post", "url": "/posts/sre-mission"}

        async def capture(url, **kwargs):
            mock_page.url = (
                f"https://www.linkedin.com/search/results/content/?{settled_query}"
            )
            return extracted("Need an SRE", [reference])

        with patch.object(search._capture, "capture", side_effect=capture):
            result = await search.search_posts("SRE", sort_by="date")

        assert result["sections"] == {"search_results": "Need an SRE"}
        assert result["references"] == {"search_results": [reference]}
        warning = result["section_errors"]["search_results"]
        assert warning["error_type"] == "filters_dropped"
        assert "sort" in warning["error_message"].lower()
        assert parse_qs(urlparse(result["url"]).query)["sortBy"] == ['["date_posted"]']

    @pytest.mark.parametrize("sort_by", [None, "", " \t\n"])
    async def test_an_unrequested_sort_does_not_warn_about_the_current_page(
        self, mock_page, sort_by
    ):
        search = _search(mock_page)
        with patch.object(
            search._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("post"),
        ):
            result = await search.search_posts("python", sort_by=sort_by)

        assert "sortBy" not in parse_qs(urlparse(result["url"]).query)
        assert "section_errors" not in result

    @pytest.mark.parametrize("sort_by", [None, "", " \t\n"])
    async def test_omitted_sort_keeps_partial_results_and_reports_failure(
        self, mock_page, sort_by
    ):
        search = _search(mock_page)
        reference: Reference = {"kind": "person", "url": "/in/someone/"}
        with patch.object(
            search._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted(
                "Partial text",
                [reference],
                {"error_type": "navigation_error", "error_message": "Interrupted"},
            ),
        ):
            result = await search.search_posts("SRE", sort_by=sort_by)

        assert result["sections"] == {"search_results": "Partial text"}
        assert result["references"] == {"search_results": [reference]}
        assert result["section_errors"] == {
            "search_results": {
                "error_type": "navigation_error",
                "error_message": "Interrupted",
            }
        }

    async def test_invalid_sort_is_refused_before_any_browser_read(self, mock_page):
        search = _search(mock_page)
        with patch.object(search._capture, "capture", new_callable=AsyncMock) as read:
            with pytest.raises(ValueError, match="Invalid sort_by"):
                await search.search_posts("python", sort_by="latest")

        read.assert_not_awaited()
        mock_page.goto.assert_not_awaited()

    @pytest.mark.parametrize(
        ("kwargs", "message"),
        [
            ({"from_member": ["ACoAvalid", "someone"]}, "from_member"),
            ({"since_date": "2024-1-01"}, "since_date"),
            ({"since_date": "2025-01-01", "until_date": "2024-01-01"}, "until_date"),
        ],
    )
    async def test_invalid_member_or_date_is_refused_before_capture(
        self, mock_page, kwargs, message
    ):
        search = _search(mock_page)
        with patch.object(search._capture, "capture", new_callable=AsyncMock) as read:
            with pytest.raises(FilterValidationError, match=message):
                await search.search_posts("python", **kwargs)

        read.assert_not_awaited()
        mock_page.goto.assert_not_awaited()

    @pytest.mark.parametrize(
        ("settled_query", "dropped"),
        [
            (
                {"sortBy": '["date_posted"]', "fromMember": '[ "ACoAone", "ACoAtwo" ]'},
                (),
            ),
            ({"sortBy": '["date_posted"]'}, ("fromMember",)),
            (
                {"sortBy": '["date_posted"]', "fromMember": '["ACoAone"]'},
                ("fromMember",),
            ),
            ({"fromMember": '["ACoAone","ACoAtwo"]'}, ("sortBy",)),
            ({}, ("sortBy", "fromMember")),
        ],
    )
    async def test_checks_both_facets_and_keeps_results_and_pagination(
        self, mock_page, settled_query, dropped
    ):
        search = _search(mock_page)

        async def capture(url, **kwargs):
            mock_page.url = (
                "https://www.linkedin.com/search/results/content/?"
                + urlencode(settled_query)
            )
            return extracted("post", metadata={**_PAGINATION, "throttled": False})

        with patch.object(search._capture, "capture", side_effect=capture):
            result = await search.search_posts(
                "python",
                sort_by="date",
                from_member=["urn:li:fsd_profile:ACoAone", "ACoAtwo"],
            )

        values = parse_qs(urlparse(result["url"]).query)
        assert json.loads(values["fromMember"][0]) == ["ACoAone", "ACoAtwo"]
        assert result["sections"] == {"search_results": "post"}
        assert result["pagination"] == _PAGINATION
        if dropped:
            error = result["section_errors"]["search_results"]
            assert error["error_type"] == "filters_dropped"
            assert all(key in error["error_message"] for key in dropped)
        else:
            assert "section_errors" not in result

    async def test_dated_search_passes_capture_limits_and_filters_newer_references(
        self, mock_page, dated_references
    ):
        search = _search(mock_page)
        references, kept = dated_references
        with (
            patch.object(PageSession, "monotonic", return_value=100.0),
            patch.object(
                search._capture,
                "capture",
                return_value=extracted("raw posts", references),
            ) as read,
        ):
            result = await search.search_posts(
                "python",
                max_pages=9,
                max_posts=40,
                since_date=" 2024-01-01 ",
                until_date="2024-01-31",
                tool_timeout=40.0,
            )

        read.assert_awaited_once_with(
            result["url"],
            section_name="search_results",
            plan=CapturePlan(
                CaptureMode.SEARCH_RESULTS
                | CaptureMode.POST_PERMALINKS
                | CaptureMode.DEEP_SCROLL,
                max_scrolls=45,
                permalink_cap=200,
                include_published_at=True,
                max_posts=40,
                since_date="2024-01-01",
                until_date="2024-01-31",
                deadline=134.0,
            ),
        )
        assert result["sections"] == {"search_results": "raw posts"}
        assert result["references"] == {"search_results": kept}
        assert "pagination" not in result

    @pytest.mark.parametrize(
        ("text", "error"),
        [
            ("", {"error_type": "authentication_required", "error_message": "Sign in"}),
            ("", {"error_type": "navigation_error", "error_message": "Timeout"}),
            ("", {"error_type": "rate_limit", "error_message": "Throttled"}),
            (
                "Partial results",
                {"error_type": "navigation_error", "error_message": "Interrupted"},
            ),
            (RATE_LIMITED_SECTION_TEXT, None),
        ],
    )
    async def test_sort_warning_never_masks_an_existing_capture_failure(
        self, mock_page, text, error
    ):
        search = _search(mock_page)
        with patch.object(
            search._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted(text, error=error, metadata=_PAGINATION),
        ):
            result = await search.search_posts("python", sort_by="date")

        expected_error = error or {
            "error_type": "rate_limit",
            "error_message": RATE_LIMITED_SECTION_TEXT,
        }
        assert result["section_errors"] == {"search_results": expected_error}
        assert result["sections"] == (
            {"search_results": text}
            if text and text != RATE_LIMITED_SECTION_TEXT
            else {}
        )
        assert "pagination" not in result

    async def test_throttled_scroll_omits_pagination_and_keeps_partial_results(
        self, mock_page
    ):
        search = _search(mock_page)
        with patch.object(
            search._capture,
            "capture",
            return_value=extracted(
                "partial posts", metadata={**_PAGINATION, "throttled": True}
            ),
        ):
            result = await search.search_posts("python", from_member="ACoAone")

        assert result["sections"] == {"search_results": "partial posts"}
        assert "pagination" not in result
        assert "section_errors" not in result

    async def test_the_results_page_is_returned_under_the_content_search_url(
        self, mock_page
    ):
        search = _search(mock_page)
        with patch.object(
            search._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("We're hiring a Unity dev"),
        ) as mock_extract:
            result = await search.search_posts("Buscamos Unity")

        assert "/search/results/content/" in result["url"]
        assert "origin=FACETED_SEARCH" in result["url"]
        assert result["sections"]["search_results"] == "We're hiring a Unity dev"
        # max_pages default (3) -> 15 scrolls
        assert mock_extract.await_args_list == [
            call(
                result["url"],
                section_name="search_results",
                plan=CapturePlan(
                    CaptureMode.SEARCH_RESULTS
                    | CaptureMode.POST_PERMALINKS
                    | CaptureMode.DEEP_SCROLL,
                    max_scrolls=15,
                    permalink_cap=50,
                    include_published_at=True,
                    deadline=ANY,
                ),
            )
        ]

    async def test_the_recency_filter_reaches_the_url(self, mock_page):
        search = _search(mock_page)
        with patch.object(
            search._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("post"),
        ) as mock_extract:
            result = await search.search_posts("Buscamos Unity", "past-week")

        assert "datePosted=%5B%22past-week%22%5D" in result["url"]
        assert mock_extract.call_args.args[0] == result["url"]

    async def test_the_content_type_filter_reaches_the_url(self, mock_page):
        search = _search(mock_page)
        with patch.object(
            search._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("post"),
        ) as mock_extract:
            result = await search.search_posts("robotics", content_type="documents")

        assert "contentType=%5B%22documents%22%5D" in result["url"]
        assert mock_extract.call_args.args[0] == result["url"]

    async def test_max_pages_scales_scroll_and_permalink_caps(self, mock_page):
        search = _search(mock_page)
        with patch.object(
            search._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("post"),
        ) as mock_extract:
            await search.search_posts("python", max_pages=6)

        assert mock_extract.await_args_list == [
            call(
                ANY,
                section_name="search_results",
                plan=CapturePlan(
                    CaptureMode.SEARCH_RESULTS
                    | CaptureMode.POST_PERMALINKS
                    | CaptureMode.DEEP_SCROLL,
                    max_scrolls=30,
                    permalink_cap=90,
                    include_published_at=True,
                    deadline=ANY,
                ),
            )
        ]

    @pytest.mark.parametrize("max_pages", [0, -3])
    async def test_a_nonpositive_max_pages_still_scrolls_one_page_worth(
        self, mock_page, max_pages
    ):
        """The ``max(1, ...)`` floor, which is what keeps a zero readable.

        Without it the tool answers a ``max_pages`` of 0 with no scrolling at
        all and a negative one with a negative budget, and both come back as
        an empty results page rather than as a refused argument.
        """
        search = _search(mock_page)
        with patch.object(
            search._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("post"),
        ) as mock_extract:
            await search.search_posts("python", max_pages=max_pages)

        assert mock_extract.await_args_list == [
            call(
                ANY,
                section_name="search_results",
                plan=CapturePlan(
                    CaptureMode.SEARCH_RESULTS
                    | CaptureMode.POST_PERMALINKS
                    | CaptureMode.DEEP_SCROLL,
                    max_scrolls=5,
                    permalink_cap=50,
                    include_published_at=True,
                    deadline=ANY,
                ),
            )
        ]

    async def test_an_invalid_recency_filter_is_refused_before_the_page_is_read(
        self, mock_page
    ):
        """The URL is built first, so LinkedIn never sees the query at all.

        LinkedIn ignores a filter it does not recognise and answers with
        unfiltered results, which look filtered to whoever asked. Building
        after the capture would still raise, so the assertions that nothing
        was read are what hold the ordering.
        """
        search = _search(mock_page)
        with patch.object(
            search._capture, "capture", new_callable=AsyncMock
        ) as mock_extract:
            with pytest.raises(ValueError, match="Invalid date_posted"):
                await search.search_posts("python", date_posted="last-year")

        mock_extract.assert_not_awaited()
        mock_page.goto.assert_not_awaited()

    async def test_an_empty_result_omits_the_optional_keys(self, mock_page):
        search = _search(mock_page)
        with patch.object(
            search._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted(""),
        ) as mock_extract:
            result = await search.search_posts("nothing matches this query")

        assert result == {
            "url": mock_extract.call_args.args[0],
            "sections": {},
        }

    async def test_references_are_reported_under_the_section_name(self, mock_page):
        reference: Reference = {"kind": "person", "url": "/in/someone/"}
        search = _search(mock_page)
        with patch.object(
            search._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("post text", [reference]),
        ):
            result = await search.search_posts("python")

        assert result["references"] == {"search_results": [reference]}
        assert "section_errors" not in result

    async def test_a_rate_limited_page_is_an_error_rather_than_content(self, mock_page):
        search = _search(mock_page)
        with patch.object(
            search._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted(RATE_LIMITED_SECTION_TEXT),
        ):
            result = await search.search_posts("python")

        # The sentinel is checked before the text is accepted, or the banner
        # itself would be handed back as the results page.
        assert result["sections"] == {}
        assert "references" not in result
        assert result["section_errors"] == {
            "search_results": {
                "error_type": "rate_limit",
                "error_message": RATE_LIMITED_SECTION_TEXT,
            }
        }

    async def test_the_rate_limit_entry_echoes_the_text_it_classified(self, mock_page):
        """Built inline from ``extracted.text``, not by the shared helper.

        Every other workflow calls ``rate_limited_section_error()`` here, and
        under the real constant the two are indistinguishable: the helper
        returns the same two keys with the same sentinel. A substituted
        sentinel is the only thing that separates them, and it separates them
        the way the asymmetry matters — this entry reports the text that was
        actually classified, while the helper reports the constant whatever
        was read.
        """
        search = _search(mock_page)
        with (
            patch.object(posts_module, "RATE_LIMITED_SECTION_TEXT", "[Blocked]"),
            patch.object(
                search._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("[Blocked]"),
            ),
        ):
            result = await search.search_posts("python")

        assert result["section_errors"]["search_results"] == {
            "error_type": "rate_limit",
            "error_message": "[Blocked]",
        }
        assert (
            result["section_errors"]["search_results"] != rate_limited_section_error()
        )

    async def test_a_navigation_error_surfaces_as_a_section_error(self, mock_page):
        error: dict[str, Any] = {
            "error_type": "navigation_error",
            "error_message": "timeout",
        }
        search = _search(mock_page)
        with patch.object(
            search._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("", error=error),
        ):
            result = await search.search_posts("python")

        assert result["sections"] == {}
        assert result["section_errors"] == {"search_results": error}


class TestGetPersonPosts:
    @pytest.mark.parametrize(
        ("activity_type", "segment"),
        [
            ("all", "all"),
            (" POSTS ", "shares"),
            ("comments", "comments"),
            ("reactions", "reactions"),
        ],
    )
    async def test_navigates_only_to_the_activity_tab(
        self, mock_page, activity_type, segment
    ):
        search = _search(mock_page)
        url = f"https://www.linkedin.com/in/alice/recent-activity/{segment}/"
        with (
            patch.object(search._capture._navigator, "_navigate_to_page") as navigate,
            patch.object(
                search._capture,
                "_extract_loaded_section",
                return_value=extracted("activity"),
            ),
        ):
            result = await search.get_person_posts(
                "https://www.linkedin.com/in/alice/", activity_type=activity_type
            )

        navigate.assert_awaited_once_with(url, deadline=ANY)
        assert result == {"url": url, "sections": {"posts": "activity"}}

    @pytest.mark.parametrize(
        ("kwargs", "scrolls", "cap"),
        [
            ({}, 15, 50),
            ({"max_posts": 30}, 15, 200),
            ({"max_posts": 31}, 30, 200),
            ({"since_date": "2024-01-01"}, 30, 200),
            ({"since_date": "2024-01-01", "max_scrolls": 5, "max_posts": 10}, 5, 200),
        ],
    )
    async def test_capture_plan_uses_explicit_or_date_aware_scroll_budget(
        self, mock_page, kwargs, scrolls, cap
    ):
        search = _search(mock_page)
        with (
            patch.object(PageSession, "monotonic", return_value=100.0),
            patch.object(
                search._capture, "capture", return_value=extracted("activity")
            ) as read,
        ):
            result = await search.get_person_posts(
                "alice", until_date="2024-01-31", tool_timeout=20.0, **kwargs
            )

        read.assert_awaited_once_with(
            result["url"],
            section_name="posts",
            plan=CapturePlan(
                CaptureMode.ACTIVITY
                | CaptureMode.POST_PERMALINKS
                | CaptureMode.DEEP_SCROLL,
                max_scrolls=scrolls,
                permalink_cap=cap,
                include_published_at=True,
                max_posts=kwargs.get("max_posts"),
                since_date=kwargs.get("since_date"),
                until_date="2024-01-31",
                deadline=117.0,
            ),
        )

    async def test_recalculates_pagination_when_filtering_newer_references(
        self, mock_page, dated_references
    ):
        search = _search(mock_page)
        references, kept = dated_references
        undated_dom_newer: Reference = {
            "kind": "feed_post",
            "url": "/feed/update/urn:li:activity:7334721028096000000/",
        }
        with patch.object(
            search._capture,
            "capture",
            return_value=extracted(
                "activity",
                [*references, undated_dom_newer],
                metadata={**_PAGINATION, "throttled": False},
            ),
        ):
            result = await search.get_person_posts("alice", until_date="2024-01-31")

        assert result["sections"] == {"posts": "activity"}
        assert result["references"] == {"posts": kept}
        assert result["pagination"] == {
            **_PAGINATION,
            "posts_found": 2,
            "oldest_date": "2024-01-31",
            "newest_date": "2024-01-31",
        }
        assert "section_errors" not in result

    async def test_empty_text_omits_orphaned_references(self, mock_page):
        search = _search(mock_page)
        ref: Reference = {"kind": "feed_post", "url": "/posts/orphan"}
        with patch.object(
            search._capture,
            "capture",
            return_value=extracted("", [ref]),
        ):
            result = await search.get_person_posts("alice")

        assert result["sections"] == {}
        assert "references" not in result

    @pytest.mark.parametrize(
        ("text", "error_type", "throttled"),
        [
            ("", "navigation_error", False),
            ("partial posts", "list_incomplete", True),
            (RATE_LIMITED_SECTION_TEXT, "rate_limit", False),
        ],
    )
    async def test_extraction_failure_reports_error_and_omits_pagination(
        self, mock_page, text, error_type, throttled
    ):
        search = _search(mock_page)
        error = {"error_type": error_type, "error_message": "Stopped"}
        if text == RATE_LIMITED_SECTION_TEXT:
            error["error_message"] = text
        reference: Reference = {"kind": "feed_post", "url": "/posts/partial"}
        with patch.object(
            search._capture,
            "capture",
            return_value=extracted(
                text,
                [reference] if text == "partial posts" else None,
                error=error if text != RATE_LIMITED_SECTION_TEXT else None,
                metadata={**_PAGINATION, "throttled": throttled},
            ),
        ):
            result = await search.get_person_posts("alice")

        assert result["section_errors"] == {"posts": error}
        assert "pagination" not in result
        if text == "partial posts":
            assert result["sections"] == {"posts": text}
            assert result["references"] == {"posts": [reference]}
        else:
            assert result["sections"] == {}
            assert "references" not in result

    @pytest.mark.parametrize(
        ("username", "kwargs", "error_type", "message"),
        [
            ("", {}, InvalidReferenceError, "linkedin_username"),
            (
                "alice",
                {"activity_type": "likes"},
                FilterValidationError,
                "activity_type",
            ),
            (
                "alice",
                {"until_date": "2024-02-30"},
                FilterValidationError,
                "until_date",
            ),
        ],
    )
    async def test_invalid_arguments_are_refused_before_capture(
        self, mock_page, username, kwargs, error_type, message
    ):
        search = _search(mock_page)
        with patch.object(search._capture, "capture", new_callable=AsyncMock) as read:
            with pytest.raises(error_type, match=message):
                await search.get_person_posts(username, **kwargs)

        read.assert_not_awaited()
        mock_page.goto.assert_not_awaited()

    @pytest.mark.parametrize(
        ("activity_type", "expected_stop"),
        [
            ("posts", True),
            ("all", False),
            ("comments", False),
            ("reactions", False),
        ],
    )
    async def test_only_posts_tab_enables_since_date_early_stop(
        self, mock_page, activity_type, expected_stop
    ):
        search = _search(mock_page)
        with patch.object(
            search._capture, "capture", return_value=extracted("activity")
        ) as read:
            await search.get_person_posts(
                "alice", activity_type=activity_type, since_date="2024-01-01"
            )

        assert read.call_args.kwargs["plan"].stop_on_since_date is expected_stop

    @pytest.mark.parametrize(
        ("sort_by", "expected_stop"),
        [
            ("date", True),
            ("relevance", False),
            (None, False),
        ],
    )
    async def test_only_date_sorted_search_enables_since_date_early_stop(
        self, mock_page, sort_by, expected_stop
    ):
        search = _search(mock_page)
        with patch.object(
            search._capture, "capture", return_value=extracted("posts")
        ) as read:
            await search.search_posts(
                "python", sort_by=sort_by, since_date="2024-01-01"
            )

        assert read.call_args.kwargs["plan"].stop_on_since_date is expected_stop


def test_one_requested_page_is_five_scrolls():
    """The policy constant itself, which every scroll-depth test multiplies.

    Asserted here rather than inferred from a product: the tests above would
    all still pass with a different constant and a matching expectation, so a
    changed scroll budget belongs in a diff that says so.
    """
    assert posts_module._CONTENT_SCROLLS_PER_REQUESTED_PAGE == 5
