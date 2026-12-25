"""Tests for the company-page workflow owner."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qs, urlsplit
from unittest.mock import AsyncMock, MagicMock, call, patch

import pytest

from linkedin_mcp_server.callbacks import ProgressCallback
from linkedin_mcp_server.core.exceptions import (
    AuthenticationError,
    InvalidReferenceError,
)
from linkedin_mcp_server.linkedin import company as company_module
from linkedin_mcp_server.linkedin.capture import (
    CaptureMode,
    CapturePlan,
    SectionCapture,
)
from linkedin_mcp_server.linkedin.company import CompanyReader
from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
    ExtractedSection,
    FilterValidationError,
    list_incomplete_section_error,
)
from linkedin_mcp_server.linkedin.fields import COMPANY_SECTIONS
from linkedin_mcp_server.linkedin.link_metadata import Reference
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import NAV_DELAY, PageSession


def _reader(page) -> CompanyReader:
    """Wire the company owner the way the facade does."""
    session = PageSession(page)
    navigator = PageNavigator(session)
    return CompanyReader(
        session,
        SectionCapture(session, navigator, PageContentReader(session)),
    )


def extracted(
    text: str,
    references: list[Reference] | None = None,
    error: dict | None = None,
) -> ExtractedSection:
    """Create an ExtractedSection for tests."""
    return ExtractedSection(text=text, references=references or [], error=error)


class TestReadCompany:
    async def test_a_pasted_company_link_reaches_the_canonical_company_url(
        self, mock_page
    ):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("company text"),
            ) as mock_extract,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_company(
                "https://de.linkedin.com/company/testco/posts/", {"about"}
            )

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert urls
        assert all(
            u.startswith("https://www.linkedin.com/company/testco") for u in urls
        )
        assert result["url"] == "https://www.linkedin.com/company/testco/"

    async def test_a_traversal_identifier_is_refused_before_navigating(self, mock_page):
        """The normalization runs before the first navigation, not after it.

        The pasted-link test above would still pass with the call moved below
        the loop, because the URL it builds is the same either way; this one
        only passes while the refusal happens first.
        """
        reader = _reader(mock_page)
        with patch.object(
            reader._capture, "capture", new_callable=AsyncMock
        ) as mock_extract:
            with pytest.raises(InvalidReferenceError):
                await reader.read_company("../../feed", {"about"})

        mock_extract.assert_not_awaited()
        mock_page.goto.assert_not_awaited()

    async def test_company_baseline_always_included(self, mock_page):
        """Passing only posts still visits about page."""
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("text"),
            ) as mock_extract,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_company("testcorp", {"posts"})

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert any("/about/" in u for u in urls)
        assert any("/posts/" in u for u in urls)
        assert "about" in result["sections"]
        assert "posts" in result["sections"]

    async def test_the_baseline_is_added_even_when_nothing_is_requested(
        self, mock_page
    ):
        """An empty request is still one navigation, and it is the about page.

        The test above asks for a second section, so dropping the mandatory
        union there only loses one of two sections; here it loses the walk.
        """
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("about text"),
        ) as mock_extract:
            result = await reader.read_company("testcorp", set())

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert len(urls) == 1
        assert urls[0].endswith("/company/testcorp/about/")
        assert set(result["sections"]) == {"about"}

    async def test_about_only_visits_about(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("about text"),
            ) as mock_extract,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_company("testcorp", {"about"})

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert len(urls) == 1
        assert "/about/" in urls[0]
        assert set(result["sections"]) == {"about"}

    async def test_all_sections_visit_correct_urls(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("text"),
            ) as mock_extract,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_company("testcorp", {"about", "posts", "jobs"})

        urls = [call.args[0] for call in mock_extract.call_args_list]
        assert len(urls) == 3
        assert any("/about/" in u for u in urls)
        assert any("/posts/" in u for u in urls)
        assert any("/jobs/" in u for u in urls)
        assert set(result["sections"]) == {"about", "posts", "jobs"}

    @pytest.mark.parametrize("max_scrolls", [None, 25])
    async def test_max_scrolls_reaches_every_section_plan(self, mock_page, max_scrolls):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("text"),
            ) as mock_extract,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            await reader.read_company(
                "testcorp", {"about", "posts", "jobs"}, max_scrolls=max_scrolls
            )

        plans = [call.args[2] for call in mock_extract.call_args_list]
        assert len(plans) == 3
        assert all(plan.max_scrolls == max_scrolls for plan in plans)

    async def test_the_walk_follows_the_section_table_not_the_caller(self, mock_page):
        """Order comes from ``COMPANY_SECTIONS``, and the caller cannot move it.

        A synthetic table rather than the real three-entry one, which is a
        claim about the ordering rule alone: a plain ``set`` of three strings
        has only six iteration orders and two of them are the table's, so the
        real sections let a caller-ordered walk pass on a coincidence. Six
        entries leave one such coincidence in 720, and `requested | {"about"}`
        rebuilds a plain ``set`` whatever the caller passed, so there is no way
        to pin its order from the outside instead.
        """
        table = {
            "about": ("/about/", False),
            "zeta": ("/zeta/", False),
            "alpha": ("/alpha/", False),
            "posts": ("/posts/", False),
            "beta": ("/beta/", False),
            "jobs": ("/jobs/", False),
        }
        reader = _reader(mock_page)
        with (
            patch.object(company_module, "COMPANY_SECTIONS", table),
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("text"),
            ) as mock_extract,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_company("testcorp", set(table))

        assert [
            capture_call.args[1] for capture_call in mock_extract.call_args_list
        ] == list(table)
        assert [
            capture_call.args[2].mode for capture_call in mock_extract.call_args_list
        ] == [
            CaptureMode.STANDARD,
            CaptureMode.STANDARD,
            CaptureMode.STANDARD,
            CaptureMode.ACTIVITY | CaptureMode.POST_PERMALINKS,
            CaptureMode.STANDARD,
            CaptureMode.STANDARD,
        ]
        assert list(result["sections"]) == list(table)

    async def test_custom_overlay_table_routes_through_compatibility_seam(
        self, mock_page
    ):
        table = {
            "about": ("/custom-about-overlay/", True),
            "custom": ("/custom-standard/", False),
        }
        reader = _reader(mock_page)
        with (
            patch.object(company_module, "COMPANY_SECTIONS", table),
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("standard text"),
            ) as mock_capture,
            patch.object(
                reader._capture,
                "_extract_overlay",
                new_callable=AsyncMock,
                return_value=extracted("overlay text"),
            ) as mock_overlay,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_company("testcorp", set(table))

        mock_overlay.assert_awaited_once()
        assert mock_overlay.call_args.args[:2] == (
            "https://www.linkedin.com/company/testcorp/custom-about-overlay/",
            "about",
        )
        assert mock_overlay.call_args.kwargs["plan"] == CapturePlan(CaptureMode.OVERLAY)
        mock_capture.assert_awaited_once_with(
            "https://www.linkedin.com/company/testcorp/custom-standard/",
            "custom",
            CapturePlan(CaptureMode.STANDARD),
        )
        assert result["sections"] == {
            "about": "overlay text",
            "custom": "standard text",
        }

    async def test_the_delay_is_taken_between_sections_and_not_before_the_first(
        self, mock_page
    ):
        """One pace per gap, at ``NAV_DELAY``, through the session boundary.

        The duration is asserted as well as the count: a delay of the wrong
        length paces the walk wrongly against LinkedIn while every
        count-only assertion stays green.
        """
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("text"),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ) as mock_sleep,
        ):
            await reader.read_company("testcorp", {"about", "posts", "jobs"})

        assert mock_sleep.await_args_list == [call(NAV_DELAY), call(NAV_DELAY)]

    async def test_a_single_section_walk_never_paces(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("about text"),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ) as mock_sleep,
        ):
            await reader.read_company("testcorp", {"about"})

        mock_sleep.assert_not_awaited()

    async def test_a_rate_limited_company_section_is_reported_and_stops_the_rest(
        self, mock_page
    ):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                side_effect=[
                    extracted(RATE_LIMITED_SECTION_TEXT),
                    extracted("Posts text"),
                ],
            ) as mock_extract,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_company("testcorp", {"posts"})

        assert "about" not in result["sections"]
        assert result["section_errors"]["about"]["error_type"] == "rate_limit"
        assert mock_extract.await_count == 1
        assert "posts" not in result["sections"]

    async def test_the_rate_limited_section_is_still_reported_as_progress(
        self, mock_page
    ):
        """The stop happens after that section's callback, not instead of it.

        A caller watching progress otherwise sees the walk end one section
        before the one that failed, and the section carrying the only
        diagnostic is the one it never hears about.
        """
        reader = _reader(mock_page)
        cb = MagicMock(spec=ProgressCallback)
        cb.on_start = AsyncMock()
        cb.on_progress = AsyncMock()
        cb.on_complete = AsyncMock()
        cb.on_error = AsyncMock()

        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted(RATE_LIMITED_SECTION_TEXT),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_company(
                "testcorp", {"about", "posts", "jobs"}, callbacks=cb
            )

        assert [c.args for c in cb.on_progress.call_args_list] == [
            ("Read about (1/3)", 32)
        ]
        cb.on_complete.assert_awaited_once_with("company profile", result)
        cb.on_error.assert_not_awaited()

    async def test_read_company_extracts_company_urn(self, mock_page):
        """End-to-end: a canned-search anchor on the company about page
        produces a ``company_urn`` reference with the parent-company id.

        Stubs ``_extract_root_content`` (rather than ``extract_page``) so
        the real ``build_references`` pipeline runs against raw anchor
        data, mirroring what the JS crawler emits live.
        """
        reader = _reader(mock_page)
        raw_root = {
            "source": "root",
            "text": "About SAP\nCompany overview",
            "references": [
                {
                    "href": "https://www.linkedin.com/search/results/people/"
                    "?currentCompany=%5B%221115%22%5D"
                    "&origin=COMPANY_PAGE_CANNED_SEARCH",
                    "text": "10K+ employees",
                    "aria_label": "",
                    "title": "",
                    "heading": "",
                    "in_article": False,
                    "in_nav": False,
                    "in_footer": False,
                }
            ],
        }
        with (
            patch.object(
                PageContentReader,
                "_extract_root_content",
                new_callable=AsyncMock,
                return_value=raw_root,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_company("sap", {"about"})

        urns = [
            ref for ref in result["references"]["about"] if ref["kind"] == "company_urn"
        ]
        assert len(urns) == 1
        assert urns[0]["value"] == "1115"
        assert urns[0]["url"] == (
            "/search/results/people/?currentCompany=%5B%221115%22%5D"
        )
        assert "text" not in urns[0]

    async def test_a_clean_walk_omits_the_optional_keys(self, mock_page):
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("about text"),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_company("testcorp", {"about"})

        assert result == {
            "url": "https://www.linkedin.com/company/testcorp/",
            "sections": {"about": "about text"},
        }

    async def test_an_unclassified_section_failure_is_isolated_as_a_diagnostic(
        self, mock_page
    ):
        failure = RuntimeError("boom")
        diagnostics = MagicMock(return_value={"issue_template_path": "/tmp/issue.md"})
        reader = _reader(mock_page)
        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                side_effect=[failure, extracted("Posts text")],
            ),
            patch.object(company_module, "build_issue_diagnostics", diagnostics),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await reader.read_company("testcorp", {"posts"})

        # The walk continues past it, and the report names the workflow rather
        # than the collaborator the call happened to pass through.
        assert result["sections"] == {"posts": "Posts text"}
        assert result["section_errors"] == {
            "about": {"issue_template_path": "/tmp/issue.md"}
        }
        assert diagnostics.call_args_list == [
            call(
                failure,
                context="read_company",
                target_url="https://www.linkedin.com/company/testcorp/about/",
                section_name="about",
            )
        ]

    async def test_a_classified_section_failure_aborts_the_walk(self, mock_page):
        """A domain exception leaves the loop instead of becoming a diagnostic.

        Both halves matter: it re-raises to the caller, and the progress
        callback hears ``on_error`` rather than a completion. Swallowing it
        into ``section_errors`` would report a rate limit or an expired
        session as one section's bad luck and keep navigating.
        """
        reader = _reader(mock_page)
        cb = MagicMock(spec=ProgressCallback)
        cb.on_start = AsyncMock()
        cb.on_progress = AsyncMock()
        cb.on_complete = AsyncMock()
        cb.on_error = AsyncMock()
        failure = AuthenticationError("session expired")

        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                side_effect=failure,
            ) as mock_extract,
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            with pytest.raises(AuthenticationError):
                await reader.read_company(
                    "testcorp", {"about", "posts", "jobs"}, callbacks=cb
                )

        assert mock_extract.await_count == 1
        cb.on_error.assert_awaited_once_with(failure)
        cb.on_progress.assert_not_awaited()
        cb.on_complete.assert_not_awaited()


class TestReadCompanyCallbacks:
    """Test that read_company invokes callbacks at each stage."""

    async def test_read_company_calls_callbacks(self, mock_page):
        reader = _reader(mock_page)
        cb = MagicMock(spec=ProgressCallback)
        cb.on_start = AsyncMock()
        cb.on_progress = AsyncMock()
        cb.on_complete = AsyncMock()
        cb.on_error = AsyncMock()

        with (
            patch.object(
                reader._capture,
                "capture",
                new_callable=AsyncMock,
                return_value=extracted("text"),
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            await reader.read_company(
                "testcorp", {"about", "posts", "jobs"}, callbacks=cb
            )

        cb.on_start.assert_awaited_once()
        assert cb.on_start.call_args[0][0] == "company profile"

        # 3 sections: about + posts + jobs
        assert cb.on_progress.await_count == 3
        messages = [c.args[0] for c in cb.on_progress.call_args_list]
        assert messages == [
            "Read about (1/3)",
            "Read posts (2/3)",
            "Read jobs (3/3)",
        ]
        # 95 rather than 100 at the end: the walk reports its own last section,
        # and the remaining 5 belong to whoever assembles the answer.
        assert [c.args[1] for c in cb.on_progress.call_args_list] == [32, 63, 95]

        cb.on_complete.assert_awaited_once()
        assert cb.on_complete.call_args[0][0] == "company profile"
        cb.on_error.assert_not_awaited()


class TestGetCompanyEmployees:
    async def test_a_pasted_company_link_reaches_the_canonical_people_url(
        self, mock_page
    ):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("employees"),
        ) as mock_extract:
            result = await reader.get_company_employees(
                "https://de.linkedin.com/company/testco/about/"
            )

        assert mock_extract.await_args_list == [
            call(
                "https://www.linkedin.com/company/testco/people/",
                "employees",
                CapturePlan(CaptureMode.COMPANY_PEOPLE),
            )
        ]
        assert result["url"] == "https://www.linkedin.com/company/testco/people/"

    @pytest.mark.parametrize("max_scrolls", [None, 25])
    async def test_max_scrolls_reaches_the_people_plan(self, mock_page, max_scrolls):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("employees"),
        ) as mock_extract:
            await reader.get_company_employees("testcorp", max_scrolls=max_scrolls)

        assert mock_extract.call_args.args[2] == CapturePlan(
            CaptureMode.COMPANY_PEOPLE, max_scrolls
        )

    async def test_an_incomplete_list_keeps_its_text_and_reports_why(self, mock_page):
        """A list cut off by max_scrolls is partial, not failed: the people
        that loaded are kept beside the error, as get_person_profile does."""
        error = list_incomplete_section_error("Ran out of clicks.")
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("employee text", error=error),
        ):
            result = await reader.get_company_employees("testcorp", max_scrolls=2)

        assert result["sections"] == {"employees": "employee text"}
        assert result["section_errors"] == {"employees": error}

    async def test_no_keywords_leaves_the_url_unqueried(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("employees"),
        ) as mock_extract:
            await reader.get_company_employees("testcorp", None)

        assert mock_extract.call_args.args[0] == (
            "https://www.linkedin.com/company/testcorp/people/"
        )

    async def test_keywords_reach_the_url_percent_encoded(self, mock_page):
        """``quote_plus``, not the raw string.

        ``&`` is the value that separates a query parameter from the next, so
        an unencoded one turns the rest of the search term into a second
        parameter LinkedIn reads as a filter of its own.
        """
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("employees"),
        ) as mock_extract:
            result = await reader.get_company_employees("testcorp", "R&D lead")

        expected = (
            "https://www.linkedin.com/company/testcorp/people/?keywords=R%26D+lead"
        )
        assert mock_extract.call_args.args[0] == expected
        assert result["url"] == expected

    async def test_references_and_errors_are_omitted_when_empty(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("employee text"),
        ):
            result = await reader.get_company_employees("testcorp")

        assert result == {
            "url": "https://www.linkedin.com/company/testcorp/people/",
            "sections": {"employees": "employee text"},
        }

    async def test_references_are_reported_under_the_section_name(self, mock_page):
        reference: Reference = {"kind": "person", "url": "/in/someone/"}
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("employee text", [reference]),
        ):
            result = await reader.get_company_employees("testcorp")

        assert result["references"] == {"employees": [reference]}

    async def test_a_traversal_identifier_is_refused_before_navigating(self, mock_page):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture, "capture", new_callable=AsyncMock
        ) as mock_extract:
            with pytest.raises(InvalidReferenceError):
                await reader.get_company_employees("../../feed")

        mock_extract.assert_not_awaited()
        mock_page.goto.assert_not_awaited()


class TestSearchCompanies:
    async def test_the_results_page_is_returned_under_the_search_url(self, mock_page):
        reader = _reader(mock_page)

        async def capture_page(url, _section, _plan):
            mock_page.url = url
            return extracted("Fintech Inc")

        with patch.object(
            reader._capture,
            "capture",
            side_effect=capture_page,
        ) as mock_extract:
            result = await reader.search_companies("fintech")

        url = mock_extract.call_args.args[0]
        assert "/search/results/companies/" in url
        assert mock_extract.call_args.args[1] == "search_results"
        assert mock_extract.call_args.args[2].mode is CaptureMode.SEARCH_RESULTS
        assert result == {
            "url": url,
            "sections": {"search_results": "Fintech Inc"},
            "pagination": {"pages_fetched": 1, "next_page": 2, "reason": "max_pages"},
        }

    async def test_an_empty_result_omits_the_optional_keys(self, mock_page):
        reader = _reader(mock_page)

        async def capture_page(url, _section, _plan):
            mock_page.url = url
            return extracted("")

        with patch.object(
            reader._capture,
            "capture",
            side_effect=capture_page,
        ):
            result = await reader.search_companies("nothing matches this")

        assert result["sections"] == {}
        assert "references" not in result
        assert "section_errors" not in result

    async def test_a_navigation_error_surfaces_as_a_section_error(self, mock_page):
        error: dict[str, Any] = {
            "error_type": "navigation_error",
            "error_message": "timeout",
        }
        reader = _reader(mock_page)
        with patch.object(
            reader._capture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted("", error=error),
        ):
            result = await reader.search_companies("fintech")

        assert result["sections"] == {}
        assert result["section_errors"] == {"search_results": error}

    async def test_size_filter_continues_on_each_page(self, mock_page):
        reader = _reader(mock_page)
        first: Reference = {"kind": "company", "url": "/company/first/"}
        second: Reference = {"kind": "company", "url": "/company/second/"}
        pages = iter(
            [
                extracted("First company", [first]),
                extracted("Second company", [first, second]),
            ]
        )

        async def capture_page(url, _section, _plan):
            mock_page.url = url
            return next(pages)

        with (
            patch.object(
                reader._capture, "capture", side_effect=capture_page
            ) as capture,
            patch.object(PageSession, "delay", new_callable=AsyncMock) as delay,
        ):
            result = await reader.search_companies(
                "fintech", company_size=["11-50", "D"], page=2, max_pages=2
            )

        urls = [request.args[0] for request in capture.await_args_list]
        assert result["url"] == urls[0]
        assert [parse_qs(urlsplit(url).query) for url in urls] == [
            {"keywords": ["fintech"], "companySize": ['["C","D"]'], "page": ["2"]},
            {"keywords": ["fintech"], "companySize": ['["C","D"]'], "page": ["3"]},
        ]
        delay.assert_awaited_once_with(NAV_DELAY)
        assert result["sections"] == {
            "search_results": "First company\n\n---\n\nSecond company"
        }
        assert result["references"] == {"search_results": [first, second]}
        assert result["pagination"] == {
            "pages_fetched": 2,
            "next_page": 4,
            "reason": "max_pages",
        }

    @pytest.mark.parametrize(
        ("criteria", "message"),
        [
            ({"company_size": ["large"]}, "company_size"),
            ({"page": 0}, "page"),
            ({"max_pages": 0}, "max_pages"),
            ({"max_pages": 11}, "max_pages"),
        ],
    )
    async def test_invalid_size_or_page_skips_capture(
        self, mock_page, criteria, message
    ):
        reader = _reader(mock_page)
        with patch.object(
            reader._capture, "capture", new_callable=AsyncMock
        ) as capture:
            with pytest.raises(FilterValidationError, match=message):
                await reader.search_companies("fintech", **criteria)

        capture.assert_not_awaited()

    async def test_dropped_company_size_warns_and_keeps_results(self, mock_page):
        reader = _reader(mock_page)
        mock_page.url = (
            "https://www.linkedin.com/search/results/companies/?keywords=fintech"
        )
        with patch.object(
            reader._capture, "capture", return_value=extracted("First company")
        ):
            result = await reader.search_companies("fintech", company_size=["11-50"])

        error = result["section_errors"]["search_results"]
        assert error["error_type"] == "filters_dropped"
        assert "companySize" in error["error_message"]
        assert result["sections"] == {"search_results": "First company"}
        assert result["pagination"]["next_page"] == 2

    async def test_reordered_company_size_values_do_not_warn_filters_dropped(
        self, mock_page
    ):
        reader = _reader(mock_page)
        mock_page.url = (
            "https://www.linkedin.com/search/results/companies/"
            "?keywords=fintech&companySize=%5B%22D%22%2C%22C%22%5D"
        )
        with patch.object(
            reader._capture, "capture", return_value=extracted("First company")
        ):
            result = await reader.search_companies(
                "fintech", company_size=["11-50", "51-200"]
            )

        assert "section_errors" not in result
        assert result["sections"] == {"search_results": "First company"}

    @pytest.mark.parametrize("error_type", ["offset_dropped", "rate_limit"])
    async def test_failed_page_preserves_the_companies_already_read(
        self, mock_page, error_type
    ):
        reader = _reader(mock_page)
        first: Reference = {"kind": "company", "url": "/company/first/"}
        mock_page.url = (
            "https://www.linkedin.com/search/results/companies/?keywords=fintech"
        )
        pages = [
            extracted("First company", [first]),
            extracted(
                RATE_LIMITED_SECTION_TEXT if error_type == "rate_limit" else "Repeated"
            ),
        ]
        with (
            patch.object(reader._capture, "capture", side_effect=pages) as capture,
            patch.object(PageSession, "delay", new_callable=AsyncMock),
        ):
            result = await reader.search_companies("fintech", max_pages=3)

        assert capture.await_count == 2
        assert result["sections"] == {"search_results": "First company"}
        assert result["references"] == {"search_results": [first]}
        error = result["section_errors"]["search_results"]
        assert error["error_type"] == error_type
        if error_type == "rate_limit":
            assert error["resume_page"] == 2
        else:
            assert "resume from page=2" in error["error_message"]
        assert "pagination" not in result


def test_the_real_section_table_is_the_one_the_walk_orders_by():
    """The synthetic-table test above says nothing about the real sections.

    Iteration order is what `read_company` reads out of this mapping, so a
    reordered literal is a behavior change and belongs in a diff that says so.
    """
    assert list(COMPANY_SECTIONS) == ["about", "posts", "jobs"]
    assert list(company_module.COMPANY_SECTIONS) == list(COMPANY_SECTIONS)
