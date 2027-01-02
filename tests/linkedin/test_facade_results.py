"""Facade result and error propagation contracts."""

from unittest.mock import AsyncMock, patch

import pytest

from linkedin_mcp_server.core.exceptions import InvalidReferenceError
from linkedin_mcp_server.linkedin import LinkedInExtractor
from linkedin_mcp_server.linkedin.capture import SectionCapture
from linkedin_mcp_server.linkedin.company import CompanyReader
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
    ExtractedSection,
)
from linkedin_mcp_server.linkedin.feed import FeedReader
from linkedin_mcp_server.linkedin.link_metadata import Reference
from linkedin_mcp_server.linkedin.navigation import PageNavigator


def extracted(
    text: str,
    references: list[Reference] | None = None,
    error: dict | None = None,
) -> ExtractedSection:
    return ExtractedSection(text=text, references=references or [], error=error)


class TestSingleSectionRateLimits:
    @pytest.mark.parametrize(
        ("method", "args", "section"),
        [
            ("get_company_employees", ("testcorp",), "employees"),
            ("search_people", ("python",), "search_results"),
            ("search_companies", ("fintech",), "search_results"),
        ],
    )
    async def test_the_reason_is_reported(self, mock_page, method, args, section):
        extractor = LinkedInExtractor(mock_page)
        with patch.object(
            SectionCapture,
            "capture",
            new_callable=AsyncMock,
            return_value=extracted(RATE_LIMITED_SECTION_TEXT),
        ):
            result = await getattr(extractor, method)(*args)

        assert result["sections"] == {}
        assert result["section_errors"][section]["error_type"] == "rate_limit"


class TestEveryNormalizedEntryPoint:
    @pytest.mark.parametrize(
        "method,args,kwargs",
        [
            ("read_person", ("../../feed", {"main_profile"}), {}),
            ("connect_with_person", ("../../feed",), {}),
            ("get_sidebar_profiles", ("../../feed",), {}),
            ("send_message", ("../../feed", "hi"), {"confirm_send": False}),
            ("read_company", ("../../feed", {"about"}), {}),
            ("get_company_employees", ("../../feed",), {}),
            ("read_job", ("../../feed",), {}),
            ("get_conversation", (), {"thread_id": "../../feed"}),
        ],
    )
    async def test_refuses_a_traversal_value_before_navigating(
        self, mock_page, method: str, args: tuple, kwargs: dict
    ):
        extractor = LinkedInExtractor(mock_page)
        with (
            patch.object(SectionCapture, "capture", new_callable=AsyncMock) as capture,
            patch.object(
                PageNavigator, "_navigate_to_page", new_callable=AsyncMock
            ) as navigate,
        ):
            with pytest.raises(InvalidReferenceError):
                await getattr(extractor, method)(*args, **kwargs)

        capture.assert_not_called()
        navigate.assert_not_called()


class TestFeedArguments:
    async def test_feed_options_reach_the_feed_reader(self, mock_page):
        extractor = LinkedInExtractor(mock_page)
        with patch.object(
            FeedReader,
            "extract_feed",
            new_callable=AsyncMock,
            return_value=extracted("Feed content"),
        ) as extract_feed:
            await extractor.extract_feed(num_posts=5, max_scrolls=3, sort_by="recent")

        extract_feed.assert_awaited_once_with(5, 3, sort_by="recent")


class TestCompanyArguments:
    async def test_max_scrolls_reaches_the_company_reader(self, mock_page):
        extractor = LinkedInExtractor(mock_page)
        with patch.object(
            CompanyReader, "read_company", new_callable=AsyncMock, return_value={}
        ) as read_company:
            await extractor.read_company("testcorp", {"posts"}, max_scrolls=25)

        read_company.assert_awaited_once_with("testcorp", {"posts"}, None, 25)

    async def test_max_scrolls_reaches_the_employees_reader(self, mock_page):
        extractor = LinkedInExtractor(mock_page)
        with patch.object(
            CompanyReader,
            "get_company_employees",
            new_callable=AsyncMock,
            return_value={},
        ) as get_company_employees:
            await extractor.get_company_employees(
                "testcorp", "engineer", max_scrolls=25
            )

        get_company_employees.assert_awaited_once_with("testcorp", "engineer", 25)
