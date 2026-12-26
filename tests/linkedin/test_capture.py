"""Tests for the generic page and overlay capture owner."""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import FrozenInstanceError
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, call, patch

import ast
import asyncio
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
import logging
import re

import pytest

from linkedin_mcp_server.core.exceptions import (
    AuthenticationError,
    OffLinkedInLandingError,
)
from linkedin_mcp_server.linkedin import capture as capture_module
from linkedin_mcp_server.linkedin.capture import (
    RATE_LIMIT_RETRY_DELAY,
    CaptureMode,
    CapturePlan,
    SectionCapture,
    capture_plan_for_url,
)
from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.contracts import (
    RATE_LIMITED_SECTION_TEXT,
    ExtractedSection,
)
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession
from .support.navigation import held_in
from linkedin_mcp_server.linkedin.text import (
    DETAIL_CAPTURE_EN_US,
    JOB_POSTING_EN_US,
    DetailCaptureTextTable,
    JobPostingTextTable,
)


def _capture(page) -> SectionCapture:
    """Wire the capture owner the way the facade does."""
    session = PageSession(page)
    return SectionCapture(session, PageNavigator(session), PageContentReader(session))


class TestExtractPage:
    async def test_extract_page_returns_text(self, mock_page):
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Sample profile text",
                "references": [],
            }
        )
        capture = _capture(mock_page)
        # Patch scroll_to_bottom and detect_rate_limit to avoid complex mock chains
        with (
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
        ):
            result = await capture.extract_page(
                "https://www.linkedin.com/in/testuser/",
                section_name="main_profile",
            )

        assert result.text == "Sample profile text"
        assert result.references == []
        mock_page.goto.assert_awaited_once()

    async def test_extract_page_adapts_the_url_to_an_explicit_plan(self, mock_page):
        capture = _capture(mock_page)
        url = "https://www.linkedin.com/in/testuser/recent-activity/all/"
        with patch.object(
            capture,
            "capture",
            new_callable=AsyncMock,
            return_value=ExtractedSection(text="posts", references=[]),
        ) as explicit_capture:
            result = await capture.extract_page(url, "posts", max_scrolls=7)

        assert result.text == "posts"
        explicit_capture.assert_awaited_once_with(
            url,
            "posts",
            CapturePlan(
                CaptureMode.ACTIVITY | CaptureMode.POST_PERMALINKS, max_scrolls=7
            ),
        )

    async def test_extract_page_returns_empty_on_failure(self, mock_page):
        mock_page.goto = AsyncMock(side_effect=Exception("Network error"))
        capture = _capture(mock_page)

        with patch(
            "linkedin_mcp_server.linkedin.capture.build_issue_diagnostics",
            return_value={"issue_template_path": "/tmp/issue.md"},
        ):
            result = await capture.extract_page(
                "https://www.linkedin.com/in/bad/",
                section_name="main_profile",
            )
        assert result.text == ""
        assert result.references == []
        assert result.error == {"issue_template_path": "/tmp/issue.md"}

    async def test_extract_page_raises_auth_error_for_account_picker(self, mock_page):
        mock_page.goto = AsyncMock(side_effect=Exception("net::ERR_TOO_MANY_REDIRECTS"))
        capture = _capture(mock_page)

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier",
                new_callable=AsyncMock,
                return_value="auth barrier text: welcome back + sign in using another account",
            ),
            pytest.raises(AuthenticationError, match="--login"),
        ):
            await capture.extract_page(
                "https://www.linkedin.com/in/testuser/",
                section_name="main_profile",
            )

    async def test_rate_limit_detected(self, mock_page):
        from linkedin_mcp_server.core.exceptions import RateLimitError

        capture = _capture(mock_page)
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
                side_effect=RateLimitError("Rate limited", suggested_wait_time=3600),
            ),
            pytest.raises(RateLimitError),
        ):
            await capture.extract_page(
                "https://www.linkedin.com/in/testuser/",
                section_name="main_profile",
            )

    async def test_returns_rate_limited_msg_after_retry(self, mock_page):
        """When both attempts return only noise, surface rate limit message."""
        noise_only = (
            "More profiles for you\n\n"
            "You've approached your profile search limit\n\n"
            "About\nAccessibility\nTalent Solutions"
        )
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": noise_only, "references": []}
        )
        capture = _capture(mock_page)
        with (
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
            result = await capture.extract_page(
                "https://www.linkedin.com/in/testuser/details/experience/",
                section_name="experience",
            )

        assert result.text == RATE_LIMITED_SECTION_TEXT
        # goto called twice (initial + retry)
        assert mock_page.goto.await_count == 2

    async def test_retry_succeeds_after_rate_limit(self, mock_page):
        """When first attempt is rate-limited but retry succeeds, return content."""
        noise_only = "More profiles for you\n\nAbout\nAccessibility\nTalent Solutions"
        call_count = 0

        async def evaluate_side_effect(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count <= 1:
                return noise_only
            return "Education\nHarvard University\n1973 – 1975"

        async def root_content_side_effect(*args, **kwargs):
            return {
                "source": "root",
                "text": await evaluate_side_effect(),
                "references": [],
            }

        mock_page.evaluate = AsyncMock(side_effect=root_content_side_effect)
        capture = _capture(mock_page)
        with (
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
            result = await capture.extract_page(
                "https://www.linkedin.com/in/testuser/details/education/",
                section_name="education",
            )

        assert result.text == "Education\nHarvard University\n1973 – 1975"

    async def test_media_only_controls_are_not_misclassified_as_rate_limited(
        self, mock_page
    ):
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Play\nLoaded: 100.00%\nRemaining time 0:07\nShow captions",
                "references": [],
            }
        )
        capture = _capture(mock_page)
        with (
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
        ):
            result = await capture._capture_once(
                "https://www.linkedin.com/in/testuser/recent-activity/all/",
                section_name="posts",
                plan=CapturePlan(CaptureMode.ACTIVITY),
            )

        assert result.text == ""
        assert result.references == []


class TestActivityFeedExtraction:
    """Tests for activity capture plans and wait behavior."""

    async def test_activity_page_waits_for_content_and_uses_slow_scroll(
        self, mock_page
    ):
        """Activity URLs should call wait_for_function and use slower scroll params."""
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Post content " * 50,
                "references": [],
            }
        )
        mock_page.wait_for_function = AsyncMock()
        capture = _capture(mock_page)
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
            ) as mock_scroll,
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            result = await capture._capture_once(
                "https://www.linkedin.com/in/billgates/recent-activity/all/",
                section_name="posts",
                plan=CapturePlan(CaptureMode.ACTIVITY),
            )

        mock_page.wait_for_function.assert_awaited_once()
        mock_scroll.assert_awaited_once()
        _, kwargs = mock_scroll.call_args
        assert kwargs["pause_time"] == 1.0
        assert kwargs["max_scrolls"] == 10
        assert len(result.text) > 200

    async def test_company_posts_page_waits_for_content_and_uses_slow_scroll(
        self, mock_page
    ):
        """Company posts URLs get the same lazy-load wait and scroll budget
        as person activity pages, even though they lack /recent-activity/."""
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Post content " * 50,
                "references": [],
            }
        )
        mock_page.wait_for_function = AsyncMock()
        capture = _capture(mock_page)
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
            ) as mock_scroll,
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            result = await capture._capture_once(
                "https://www.linkedin.com/company/microsoft/posts/",
                section_name="posts",
                plan=CapturePlan(CaptureMode.ACTIVITY),
            )

        mock_page.wait_for_function.assert_awaited_once()
        mock_scroll.assert_awaited_once()
        _, kwargs = mock_scroll.call_args
        assert kwargs["pause_time"] == 1.0
        assert kwargs["max_scrolls"] == 10
        assert len(result.text) > 200

    async def test_company_posts_page_with_query_string_still_waits(self, mock_page):
        """The lazy-load branch keys off the parsed path, so a company posts
        url carrying a query string is not mistaken for a static page."""
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Post content " * 50,
                "references": [],
            }
        )
        mock_page.wait_for_function = AsyncMock()
        capture = _capture(mock_page)
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
            ) as mock_scroll,
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            await capture._capture_once(
                "https://www.linkedin.com/company/microsoft/posts/?viewAsMember=true",
                section_name="posts",
                plan=CapturePlan(CaptureMode.ACTIVITY),
            )

        mock_page.wait_for_function.assert_awaited_once()
        _, kwargs = mock_scroll.call_args
        assert kwargs["max_scrolls"] == 10

    async def test_non_activity_non_details_page_skips_wait_and_uses_fast_scroll(
        self, mock_page
    ):
        """Plain profile URLs (not activity, search, or details) skip wait_for_function."""
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": "Profile text", "references": []}
        )
        mock_page.wait_for_function = AsyncMock()
        capture = _capture(mock_page)
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
            ) as mock_scroll,
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            await capture._capture_once(
                "https://www.linkedin.com/in/billgates/",
                section_name="main_profile",
                plan=CapturePlan(CaptureMode.STANDARD),
            )

        mock_page.wait_for_function.assert_not_awaited()
        mock_scroll.assert_awaited_once()
        _, kwargs = mock_scroll.call_args
        assert kwargs["pause_time"] == 0.5
        assert kwargs["max_scrolls"] == 5

    async def test_details_page_waits_for_panel_content(self, mock_page):
        """Detail pages (/details/experience/ etc.) call wait_for_function to wait for the panel."""
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Experience\nSoftware Engineer",
                "references": [],
            }
        )
        mock_page.wait_for_function = AsyncMock()
        capture = _capture(mock_page)
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
            ) as mock_scroll,
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            await capture._capture_once(
                "https://www.linkedin.com/in/billgates/details/experience/",
                section_name="experience",
                plan=CapturePlan(CaptureMode.DETAILS),
            )

        mock_page.wait_for_function.assert_awaited_once()
        mock_scroll.assert_awaited_once()
        _, kwargs = mock_scroll.call_args
        assert kwargs["pause_time"] == 0.5
        assert kwargs["max_scrolls"] == 5

    async def test_details_page_consumes_injected_text_policy(self, mock_page):
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": "Experience", "references": []}
        )
        mock_page.wait_for_function = AsyncMock()
        expansion = MagicMock()
        expansion.count = AsyncMock(return_value=0)
        expansion.filter = MagicMock(return_value=expansion)
        mock_page.locator = MagicMock(return_value=expansion)
        detail_text = DetailCaptureTextTable(
            readiness_blocking_prefixes=("Mutated placeholder",),
            expansion_button_pattern=re.compile(r"^Expand entries$"),
            people_pager_pattern=re.compile(r"^Load more people$"),
        )
        session = PageSession(mock_page)
        capture = SectionCapture(
            session,
            PageNavigator(session),
            PageContentReader(session),
            detail_text,
        )

        with (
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
        ):
            await capture._capture_once(
                "https://www.linkedin.com/in/ada/details/experience/",
                section_name="experience",
                plan=CapturePlan(CaptureMode.DETAILS),
            )

        wait_args = mock_page.wait_for_function.await_args
        assert wait_args is not None
        assert "text.startsWith('Mutated placeholder')" in wait_args.args[0]
        expansion.filter.assert_called_once_with(
            has_text=detail_text.expansion_button_pattern
        )

    async def test_job_posting_waits_for_description_before_scrolling(self, mock_page):
        events: list[str] = []
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "About the job\nBuild things",
                "references": [],
            }
        )
        mock_page.wait_for_function = AsyncMock(
            side_effect=lambda *_, **__: events.append("wait")
        )
        capture = _capture(mock_page)
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
                side_effect=lambda *_, **__: events.append("scroll"),
            ) as mock_scroll,
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            result = await capture._capture_once(
                "https://www.linkedin.com/jobs/view/12345/",
                section_name="job_posting",
                plan=CapturePlan(CaptureMode.JOB_POSTING),
            )

        mock_page.wait_for_function.assert_awaited_once_with(
            JOB_POSTING_EN_US.readiness_expression(), timeout=10000
        )
        assert events == ["wait", "scroll"]
        _, kwargs = mock_scroll.call_args
        assert kwargs["pause_time"] == 0.5
        assert kwargs["max_scrolls"] == 5
        assert result.text == "About the job\nBuild things"

    async def test_job_posting_consumes_injected_text_policy(self, mock_page):
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": "Posting", "references": []}
        )
        mock_page.wait_for_function = AsyncMock()
        session = PageSession(mock_page)
        capture = SectionCapture(
            session,
            PageNavigator(session),
            PageContentReader(session),
            job_posting_text=JobPostingTextTable(
                description_headings=("Mutated heading",)
            ),
        )

        with (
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
        ):
            await capture._capture_once(
                "https://www.linkedin.com/jobs/view/12345/",
                section_name="job_posting",
                plan=CapturePlan(CaptureMode.JOB_POSTING),
            )

        wait_args = mock_page.wait_for_function.await_args
        assert wait_args is not None
        assert '["Mutated heading"]' in wait_args.args[0]
        assert "About the job" not in wait_args.args[0]

    async def test_job_posting_timeout_still_extracts_what_rendered(self, mock_page):
        from patchright.async_api import TimeoutError as PlaywrightTimeoutError

        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Software Engineer\nApply",
                "references": [],
            }
        )
        mock_page.wait_for_function = AsyncMock(
            side_effect=PlaywrightTimeoutError("description never appeared")
        )
        capture = _capture(mock_page)
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
            ) as mock_scroll,
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            result = await capture._capture_once(
                "https://www.linkedin.com/jobs/view/12345/",
                section_name="job_posting",
                plan=CapturePlan(CaptureMode.JOB_POSTING),
            )

        mock_page.wait_for_function.assert_awaited_once()
        mock_scroll.assert_awaited_once()
        assert result.text == "Software Engineer\nApply"
        assert result.error is None

    async def test_max_scrolls_override_passed_to_scroll_to_bottom(self, mock_page):
        """Custom max_scrolls on a detail page overrides the default of 5."""
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Experience\nSoftware Engineer",
                "references": [],
            }
        )
        mock_page.wait_for_function = AsyncMock()
        capture = _capture(mock_page)
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
            ) as mock_scroll,
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            await capture._capture_once(
                "https://www.linkedin.com/in/billgates/details/certifications/",
                section_name="certifications",
                plan=CapturePlan(CaptureMode.DETAILS, max_scrolls=20),
            )

        mock_scroll.assert_awaited_once()
        _, kwargs = mock_scroll.call_args
        assert kwargs["max_scrolls"] == 20

    async def test_default_scrolls_without_max_scrolls_override(self, mock_page):
        """Without max_scrolls, detail pages use the default of 5."""
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Experience\nSoftware Engineer",
                "references": [],
            }
        )
        mock_page.wait_for_function = AsyncMock()
        capture = _capture(mock_page)
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
            ) as mock_scroll,
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            await capture._capture_once(
                "https://www.linkedin.com/in/billgates/details/certifications/",
                section_name="certifications",
                plan=CapturePlan(CaptureMode.DETAILS),
            )

        mock_scroll.assert_awaited_once()
        _, kwargs = mock_scroll.call_args
        assert kwargs["max_scrolls"] == 5

    async def test_details_page_clicks_show_more_until_gone(self, mock_page):
        """Detail pages click 'Show more' in a loop until the button disappears."""
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": "text", "references": []}
        )
        mock_page.wait_for_function = AsyncMock()

        show_more = MagicMock()
        # count() returns 1, 1, 0 across iterations — button disappears on 3rd check
        show_more.count = AsyncMock(side_effect=[1, 1, 0])
        show_more.is_visible = AsyncMock(return_value=True)
        show_more.scroll_into_view_if_needed = AsyncMock()
        show_more.click = AsyncMock()
        show_more.first = show_more
        held_in(show_more)
        show_more.filter = MagicMock(return_value=show_more)

        def locator_side_effect(selector):
            if selector == "main button":
                return show_more
            return MagicMock(count=AsyncMock(return_value=0))

        mock_page.locator = MagicMock(side_effect=locator_side_effect)
        capture = _capture(mock_page)

        with (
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
            await capture._capture_once(
                "https://www.linkedin.com/in/billgates/details/certifications/",
                section_name="certifications",
                plan=CapturePlan(CaptureMode.DETAILS),
            )

        assert show_more.click.await_count == 2

    async def test_details_page_show_more_respects_max_scrolls_budget(self, mock_page):
        """When 'Show more' never disappears, loop exits after max_scrolls clicks."""
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": "text", "references": []}
        )
        mock_page.wait_for_function = AsyncMock()

        show_more = MagicMock()
        show_more.count = AsyncMock(return_value=1)  # always present
        show_more.is_visible = AsyncMock(return_value=True)
        show_more.scroll_into_view_if_needed = AsyncMock()
        show_more.click = AsyncMock()
        show_more.first = show_more
        held_in(show_more)
        show_more.filter = MagicMock(return_value=show_more)

        def locator_side_effect(selector):
            if selector == "main button":
                return show_more
            return MagicMock(count=AsyncMock(return_value=0))

        mock_page.locator = MagicMock(side_effect=locator_side_effect)
        capture = _capture(mock_page)

        with (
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
            await capture._capture_once(
                "https://www.linkedin.com/in/billgates/details/experience/",
                section_name="experience",
                plan=CapturePlan(CaptureMode.DETAILS, max_scrolls=3),
            )

        assert show_more.click.await_count == 3

    async def test_details_page_show_more_default_ceiling_is_five_clicks(
        self, mock_page
    ):
        """Without a budget the loop stops at the default ceiling, not later.

        The two neighbouring tests both leave the default unmeasured: one
        scripts the button away after two clicks, the other passes its own
        budget. Lowering the literal has to fail somewhere.
        """
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": "text", "references": []}
        )
        mock_page.wait_for_function = AsyncMock()

        show_more = MagicMock()
        show_more.count = AsyncMock(return_value=1)  # always present
        show_more.is_visible = AsyncMock(return_value=True)
        show_more.scroll_into_view_if_needed = AsyncMock()
        show_more.click = AsyncMock()
        show_more.first = show_more
        held_in(show_more)
        show_more.filter = MagicMock(return_value=show_more)

        def locator_side_effect(selector):
            if selector == "main button":
                return show_more
            return MagicMock(count=AsyncMock(return_value=0))

        mock_page.locator = MagicMock(side_effect=locator_side_effect)
        capture = _capture(mock_page)

        with (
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
            await capture._capture_once(
                "https://www.linkedin.com/in/billgates/details/experience/",
                section_name="experience",
                plan=CapturePlan(CaptureMode.DETAILS),
            )

        assert show_more.click.await_count == 5

    async def test_non_details_page_does_not_click_show_more(self, mock_page):
        """Non-details URLs (main profile, activity) skip the Show more loop."""
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": "text", "references": []}
        )
        mock_page.wait_for_function = AsyncMock()

        show_more = MagicMock()
        show_more.count = AsyncMock(return_value=1)
        show_more.click = AsyncMock()
        show_more.first = show_more
        held_in(show_more)
        show_more.filter = MagicMock(return_value=show_more)

        def locator_side_effect(selector):
            if selector == "main button":
                return show_more
            return MagicMock(count=AsyncMock(return_value=0))

        mock_page.locator = MagicMock(side_effect=locator_side_effect)
        capture = _capture(mock_page)

        with (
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
        ):
            await capture._capture_once(
                "https://www.linkedin.com/in/billgates/",
                section_name="main_profile",
                plan=CapturePlan(CaptureMode.STANDARD),
            )

        show_more.click.assert_not_awaited()

    async def test_activity_page_timeout_proceeds_gracefully(self, mock_page):
        """When activity feed content never loads, extraction proceeds with available text."""
        from patchright.async_api import TimeoutError as PlaywrightTimeoutError

        tab_headers = "All activity\nPosts\nComments\nVideos\nImages"
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": tab_headers, "references": []}
        )
        mock_page.wait_for_function = AsyncMock(
            side_effect=PlaywrightTimeoutError("Timeout")
        )
        capture = _capture(mock_page)
        with (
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
        ):
            result = await capture._capture_once(
                "https://www.linkedin.com/in/billgates/recent-activity/all/",
                section_name="posts",
                plan=CapturePlan(CaptureMode.ACTIVITY),
            )

        # Should return whatever text is available, not crash
        assert result.text == tab_headers


class TestCompanyPeopleExtraction:
    """Tests for company-people plan hydration waits."""

    async def test_waits_for_listing_with_5s_timeout(self, mock_page):
        """Company /people/ pages call wait_for_function so the employee
        listing has hydrated before scroll/extract. Empty/restricted listings
        are common, so the timeout is 5s rather than the 10s pattern shared
        with is_search/is_details."""
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Anthropic\nFollowing\nHome\nAbout\nPeople",
                "references": [],
            }
        )
        mock_page.wait_for_function = AsyncMock()
        capture = _capture(mock_page)
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
            ) as mock_scroll,
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            await capture._capture_once(
                "https://www.linkedin.com/company/anthropicresearch/people/",
                section_name="employees",
                plan=CapturePlan(CaptureMode.COMPANY_PEOPLE),
            )

        mock_page.wait_for_function.assert_awaited_once()
        wait_predicate = mock_page.wait_for_function.call_args[0][0]
        wait_kwargs = mock_page.wait_for_function.call_args.kwargs
        assert "/in/" in wait_predicate
        assert "querySelectorAll" in wait_predicate
        assert wait_kwargs["timeout"] == 5000
        # One scroll to the list's end before looking for the pager, then the
        # read's own scroll.
        assert [c.kwargs["max_scrolls"] for c in mock_scroll.await_args_list] == [1, 5]

    async def test_continues_extraction_on_wait_timeout(self, mock_page):
        """When the hydration wait times out (genuinely empty listing), the
        extractor swallows PlaywrightTimeoutError and still scrolls + extracts
        rather than propagating the error to the caller."""
        from patchright.async_api import TimeoutError as PlaywrightTimeoutError

        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Empty company page",
                "references": [],
            }
        )
        mock_page.wait_for_function = AsyncMock(
            side_effect=PlaywrightTimeoutError("Timeout")
        )
        capture = _capture(mock_page)
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new_callable=AsyncMock,
            ) as mock_scroll,
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ),
        ):
            result = await capture._capture_once(
                "https://www.linkedin.com/company/anthropicresearch/people/",
                section_name="employees",
                plan=CapturePlan(CaptureMode.COMPANY_PEOPLE),
            )

        assert mock_scroll.await_args_list[-1].kwargs["max_scrolls"] == 5
        assert result.text  # non-empty placeholder text from the mock

    @staticmethod
    def _pager(mock_page, count):
        """A "Show more results" double, found as the last matching button.

        ``first`` is a different double, so a loop that clicks the first match
        clicks nothing this test counts. Only the people pager pattern finds
        it: the detail pages' looser pattern finds no button.
        """
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": "text", "references": []}
        )
        mock_page.wait_for_function = AsyncMock()

        show_more = MagicMock()
        show_more.count = count
        show_more.is_visible = AsyncMock(return_value=True)
        show_more.scroll_into_view_if_needed = AsyncMock()
        show_more.click = AsyncMock()
        show_more.last = show_more
        held_in(show_more)

        no_match = MagicMock()
        no_match.count = AsyncMock(return_value=0)
        main_buttons = MagicMock()
        main_buttons.filter = MagicMock(
            side_effect=lambda has_text: (
                show_more
                if has_text is DETAIL_CAPTURE_EN_US.people_pager_pattern
                else no_match
            )
        )

        other = MagicMock()
        other.is_visible = AsyncMock(return_value=True)
        other.scroll_into_view_if_needed = AsyncMock()
        other.click = AsyncMock()
        held_in(other)
        show_more.first = other

        def locator_side_effect(selector):
            if selector == "main button":
                return main_buttons
            return MagicMock(count=AsyncMock(return_value=0))

        mock_page.locator = MagicMock(side_effect=locator_side_effect)
        return show_more, other

    @staticmethod
    async def _read_people(capture, max_scrolls, scroll=None):
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                scroll or AsyncMock(),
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
            return await capture._capture_once(
                "https://www.linkedin.com/company/anthropicresearch/people/",
                section_name="employees",
                plan=CapturePlan(CaptureMode.COMPANY_PEOPLE, max_scrolls=max_scrolls),
            )

    @pytest.mark.parametrize(("max_scrolls", "clicks"), [(None, 5), (3, 3)])
    async def test_clicks_show_more_results_up_to_the_budget(
        self, mock_page, max_scrolls, clicks
    ):
        """The listing grows only through its "Show more results" button
        (issue #1077), so the people page runs the detail pages' click loop,
        bounded by max_scrolls and five clicks without one."""
        show_more, _ = self._pager(mock_page, AsyncMock(return_value=1))

        await self._read_people(_capture(mock_page), max_scrolls)

        assert show_more.click.await_count == clicks

    async def test_clicks_the_last_match_not_the_first(self, mock_page):
        """The pager sits after the list, so it is the last match in main."""
        show_more, other = self._pager(mock_page, AsyncMock(side_effect=[1, 0]))

        await self._read_people(_capture(mock_page), 3)

        assert show_more.click.await_count == 1
        other.click.assert_not_awaited()

    async def test_stops_clicking_once_show_more_results_is_gone(self, mock_page):
        """The end of the listing removes the button, which ends the loop with
        nothing to report."""
        show_more, _ = self._pager(mock_page, AsyncMock(side_effect=[1, 1, 0, 0]))

        result = await self._read_people(_capture(mock_page), 10)

        assert show_more.click.await_count == 2
        assert result.error is None

    async def test_reports_an_incomplete_list_when_the_budget_ends_first(
        self, mock_page
    ):
        """A pager still shown after the last click means more people exist."""
        show_more, _ = self._pager(mock_page, AsyncMock(return_value=1))

        result = await self._read_people(_capture(mock_page), 2)

        assert show_more.click.await_count == 2
        assert result.text == "text"
        assert result.error is not None
        assert result.error["error_type"] == "list_incomplete"
        assert "max_scrolls" in result.error["error_message"]

    @pytest.mark.parametrize("timed_out", [False, True])
    async def test_a_failed_click_with_the_pager_still_shown_is_incomplete(
        self, mock_page, timed_out
    ):
        """A click that fails ends the loop early, and the pager still shown
        means the list did not end."""
        from patchright.async_api import TimeoutError as PlaywrightTimeoutError

        failure = PlaywrightTimeoutError("Timeout") if timed_out else RuntimeError()
        show_more, _ = self._pager(mock_page, AsyncMock(return_value=1))
        show_more.click = AsyncMock(side_effect=failure)

        result = await self._read_people(_capture(mock_page), 5)

        assert result.error is not None
        assert result.error["error_type"] == "list_incomplete"

    async def test_a_hidden_pager_after_the_last_click_is_not_incomplete(
        self, mock_page
    ):
        """A pager left hidden in the DOM after the final batch is not one."""
        show_more, _ = self._pager(mock_page, AsyncMock(return_value=1))
        show_more.is_visible = AsyncMock(side_effect=[True, True, False])

        result = await self._read_people(_capture(mock_page), 2)

        assert show_more.click.await_count == 2
        assert result.error is None

    @pytest.mark.parametrize("failing", ["count", "is_visible"])
    async def test_a_failed_final_pager_check_is_incomplete(self, mock_page, failing):
        """A check that cannot read the pager cannot claim the list ended."""
        show_more, _ = self._pager(mock_page, AsyncMock(return_value=1))
        setattr(
            show_more,
            failing,
            AsyncMock(side_effect=[1 if failing == "count" else True, RuntimeError()]),
        )

        result = await self._read_people(_capture(mock_page), 1)

        assert show_more.click.await_count == 1
        assert result.error is not None
        assert result.error["error_type"] == "list_incomplete"

    async def test_scrolls_to_the_end_before_looking_for_the_pager(self, mock_page):
        """A pager that renders only once the list is scrolled to its end is
        still found and clicked."""
        scroll = AsyncMock()

        async def count():
            return 1 if scroll.await_count else 0

        show_more, _ = self._pager(mock_page, AsyncMock(side_effect=count))
        show_more.click = AsyncMock(
            side_effect=lambda **_: setattr(
                show_more, "count", AsyncMock(return_value=0)
            )
        )

        await self._read_people(_capture(mock_page), 3, scroll)

        assert show_more.click.await_count == 1

    async def test_a_pager_shown_by_the_final_scroll_is_incomplete(self, mock_page):
        """The read's own scroll can bring back a pager the loop saw gone, so
        the pager is checked after that scroll."""
        scroll = AsyncMock()

        async def count():
            last = scroll.await_args
            return 1 if last and last.kwargs["max_scrolls"] != 1 else 0

        show_more, _ = self._pager(mock_page, AsyncMock(side_effect=count))

        result = await self._read_people(_capture(mock_page), 3, scroll)

        show_more.click.assert_not_awaited()
        assert result.error is not None
        assert result.error["error_type"] == "list_incomplete"

    async def test_a_failed_check_after_the_list_ended_is_not_incomplete(
        self, mock_page
    ):
        """Once the loop saw the pager gone, only a pager found again marks the
        list incomplete, not a final check that fails."""
        show_more, _ = self._pager(
            mock_page, AsyncMock(side_effect=[1, 0, RuntimeError()])
        )

        result = await self._read_people(_capture(mock_page), 5)

        assert show_more.click.await_count == 1
        assert result.error is None


class TestSearchResultsExtraction:
    """Tests for search-results plan wait behavior."""

    async def test_search_results_page_waits_for_content(self, mock_page):
        """Search results URLs should call wait_for_function to wait for content."""
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Search results for John Doe. " * 10,
                "references": [],
            }
        )
        mock_page.wait_for_function = AsyncMock()
        capture = _capture(mock_page)
        with (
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
        ):
            result = await capture._capture_once(
                "https://www.linkedin.com/search/results/people/?keywords=John+Doe",
                section_name="search_results",
                plan=CapturePlan(CaptureMode.SEARCH_RESULTS),
            )

        mock_page.wait_for_function.assert_awaited_once()
        assert len(result.text) > 100

    async def test_non_search_page_does_not_wait_for_search_content(self, mock_page):
        """Non-search URLs should not trigger the search results wait."""
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": "Profile text", "references": []}
        )
        mock_page.wait_for_function = AsyncMock()
        capture = _capture(mock_page)
        with (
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
        ):
            await capture._capture_once(
                "https://www.linkedin.com/in/billgates/",
                section_name="main_profile",
                plan=CapturePlan(CaptureMode.STANDARD),
            )

        mock_page.wait_for_function.assert_not_awaited()

    async def test_search_results_timeout_proceeds_gracefully(self, mock_page):
        """When search results never load, extraction proceeds with available text."""
        from patchright.async_api import TimeoutError as PlaywrightTimeoutError

        placeholder = "Search results for John Doe. No results found"
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": placeholder, "references": []}
        )
        mock_page.wait_for_function = AsyncMock(
            side_effect=PlaywrightTimeoutError("Timeout")
        )
        capture = _capture(mock_page)
        with (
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
        ):
            result = await capture._capture_once(
                "https://www.linkedin.com/search/results/people/?keywords=John+Doe",
                section_name="search_results",
                plan=CapturePlan(CaptureMode.SEARCH_RESULTS),
            )

        assert result.text == placeholder


class TestPostPermalinkCapture:
    """Tests for the POST_PERMALINKS payload-capture plan."""

    CONTENT_URL = "https://www.linkedin.com/search/results/content/?keywords=policy"

    @staticmethod
    def _response(*, body, content_type="application/vnd.linkedin.normalized+json"):
        response = MagicMock()
        response.url = "https://www.linkedin.com/voyager/api/graphql"
        response.headers = {"content-type": content_type}
        response.body = AsyncMock(
            side_effect=body if isinstance(body, BaseException) else None,
            return_value=None if isinstance(body, BaseException) else body,
        )
        return response

    @staticmethod
    def _page_with_listeners(mock_page, root_references):
        ops: list[tuple[str, str | None]] = []
        listeners: dict[str, list] = {}

        def _on(event, callback):
            ops.append(("listener.add", event))
            listeners.setdefault(event, []).append(callback)

        def _remove(event, callback):
            ops.append(("listener.remove", event))
            listeners[event].remove(callback)

        mock_page.on = MagicMock(side_effect=_on)
        mock_page.remove_listener = MagicMock(side_effect=_remove)
        mock_page.goto = AsyncMock(
            side_effect=lambda *a, **k: ops.append(("navigate", None))
        )
        mock_page.wait_for_function = AsyncMock()
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Search result " * 30,
                "references": root_references,
            }
        )
        return ops, listeners

    @staticmethod
    @contextmanager
    def _quiet_patches(scroll):
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.scroll_to_bottom",
                new=scroll,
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
            yield

    def test_content_tab_url_selects_post_permalink_mode(self):
        plan = capture_plan_for_url(self.CONTENT_URL)
        assert CaptureMode.POST_PERMALINKS in plan.mode
        assert CaptureMode.SEARCH_RESULTS in plan.mode

    def test_people_tab_url_does_not_select_post_permalink_mode(self):
        plan = capture_plan_for_url(
            "https://www.linkedin.com/search/results/people/?keywords=ada"
        )
        assert CaptureMode.POST_PERMALINKS not in plan.mode

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.linkedin.com/company/example-co/posts/",
            "https://www.linkedin.com/company/example-co/posts/?viewAsMember=true",
            "https://www.linkedin.com/in/jane-doe/recent-activity/all/",
            "https://www.linkedin.com/in/jane-doe/recent-activity/shares/",
        ],
    )
    def test_posts_listing_urls_select_post_permalink_mode(self, url):
        # Posts pages render no permalink anchor per post (issue #788).
        plan = capture_plan_for_url(url)
        assert CaptureMode.POST_PERMALINKS in plan.mode
        assert CaptureMode.ACTIVITY in plan.mode

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.linkedin.com/company/example-co/about/",
            "https://www.linkedin.com/company/example-co/",
            "https://www.linkedin.com/in/jane-doe/",
            "https://www.linkedin.com/in/jane-doe/details/experience/",
        ],
    )
    def test_non_posts_pages_do_not_select_post_permalink_mode(self, url):
        assert CaptureMode.POST_PERMALINKS not in capture_plan_for_url(url).mode

    async def test_company_posts_page_appends_captured_permalinks(self, mock_page):
        url = "https://www.linkedin.com/company/example-co/posts/?viewAsMember=true"
        _ops, listeners = self._page_with_listeners(
            mock_page,
            [{"href": "https://www.linkedin.com/company/example-co/", "text": "Co"}],
        )
        response = self._response(
            body=(
                b'{"postSlugUrl":"https://www.linkedin.com/posts/example-co_launch-'
                b'activity-1234567890-ab"}'
            )
        )

        async def scroll(*args, **kwargs):
            for callback in list(listeners["response"]):
                callback(response)

        capture = _capture(mock_page)
        with self._quiet_patches(scroll):
            result = await capture.capture(
                url, "posts", capture_plan_for_url(url, max_scrolls=2)
            )

        assert [ref["url"] for ref in result.references] == [
            "/company/example-co/",
            "/posts/example-co_launch-activity-1234567890-ab",
        ]
        assert result.references[1]["kind"] == "feed_post"
        assert result.references[1]["context"] == "posts"

    async def test_listener_installs_before_navigation_and_captures_both_forms(
        self, mock_page
    ):
        ops, listeners = self._page_with_listeners(
            mock_page,
            [{"href": "https://www.linkedin.com/in/ada/", "text": "Ada"}],
        )
        response = self._response(
            body=(
                b'{"postSlugUrl":"https://www.linkedin.com/posts/alice_x-ugcPost-'
                b'1234567890-z","urn":"urn:li:ugcPost:7505583248597512192"}'
            )
        )

        async def scroll(*args, **kwargs):
            for callback in list(listeners["response"]):
                callback(response)

        capture = _capture(mock_page)
        with self._quiet_patches(scroll):
            result = await capture.capture(
                self.CONTENT_URL,
                "search_results",
                CapturePlan(
                    CaptureMode.SEARCH_RESULTS | CaptureMode.POST_PERMALINKS,
                    max_scrolls=2,
                ),
            )

        # The initial document response is only seen when the listener was
        # installed before the navigation itself. Navigation registers its
        # own framenavigated listener, so only the response event is ours.
        response_ops = [op for op in ops if op[1] == "response"]
        assert response_ops == [
            ("listener.add", "response"),
            ("listener.remove", "response"),
        ]
        assert ops.index(("listener.add", "response")) < ops.index(("navigate", None))
        assert ops.index(("navigate", None)) < ops.index(
            ("listener.remove", "response")
        )
        urls = [ref["url"] for ref in result.references]
        assert urls == [
            "/in/ada/",
            "/posts/alice_x-ugcPost-1234567890-z",
            "/feed/update/urn:li:ugcPost:7505583248597512192/",
        ]
        assert result.references[1]["kind"] == "feed_post"
        assert result.references[1]["context"] == "search_results"

    async def test_binary_responses_are_never_read(self, mock_page):
        ops, listeners = self._page_with_listeners(mock_page, [])
        response = self._response(
            body=AssertionError("binary response body must not be read"),
            content_type="image/png",
        )

        async def scroll(*args, **kwargs):
            for callback in list(listeners["response"]):
                callback(response)

        capture = _capture(mock_page)
        with self._quiet_patches(scroll):
            result = await capture.capture(
                self.CONTENT_URL,
                "search_results",
                CapturePlan(
                    CaptureMode.SEARCH_RESULTS | CaptureMode.POST_PERMALINKS,
                    max_scrolls=2,
                ),
            )

        response_ops = [op for op in ops if op[1] == "response"]
        assert response_ops == [
            ("listener.add", "response"),
            ("listener.remove", "response"),
        ]
        response.body.assert_not_awaited()
        assert result.references == []

    async def test_failed_response_body_degrades_to_dom_references(self, mock_page):
        ops, listeners = self._page_with_listeners(
            mock_page,
            [{"href": "https://www.linkedin.com/in/ada/", "text": "Ada"}],
        )
        response = self._response(body=RuntimeError("body unavailable"))

        async def scroll(*args, **kwargs):
            for callback in list(listeners["response"]):
                callback(response)

        capture = _capture(mock_page)
        with self._quiet_patches(scroll):
            result = await capture.capture(
                self.CONTENT_URL,
                "search_results",
                CapturePlan(
                    CaptureMode.SEARCH_RESULTS | CaptureMode.POST_PERMALINKS,
                    max_scrolls=2,
                ),
            )

        urls = [ref["url"] for ref in result.references]
        assert urls == ["/in/ada/"]

    async def test_people_search_plan_never_installs_the_listener(self, mock_page):
        ops, _listeners = self._page_with_listeners(mock_page, [])
        capture = _capture(mock_page)
        with self._quiet_patches(AsyncMock()):
            result = await capture.capture(
                "https://www.linkedin.com/search/results/people/?keywords=ada",
                "search_results",
                CapturePlan(CaptureMode.SEARCH_RESULTS, max_scrolls=2),
            )

        assert [op for op in ops if op[1] == "response"] == []
        assert result.references == []

    async def test_a_rate_limit_retry_drops_the_first_attempt_urls(self, mock_page):
        noise = (
            "More profiles for you\n\n"
            "You've approached your profile search limit\n\n"
            "About\nAccessibility\nTalent Solutions"
        )
        ops, listeners = self._page_with_listeners(mock_page, [])
        first = self._response(body=b'{"urn":"urn:li:ugcPost:7505583248597512192"}')
        stale = self._response(body=b'{"urn":"urn:li:ugcPost:7700000000000000000"}')
        second = self._response(body=b'{"urn":"urn:li:ugcPost:7600000000000000000"}')
        responses = [first, second]
        seen_handlers: list = []
        reads = [
            {"source": "root", "text": noise, "references": []},
            {
                "source": "root",
                "text": "Search result " * 30,
                "references": [],
            },
        ]

        async def scroll(*args, **kwargs):
            seen_handlers.extend(listeners.get("response", []))
            for callback in list(listeners["response"]):
                callback(responses.pop(0))

        async def evaluate(script, *args, **kwargs):
            if "MAX_REFERENCE_ANCHORS" not in script:
                return None
            return reads.pop(0)

        async def sleep_during_backoff(_seconds):
            # Call the first-attempt handler even if the page unsubscribed it.
            # Disarm must ignore this; unsubscribe alone is not the assertion.
            for callback in seen_handlers:
                callback(stale)

        mock_page.evaluate = AsyncMock(side_effect=evaluate)
        capture = _capture(mock_page)
        with (
            self._quiet_patches(scroll),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new=sleep_during_backoff,
            ),
        ):
            result = await capture.capture(
                self.CONTENT_URL,
                "search_results",
                CapturePlan(
                    CaptureMode.SEARCH_RESULTS | CaptureMode.POST_PERMALINKS,
                    max_scrolls=2,
                ),
            )

        urls = [ref["url"] for ref in result.references]
        assert urls == ["/feed/update/urn:li:ugcPost:7600000000000000000/"]
        assert "/feed/update/urn:li:ugcPost:7505583248597512192/" not in urls
        assert "/feed/update/urn:li:ugcPost:7700000000000000000/" not in urls
        assert ops.count(("navigate", None)) == 2

    async def test_ready_response_is_collected_while_other_bodies_stall(
        self, mock_page
    ):
        listener = capture_module._PermalinkResponseListener(mock_page)
        never_finishes = asyncio.Event()

        async def blocked_body() -> bytes:
            await never_finishes.wait()
            return b""

        listener.install()
        try:
            for _ in range(16):
                slow = self._response(body=b"")
                slow.body = AsyncMock(side_effect=blocked_body)
                listener._handle_response(slow)
            ready = self._response(body=b'{"urn":"urn:li:ugcPost:7505583248597512192"}')
            listener._handle_response(ready)

            await listener.drain_ready(timeout=0.1)

            assert listener.snapshot_paths() == [
                "/feed/update/urn:li:ugcPost:7505583248597512192/"
            ]
        finally:
            listener.remove()
            never_finishes.set()
            await listener.drain()

    async def test_slow_body_does_not_stall_later_drains_and_stays_eligible(
        self, mock_page, monkeypatch
    ):
        listener = capture_module._PermalinkResponseListener(mock_page)
        monkeypatch.setattr(listener, "_SLOW_READ_WAIT_CAP", 0.02)
        finish_slow = asyncio.Event()

        async def slow_body() -> bytes:
            await finish_slow.wait()
            return b'{"urn":"urn:li:ugcPost:7505583248597512192"}'

        response = self._response(body=b"")
        response.body = AsyncMock(side_effect=slow_body)
        listener.install()
        try:
            listener._handle_response(response)
            await asyncio.sleep(0.04)

            # Past the wait cap, mid-scroll drain_ready must return immediately
            # without cancelling the slow download.
            for _ in range(2):
                await asyncio.wait_for(listener.drain_ready(timeout=5.0), timeout=0.1)
            assert len(listener._pending) == 1

            finish_slow.set()
            assert await listener.collect() == [
                "/feed/update/urn:li:ugcPost:7505583248597512192/",
            ]
            assert listener._pending == []
        finally:
            listener.remove()
            finish_slow.set()
            await listener.drain()

    async def test_in_flight_reads_are_done_when_capture_returns(self, mock_page):
        _ops, listeners = self._page_with_listeners(mock_page, [])
        created: list[asyncio.Task[None]] = []
        real_create = capture_module.asyncio.create_task

        def tracking_create(coro, **kwargs):
            task = real_create(coro, **kwargs)
            created.append(task)
            return task

        hang = asyncio.Event()

        async def hanging_body():
            # Must not use asyncio.sleep: _quiet_patches replaces that name
            # on the shared asyncio module, so a sleep(60) returns immediately.
            await hang.wait()
            return b'{"urn":"urn:li:ugcPost:7505583248597512192"}'

        response = self._response(body=b"")
        response.body = hanging_body

        async def scroll(*args, **kwargs):
            for callback in list(listeners["response"]):
                callback(response)

        capture = _capture(mock_page)
        with (
            self._quiet_patches(scroll),
            patch.object(
                capture_module._PermalinkResponseListener,
                "_READ_DRAIN_TIMEOUT",
                0.05,
            ),
            patch.object(
                capture_module._PermalinkResponseListener,
                "_CANCEL_DRAIN_TIMEOUT",
                0.05,
            ),
            patch.object(capture_module.asyncio, "create_task", tracking_create),
        ):
            await capture.capture(
                self.CONTENT_URL,
                "search_results",
                CapturePlan(
                    CaptureMode.SEARCH_RESULTS | CaptureMode.POST_PERMALINKS,
                    max_scrolls=2,
                ),
            )

        assert created
        assert all(task.done() for task in created)

    async def test_removal_failure_is_logged_without_rearming_or_losing_output(
        self, mock_page, caplog
    ):
        first = self._response(body=b'{"urn":"urn:li:ugcPost:7505583248597512192"}')
        stale = self._response(body=b'{"urn":"urn:li:ugcPost:7600000000000000000"}')
        mock_page.remove_listener = MagicMock(
            side_effect=RuntimeError("listener already gone")
        )
        listener = capture_module._PermalinkResponseListener(mock_page)
        listener.install()
        listener._handle_response(first)
        await asyncio.sleep(0)

        with caplog.at_level(logging.DEBUG, logger=capture_module.__name__):
            listener.remove()
            # The browser may still call the registered object after failed
            # removal. Disarming, rather than successful unsubscribe, rejects it.
            listener._handle_response(stale)
            await listener.drain()

        assert await listener.collect() == [
            "/feed/update/urn:li:ugcPost:7505583248597512192/"
        ]
        stale.body.assert_not_awaited()
        records = [
            record
            for record in caplog.records
            if record.message == "Failed to remove permalink response listener"
        ]
        assert len(records) == 1
        assert records[0].exc_info is not None

    async def test_successful_removal_emits_no_cleanup_failure(self, mock_page, caplog):
        listener = capture_module._PermalinkResponseListener(mock_page)
        listener.install()

        with caplog.at_level(logging.DEBUG, logger=capture_module.__name__):
            listener.remove()
            await listener.drain()

        mock_page.remove_listener.assert_called_once_with(
            "response", listener._handle_response
        )
        assert "Failed to remove permalink response listener" not in caplog.text

    async def test_response_arrival_and_drain_release_completed_tasks(self, mock_page):
        listener = capture_module._PermalinkResponseListener(mock_page)
        listener.install()
        first = self._response(body=b'"urn:li:activity:7505583248597512192"')
        second = self._response(body=b'"urn:li:activity:7600000000000000000"')

        listener._handle_response(first)
        await asyncio.wait(listener._pending)
        listener._handle_response(second)

        assert len(listener._pending) == 1
        assert not listener._pending[0].done()
        await listener.drain_ready()

        assert listener._pending == []
        assert listener.captured_count() == 2
        assert listener.snapshot_paths() == [
            "/feed/update/urn:li:activity:7505583248597512192/",
            "/feed/update/urn:li:activity:7600000000000000000/",
        ]

    async def test_drain_ready_retrieves_exceptions(self, mock_page, monkeypatch):
        listener = capture_module._PermalinkResponseListener(mock_page)
        listener.install()
        reports = []
        loop = asyncio.get_running_loop()

        def bad_payload(_text, *, preserve_order=False):
            raise ValueError("bad payload")

        monkeypatch.setattr(capture_module, "permalink_paths_from_payload", bad_payload)
        old_handler = loop.get_exception_handler()
        loop.set_exception_handler(lambda _loop, context: reports.append(context))
        try:
            listener._handle_response(self._response(body=b"payload"))
            await listener.drain_ready()
            await asyncio.sleep(0)
        finally:
            loop.set_exception_handler(old_handler)

        assert listener._pending == []
        assert reports == []


class TestExtractOverlay:
    """Tests for the dialog read behind /overlay/contact-info/."""

    OVERLAY_URL = "https://www.linkedin.com/in/testuser/overlay/contact-info/"
    NOISE_ONLY = (
        "More profiles for you\n\n"
        "You've approached your profile search limit\n\n"
        "About\nAccessibility\nTalent Solutions"
    )

    async def test_the_dialog_is_read_and_never_dismissed(self, mock_page):
        """The contact-info overlay *is* the modal.

        Dismissing it would destroy the content before the read. Only the two
        overlay roots are offered, in priority order; ``main`` is the profile
        underneath and never an overlay root (#1094).
        """
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Email\nada@example.com",
                "references": [],
            }
        )
        capture = _capture(mock_page)

        with (
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.handle_modal_close",
                new_callable=AsyncMock,
                return_value=False,
            ) as modal,
        ):
            result = await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

        assert result.text == "Email\nada@example.com"
        modal.assert_not_awaited()
        mock_page.wait_for_selector.assert_awaited_once_with(
            "dialog[open], .artdeco-modal__content"
        )
        await_args = mock_page.evaluate.await_args
        assert await_args is not None
        assert await_args.args[1] == {
            "selectors": ["dialog[open]", ".artdeco-modal__content"]
        }

    async def test_a_noise_only_overlay_is_read_again_after_the_backoff(
        self, mock_page
    ):
        reads = [
            {"source": "root", "text": self.NOISE_ONLY, "references": []},
            {"source": "root", "text": "Email\nada@example.com", "references": []},
        ]

        async def read_or_pass_through(script, *args, **kwargs):
            # Keyed on the program rather than on the call count: the
            # navigation lifecycle evaluates scripts of its own, and a bare
            # sequence would hand one of those the overlay's second read.
            if "MAX_REFERENCE_ANCHORS" not in script:
                return None
            return reads.pop(0)

        mock_page.evaluate = AsyncMock(side_effect=read_or_pass_through)
        capture = _capture(mock_page)

        with (
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ) as sleep,
        ):
            result = await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

        assert result.text == "Email\nada@example.com"
        assert mock_page.goto.await_count == 2
        sleep.assert_awaited_once_with(RATE_LIMIT_RETRY_DELAY)

    async def test_a_noise_only_retry_reports_the_rate_limit_sentinel(self, mock_page):
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": self.NOISE_ONLY, "references": []}
        )
        capture = _capture(mock_page)

        with (
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ),
        ):
            result = await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

        assert result.text == RATE_LIMITED_SECTION_TEXT
        assert mock_page.goto.await_count == 2

    async def test_an_overlay_failure_is_isolated_into_a_section_error(self, mock_page):
        mock_page.goto = AsyncMock(side_effect=Exception("Network error"))
        capture = _capture(mock_page)

        with patch(
            "linkedin_mcp_server.linkedin.capture.build_issue_diagnostics",
            return_value={"issue_template_path": "/tmp/issue.md"},
        ) as diagnostics:
            result = await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

        assert result.text == ""
        assert result.error == {"issue_template_path": "/tmp/issue.md"}
        assert diagnostics.call_args.kwargs["context"] == "extract_overlay"


OVERLAY_ROOTS: tuple[str, ...] = ("dialog[open]", ".artdeco-modal__content")
MAIN_ROOT: tuple[str, ...] = ("main",)


def _raw_anchor(href: str, text: str) -> dict:
    """One anchor as the shared root read reports it."""
    return {
        "href": href,
        "text": text,
        "aria_label": "",
        "title": "",
        "heading": "",
        "in_article": False,
        "in_nav": False,
        "in_footer": False,
    }


class _RootReads:
    """Answer the shared root read per selector list, in call order.

    Keyed on the program and its selectors rather than on the call count: the
    navigation lifecycle evaluates scripts of its own, and a bare sequence
    would hand one of those a root read.
    """

    def __init__(self, answers: dict[tuple[str, ...], list[dict]]):
        self._answers = {key: list(value) for key, value in answers.items()}
        self.calls: list[tuple[str, ...]] = []

    async def read(self, script, *args, **kwargs):
        if "MAX_REFERENCE_ANCHORS" not in script:
            return None
        selectors = tuple(args[0]["selectors"])
        self.calls.append(selectors)
        return self._answers[selectors].pop(0)


class TestMissingOverlayRoot:
    """No overlay root means no contact content, never the page underneath."""

    OVERLAY_URL = "https://www.linkedin.com/in/testuser/overlay/contact-info/"
    NOISE_ONLY = TestExtractOverlay.NOISE_ONLY
    PROFILE_TEXT = "Ada Lovelace\nAnalyst at Engines Ltd\nExperience\nEngines Ltd"
    PROFILE_ANCHOR = _raw_anchor(
        "https://www.linkedin.com/in/someone-else/", "Someone else"
    )
    MISSING_ROOT = {
        "error_type": "OverlayRootNotFoundError",
        "error_message": (
            "No overlay root (dialog[open] or .artdeco-modal__content) matched "
            "on https://www.linkedin.com/in/testuser/overlay/contact-info/; no "
            "underlying-page text or links were returned for contact_info"
        ),
    }

    @staticmethod
    def body(text: str, references: list[dict] | None = None) -> dict:
        return {"source": "body", "text": text, "references": references or []}

    @staticmethod
    def root(text: str, references: list[dict] | None = None) -> dict:
        return {"source": "root", "text": text, "references": references or []}

    @contextmanager
    def browser_boundaries(self):
        """Patch the rate-limit read and the backoff; refuse diagnostics.

        A missing root is an expected outcome, so it must never depend on
        writing an issue note: that write can fail, and its failure would
        escape the section.
        """
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                new_callable=AsyncMock,
            ) as sleep,
            patch(
                "linkedin_mcp_server.linkedin.capture.build_issue_diagnostics",
                side_effect=PermissionError("diagnostic directory is unwritable"),
            ) as diagnostics,
        ):
            yield sleep, diagnostics

    async def test_body_content_is_refused_as_a_section_error(self, mock_page, caplog):
        reads = _RootReads(
            {
                OVERLAY_ROOTS: [self.body(self.PROFILE_TEXT, [self.PROFILE_ANCHOR])],
                MAIN_ROOT: [self.root(self.PROFILE_TEXT, [self.PROFILE_ANCHOR])],
            }
        )
        mock_page.evaluate = AsyncMock(side_effect=reads.read)
        capture = _capture(mock_page)

        with (
            self.browser_boundaries() as (sleep, diagnostics),
            caplog.at_level(logging.WARNING, logger=capture_module.__name__),
        ):
            result = await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

        assert result.text == ""
        assert result.references == []
        assert result.error == self.MISSING_ROOT
        assert reads.calls == [OVERLAY_ROOTS, MAIN_ROOT]
        assert mock_page.goto.await_count == 1
        sleep.assert_not_awaited()
        diagnostics.assert_not_called()
        warnings = [r for r in caplog.records if r.name == capture_module.__name__]
        assert len(warnings) == 1

    @pytest.mark.parametrize("body_text", ["", "  \n "], ids=["empty", "blank"])
    @pytest.mark.parametrize("main_text", ["", "  \n "], ids=["no-main", "blank-main"])
    async def test_an_empty_body_is_not_an_empty_overlay(
        self, mock_page, body_text, main_text
    ):
        reads = _RootReads(
            {
                OVERLAY_ROOTS: [self.body(body_text)],
                MAIN_ROOT: [self.body(main_text)],
            }
        )
        mock_page.evaluate = AsyncMock(side_effect=reads.read)
        capture = _capture(mock_page)

        with self.browser_boundaries():
            result = await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

        assert result.error == self.MISSING_ROOT
        assert result.text == ""

    @pytest.mark.parametrize("root_text", ["", "  \n "], ids=["empty", "blank"])
    async def test_an_empty_accepted_root_is_empty_without_an_error(
        self, mock_page, root_text
    ):
        reads = _RootReads({OVERLAY_ROOTS: [self.root(root_text)]})
        mock_page.evaluate = AsyncMock(side_effect=reads.read)
        capture = _capture(mock_page)

        with self.browser_boundaries():
            result = await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

        assert result == ExtractedSection(text="", references=[])
        assert reads.calls == [OVERLAY_ROOTS]

    @pytest.mark.parametrize(
        "source",
        [{}, {"source": None}, {"source": "main"}, {"source": "Root"}],
        ids=["missing", "null", "unexpected", "wrong-case"],
    )
    @pytest.mark.parametrize(
        "text", ["Email\nada@example.com", ""], ids=["content", "empty"]
    )
    async def test_an_unknown_source_fails_closed_without_a_second_read(
        self, mock_page, source, text
    ):
        """Only ``root`` authorizes content, and only ``body`` earns the check.

        Anything else is neither a matched overlay nor a confirmed miss, so it
        is refused before the empty-text branch could call it an empty overlay.
        """
        primary = {"text": text, "references": [self.PROFILE_ANCHOR], **source}
        # The main answer exists only so that a stray heuristic read is caught
        # by the call assertion rather than by a missing stub.
        reads = _RootReads(
            {
                OVERLAY_ROOTS: [primary],
                MAIN_ROOT: [self.root(self.PROFILE_TEXT, [self.PROFILE_ANCHOR])],
            }
        )
        mock_page.evaluate = AsyncMock(side_effect=reads.read)
        capture = _capture(mock_page)

        with self.browser_boundaries():
            result = await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

        assert result.text == ""
        assert result.references == []
        assert result.error == self.MISSING_ROOT
        assert reads.calls == [OVERLAY_ROOTS]

    async def test_noise_only_main_under_a_missing_root_is_the_throttle_sentinel(
        self, mock_page
    ):
        """Navigation text ahead of a noise-only ``main`` is the old throttle shape.

        The heuristic used to read ``main`` when no dialog matched. Classifying
        the whole body instead would see the navigation text and miss it.
        """
        page_text = "Home\nMy Network\n" + self.NOISE_ONLY
        noise_anchor = _raw_anchor("https://www.linkedin.com/in/sidebar/", "Sidebar")
        reads = _RootReads(
            {
                OVERLAY_ROOTS: [self.body(page_text, [noise_anchor])] * 2,
                MAIN_ROOT: [self.root(self.NOISE_ONLY, [noise_anchor])] * 2,
            }
        )
        mock_page.evaluate = AsyncMock(side_effect=reads.read)
        capture = _capture(mock_page)

        with self.browser_boundaries() as (sleep, diagnostics):
            result = await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

        assert result == ExtractedSection(text=RATE_LIMITED_SECTION_TEXT, references=[])
        assert reads.calls == [OVERLAY_ROOTS, MAIN_ROOT] * 2
        assert mock_page.goto.await_count == 2
        sleep.assert_awaited_once_with(RATE_LIMIT_RETRY_DELAY)
        diagnostics.assert_not_called()

    async def test_noise_ahead_of_a_substantive_main_is_not_a_throttle(self, mock_page):
        page_text = self.NOISE_ONLY + "\n" + self.PROFILE_TEXT
        reads = _RootReads(
            {
                # Twice, so a wrongly retried read fails on its assertions.
                OVERLAY_ROOTS: [self.body(page_text, [self.PROFILE_ANCHOR])] * 2,
                MAIN_ROOT: [self.root(self.PROFILE_TEXT, [self.PROFILE_ANCHOR])] * 2,
            }
        )
        mock_page.evaluate = AsyncMock(side_effect=reads.read)
        capture = _capture(mock_page)

        with self.browser_boundaries() as (sleep, _diagnostics):
            result = await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

        assert result.error == self.MISSING_ROOT
        assert result.references == []
        assert mock_page.goto.await_count == 1
        sleep.assert_not_awaited()

    async def test_a_throttled_miss_then_a_real_overlay_returns_the_overlay(
        self, mock_page
    ):
        overlay_anchor = _raw_anchor(
            "https://www.linkedin.com/in/overlay-only/", "Overlay profile"
        )
        reads = _RootReads(
            {
                OVERLAY_ROOTS: [
                    self.body(self.NOISE_ONLY),
                    self.root("Email\nada@example.com", [overlay_anchor]),
                ],
                MAIN_ROOT: [self.root(self.NOISE_ONLY, [self.PROFILE_ANCHOR])],
            }
        )
        mock_page.evaluate = AsyncMock(side_effect=reads.read)
        capture = _capture(mock_page)

        with self.browser_boundaries() as (sleep, _diagnostics):
            result = await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

        assert result.text == "Email\nada@example.com"
        assert [reference["url"] for reference in result.references] == [
            "/in/overlay-only/"
        ]
        assert result.error is None
        assert mock_page.goto.await_count == 2
        sleep.assert_awaited_once_with(RATE_LIMIT_RETRY_DELAY)

    async def test_a_throttled_miss_then_an_ordinary_miss_stops_after_one_retry(
        self, mock_page
    ):
        reads = _RootReads(
            {
                OVERLAY_ROOTS: [
                    self.body(self.NOISE_ONLY),
                    self.body(self.PROFILE_TEXT, [self.PROFILE_ANCHOR]),
                ],
                MAIN_ROOT: [
                    self.root(self.NOISE_ONLY),
                    self.root(self.PROFILE_TEXT, [self.PROFILE_ANCHOR]),
                ],
            }
        )
        mock_page.evaluate = AsyncMock(side_effect=reads.read)
        capture = _capture(mock_page)

        with self.browser_boundaries() as (sleep, diagnostics):
            result = await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

        assert result.error == self.MISSING_ROOT
        assert result.references == []
        assert mock_page.goto.await_count == 2
        sleep.assert_awaited_once_with(RATE_LIMIT_RETRY_DELAY)
        diagnostics.assert_not_called()

    async def test_a_rate_limit_error_still_propagates(self, mock_page):
        from linkedin_mcp_server.core.exceptions import RateLimitError

        capture = _capture(mock_page)
        with (
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
                side_effect=RateLimitError("Rate limited", suggested_wait_time=30),
            ),
            pytest.raises(RateLimitError),
        ):
            await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

    async def test_a_failing_throttle_read_keeps_the_generic_diagnostics(
        self, mock_page
    ):
        async def evaluate(script, *args, **kwargs):
            if "MAX_REFERENCE_ANCHORS" not in script:
                return None
            if args[0]["selectors"] == list(MAIN_ROOT):
                raise RuntimeError("Execution context was destroyed")
            return self.body(self.PROFILE_TEXT)

        mock_page.evaluate = AsyncMock(side_effect=evaluate)
        capture = _capture(mock_page)

        with (
            patch(
                "linkedin_mcp_server.linkedin.session.detect_rate_limit",
                new_callable=AsyncMock,
            ),
            patch(
                "linkedin_mcp_server.linkedin.capture.build_issue_diagnostics",
                return_value={"issue_template_path": "/tmp/issue.md"},
            ) as diagnostics,
        ):
            result = await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )

        assert result.text == ""
        assert result.error == {"issue_template_path": "/tmp/issue.md"}
        assert diagnostics.call_args.kwargs["context"] == "extract_overlay"

    async def test_cancellation_is_not_turned_into_a_missing_root(self, mock_page):
        async def evaluate(script, *args, **kwargs):
            if "MAX_REFERENCE_ANCHORS" not in script:
                return None
            raise asyncio.CancelledError

        mock_page.evaluate = AsyncMock(side_effect=evaluate)
        capture = _capture(mock_page)

        with (
            self.browser_boundaries(),
            pytest.raises(asyncio.CancelledError),
        ):
            await capture._extract_overlay(
                self.OVERLAY_URL, section_name="contact_info"
            )


class TestCapturePlans:
    @pytest.mark.parametrize(
        ("url", "mode"),
        [
            ("https://www.linkedin.com/in/ada/", CaptureMode.STANDARD),
            (
                "https://www.linkedin.com/in/ada/recent-activity/all/",
                CaptureMode.ACTIVITY | CaptureMode.POST_PERMALINKS,
            ),
            (
                "https://www.linkedin.com/company/acme/posts/?viewAsMember=true",
                CaptureMode.ACTIVITY | CaptureMode.POST_PERMALINKS,
            ),
            (
                "https://www.linkedin.com/search/results/people/"
                "?next=/company/acme/people/#/details/experience/",
                CaptureMode.SEARCH_RESULTS,
            ),
            (
                "https://www.linkedin.com/company/acme/people/"
                "?next=/details/experience/#/search/results/people/",
                CaptureMode.COMPANY_PEOPLE,
            ),
            (
                "https://www.linkedin.com/in/ada/details/experience/"
                "?next=/search/results/people/#/company/acme/people/",
                CaptureMode.DETAILS,
            ),
        ],
    )
    def test_url_adapter_preserves_generic_mode_selection(self, url, mode):
        assert capture_plan_for_url(url, 17) == CapturePlan(mode, max_scrolls=17)

    def test_url_adapter_preserves_independent_mode_branches(self):
        url = "https://www.linkedin.com/company/acme/people/search/results/"
        assert capture_plan_for_url(url).mode == (
            CaptureMode.SEARCH_RESULTS | CaptureMode.COMPANY_PEOPLE
        )

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.linkedin.com/in/ada/?next=/details/experience/",
            "https://www.linkedin.com/in/ada/#/search/results/people/",
            "https://www.linkedin.com/in/ada/?next=/company/acme/people/",
            "https://www.linkedin.com/in/ada/?next=/recent-activity/all/",
            "https://www.linkedin.com/in/ada/#/company/acme/posts/",
        ],
    )
    def test_url_adapter_markers_use_parsed_path_only(self, url):
        assert capture_plan_for_url(url).mode is CaptureMode.STANDARD

    def test_capture_plan_is_immutable(self):
        plan = CapturePlan(CaptureMode.DETAILS, max_scrolls=3)
        with pytest.raises(FrozenInstanceError):
            setattr(plan, "max_scrolls", 4)


_DETAIL_CAPTURE_POLICY_LITERALS = {
    "Load more",
    "More profiles for you",
    "Explore premium profiles",
    r"^Show (more|all)\b",
}


def _detail_capture_policy_literals(source: str) -> set[str]:
    return {
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and node.value in _DETAIL_CAPTURE_POLICY_LITERALS
    }


def test_capture_module_has_no_en_us_detail_text_policy_literals():
    capture_source = Path("linkedin_mcp_server/linkedin/capture.py").read_text(
        encoding="utf-8"
    )
    assert _detail_capture_policy_literals(capture_source) == set()


def test_detail_text_policy_ast_guard_rejects_reintroduced_literals():
    mutation = """
import re

READINESS = "Load more"
BUTTON = re.compile(r"^Show (more|all)\\b")
"""
    assert _detail_capture_policy_literals(mutation) == {
        "Load more",
        r"^Show (more|all)\b",
    }


def _generic_capture_domain_path_literals(source: str) -> set[str]:
    tree = ast.parse(source)
    domain_fragments = (
        "/recent-activity/",
        "/search/results/",
        "/company/",
        "/people/",
        "/details/",
    )
    root_names = {
        "capture",
        "_capture_once",
        "_extract_loaded_section",
        "_extract_overlay_content",
    }
    module_helpers = {
        node.name: node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    class_methods = {
        child.name: child
        for node in tree.body
        if isinstance(node, ast.ClassDef) and node.name == "SectionCapture"
        for child in node.body
        if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))
    }
    module_constants: dict[str, ast.AST] = {}
    class_constants: dict[str, ast.AST] = {}

    def record_constants(nodes: list[ast.stmt], constants: dict[str, ast.AST]) -> None:
        for node in nodes:
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = (
                    node.targets if isinstance(node, ast.Assign) else [node.target]
                )
                value = node.value
                if value is None:
                    continue
                for target in targets:
                    if isinstance(target, ast.Name):
                        constants[target.id] = value

    record_constants(tree.body, module_constants)
    for node in tree.body:
        if isinstance(node, ast.ClassDef) and node.name == "SectionCapture":
            record_constants(node.body, class_constants)

    def referenced_constant_literals(
        name: str,
        constants: dict[str, ast.AST],
        seen: set[tuple[int, str]],
    ) -> set[str]:
        key = (id(constants), name)
        if key in seen or name not in constants:
            return set()
        seen.add(key)
        literals: set[str] = set()
        for child in ast.walk(constants[name]):
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                if any(fragment in child.value for fragment in domain_fragments):
                    literals.add(child.value)
            elif isinstance(child, ast.Name):
                referenced = (
                    class_constants if constants is class_constants else constants
                )
                if child.id not in referenced:
                    referenced = module_constants
                literals.update(
                    referenced_constant_literals(child.id, referenced, seen)
                )
            elif (
                isinstance(child, ast.Attribute)
                and isinstance(child.value, ast.Name)
                and child.value.id in {"self", "cls", "SectionCapture"}
            ):
                literals.update(
                    referenced_constant_literals(child.attr, class_constants, seen)
                )
        return literals

    pending = [method for name, method in class_methods.items() if name in root_names]
    visited: set[int] = set()
    literals: set[str] = set()
    while pending:
        function = pending.pop()
        if id(function) in visited:
            continue
        visited.add(id(function))
        for child in ast.walk(function):
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                if any(fragment in child.value for fragment in domain_fragments):
                    literals.add(child.value)
            elif isinstance(child, ast.Name):
                literals.update(
                    referenced_constant_literals(child.id, module_constants, set())
                )
            elif (
                isinstance(child, ast.Attribute)
                and isinstance(child.value, ast.Name)
                and child.value.id in {"self", "cls", "SectionCapture"}
            ):
                literals.update(
                    referenced_constant_literals(child.attr, class_constants, set())
                )
            elif isinstance(child, ast.Call):
                target: ast.AST | None = None
                if isinstance(child.func, ast.Name):
                    if child.func.id != "capture_plan_for_url":
                        target = module_helpers.get(child.func.id)
                elif (
                    isinstance(child.func, ast.Attribute)
                    and isinstance(child.func.value, ast.Name)
                    and child.func.value.id in {"self", "cls", "SectionCapture"}
                ):
                    target = class_methods.get(child.func.attr)
                if target is not None:
                    pending.append(target)
    return literals


def test_generic_capture_has_no_domain_path_policy_branches():
    capture_source = Path("linkedin_mcp_server/linkedin/capture.py").read_text(
        encoding="utf-8"
    )
    assert _generic_capture_domain_path_literals(capture_source) == set()


def test_generic_capture_ast_guard_rejects_a_reintroduced_domain_branch():
    mutation = """
class SectionCapture:
    async def _extract_loaded_section(self, url):
        if "/details/" in url:
            return "domain policy"
"""
    assert _generic_capture_domain_path_literals(mutation) == {"/details/"}


def test_generic_capture_ast_guard_follows_referenced_module_constants():
    mutation = """
DETAILS_PATH = "/details/"
class SectionCapture:
    async def capture(self, url):
        if DETAILS_PATH in url:
            return "domain policy"
"""
    assert _generic_capture_domain_path_literals(mutation) == {"/details/"}


def test_generic_capture_ast_guard_follows_same_module_helper_calls():
    mutation = """
def _is_company_people(url):
    return "/company/" in url and "/people/" in url
class SectionCapture:
    async def _capture_once(self, url):
        if _is_company_people(url):
            return "domain policy"
"""
    assert _generic_capture_domain_path_literals(mutation) == {
        "/company/",
        "/people/",
    }


@pytest.mark.parametrize("receiver", ["self", "cls"])
def test_generic_capture_ast_guard_follows_same_class_helper_calls(receiver):
    mutation = f"""
class SectionCapture:
    async def capture({receiver}, url):
        return {receiver}._is_details(url)

    def _is_details({receiver}, url):
        return "/details/" in url
"""
    assert _generic_capture_domain_path_literals(mutation) == {"/details/"}


def test_generic_capture_ast_guard_follows_class_qualified_helper_calls():
    mutation = """
class SectionCapture:
    async def capture(self, url):
        return SectionCapture._is_details(url)

    @staticmethod
    def _is_details(url):
        return "/details/" in url
"""
    assert _generic_capture_domain_path_literals(mutation) == {"/details/"}


@pytest.mark.parametrize("receiver", ["self", "cls", "SectionCapture"])
def test_generic_capture_ast_guard_follows_class_constant_access(receiver):
    mutation = f"""
class SectionCapture:
    DETAILS_PATH = "/details/"

    async def capture(self, url):
        return {receiver}.DETAILS_PATH in url
"""
    assert _generic_capture_domain_path_literals(mutation) == {"/details/"}


def test_generic_capture_ast_guard_follows_chained_class_constants():
    mutation = """
class SectionCapture:
    DETAILS_PATH = "/details/"
    DOMAIN_PATH = DETAILS_PATH
    CAPTURE_PATH = SectionCapture.DOMAIN_PATH

    async def capture(self, url):
        return self.CAPTURE_PATH in url
"""
    assert _generic_capture_domain_path_literals(mutation) == {"/details/"}


def test_generic_capture_ast_guard_excludes_url_compatibility_adapter():
    allowed = """
def capture_plan_for_url(url):
    return "/search/results/" in url
class SectionCapture:
    async def capture(self, url):
        return capture_plan_for_url(url)
"""
    assert _generic_capture_domain_path_literals(allowed) == set()


class TestWheelLoad:
    """CaptureMode.WHEEL_LOAD: the skills list grows only on a wheel (#590)."""

    @staticmethod
    async def _run(page, lengths, max_scrolls=None):
        """Wheel-load a page whose <main> text reports *lengths* in turn."""
        page.evaluate = AsyncMock(side_effect=list(lengths))
        page.viewport_size = {"width": 1000, "height": 800}
        page.mouse = MagicMock(move=AsyncMock(), wheel=AsyncMock())
        with patch(
            "linkedin_mcp_server.linkedin.session.asyncio.sleep",
            new_callable=AsyncMock,
        ):
            error = await _capture(page)._wheel_load(max_scrolls)
        return page.mouse.wheel.await_count, error

    async def test_stops_after_three_rounds_without_growth(self, mock_page):
        wheels, error = await self._run(mock_page, [100, 200, 300, 300, 300, 300])

        assert (wheels, error) == (5, None)
        mock_page.mouse.move.assert_awaited_once_with(500, 400)

    async def test_growth_resets_the_stale_count(self, mock_page):
        """Two flat rounds, then growth, then three flat rounds: six wheels.

        Without the reset the third flat round would end the loop at four.
        """
        wheels, error = await self._run(mock_page, [100, 100, 100, 200, 200, 200, 200])

        assert (wheels, error) == (6, None)

    async def test_max_scrolls_caps_a_list_that_keeps_growing(self, mock_page):
        wheels, error = await self._run(mock_page, range(0, 1000, 10), max_scrolls=3)

        assert wheels == 3
        assert error is not None
        assert error["error_type"] == "list_incomplete"
        assert "limit of 3 scroll rounds" in error["error_message"]

    async def test_default_ceiling_is_twenty_rounds(self, mock_page):
        wheels, error = await self._run(mock_page, range(0, 10000, 10))

        assert wheels == 20
        assert error is not None
        assert "limit of 20 scroll rounds" in error["error_message"]

    async def test_a_throttled_batch_is_not_the_end_of_the_list(self, mock_page):
        """A 429 on the next batch leaves the list flat, as its end does."""
        with patch.object(capture_module, "throttled_count", side_effect=[0, 1]):
            wheels, error = await self._run(mock_page, [100, 200, 200, 200, 200])

        assert wheels == 4
        assert error is not None
        assert error["error_type"] == "list_incomplete"
        assert "throttled" in error["error_message"]

    async def test_reads_only_a_linkedin_document(self, mock_page):
        """The length read goes through run_on_linkedin, so a page that left
        LinkedIn stops the loop instead of being read as LinkedIn's."""
        mock_page.url = "https://example.com/"

        with pytest.raises(OffLinkedInLandingError):
            await self._run(mock_page, [100, 200])

        mock_page.mouse.wheel.assert_not_awaited()

    @pytest.mark.parametrize(
        "wheel_error",
        [None, {"error_type": "list_incomplete", "error_message": "Cut off."}],
    )
    async def test_a_cut_off_list_keeps_its_text_and_says_so(
        self, mock_page, wheel_error
    ):
        """The ceiling must not pass a partial list off as the whole one."""
        mock_page.evaluate = AsyncMock(
            return_value={"source": "root", "text": "Skills\nPython", "references": []}
        )
        mock_page.wait_for_function = AsyncMock()
        mock_page.locator = MagicMock(
            return_value=MagicMock(count=AsyncMock(return_value=0))
        )
        capture = _capture(mock_page)

        with (
            patch.object(
                capture, "_wheel_load", AsyncMock(return_value=wheel_error)
            ) as wheel_load,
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
            result = await capture._capture_once(
                "https://www.linkedin.com/in/billgates/details/skills/",
                section_name="skills",
                plan=CapturePlan(CaptureMode.DETAILS | CaptureMode.WHEEL_LOAD),
            )

        wheel_load.assert_awaited_once_with(None)
        assert result.text == "Skills\nPython"
        assert result.error == wheel_error


@pytest.mark.parametrize("deadline", [None, 100.0])
async def test_navigation_receives_only_an_explicit_deadline(mock_page, deadline):
    capture = _capture(mock_page)
    url = mock_page.url
    with (
        patch.object(
            capture._navigator, "_navigate_to_page", new_callable=AsyncMock
        ) as navigate,
        patch.object(capture, "_extract_loaded_section", new_callable=AsyncMock),
    ):
        await capture._capture_once(url, "posts", CapturePlan(deadline=deadline))

    expected = call(url) if deadline is None else call(url, deadline=deadline)
    assert navigate.await_args_list == [expected]


def _dated_post(date: str, *, slug: bool = False) -> str:
    timestamp = datetime.fromisoformat(date).replace(tzinfo=UTC).timestamp()
    post_id = int(timestamp * 1000) << 22
    if slug:
        return f"https://www.linkedin.com/posts/example-activity-{post_id}-test"
    return f"urn:li:activity:{post_id}"


def _wheel_batches(page, states, batches: Iterable[Sequence[str]] = ()):
    if callable(states):

        async def evaluate(program, *args, **kwargs):
            if isinstance(program, str) and "documentElement.lang" in program:
                return "en-US"
            result = states(program, *args, **kwargs)
            if asyncio.iscoroutine(result):
                return await result
            return result

    else:
        state_iter = iter(states)

        async def evaluate(program, *args, **kwargs):
            if isinstance(program, str) and "documentElement.lang" in program:
                return "en-US"
            return next(state_iter)

    page.evaluate = AsyncMock(side_effect=evaluate)
    page.viewport_size = {"width": 1000, "height": 800}
    page.locator.return_value.bounding_box = AsyncMock(
        return_value={"x": 10, "y": 20, "width": 600, "height": 200}
    )
    payloads = iter(batches)

    async def wheel(_delta_x, _delta_y):
        paths = next(payloads, ())
        if paths:
            response = SimpleNamespace(
                url=(
                    "https://www.linkedin.com/flagship-web/rsc-action/actions/pagination"
                ),
                headers={"content-type": "application/octet-stream"},
                body=AsyncMock(return_value=" ".join(paths).encode()),
            )
            for handler in page.listeners.get("response", []):
                handler(response)

    page.mouse = MagicMock(move=AsyncMock(), wheel=AsyncMock(side_effect=wheel))
    return _capture(page)


def _scroll_state(scroll_top: int) -> dict[str, int | bool]:
    return {
        "length": 100,
        "x": 310,
        "y": 250,
        "scrollTop": scroll_top,
        "scrollHeight": 8500,
        "clientHeight": 500,
        "isContainer": True,
    }


class TestDeepScroll:
    @pytest.fixture(autouse=True)
    def no_waits(self, monkeypatch):
        monkeypatch.setattr(PageSession, "delay", AsyncMock())

    @staticmethod
    async def _run(capture, plan):
        listener = capture_module._PermalinkResponseListener(capture._session.page)
        listener.install()
        try:
            return await capture._deep_scroll(plan, listener)
        finally:
            listener.remove()
            await listener.drain()

    async def test_both_text_and_permalink_growth_reset_staleness(self, mock_page):
        capture = _wheel_batches(
            mock_page,
            [100, 100, 120, 120, 120, 120, 120, 120],
            [(), (), (), (_dated_post("2020-01-01"),)],
        )

        metadata, error = await self._run(capture, CapturePlan(CaptureMode.DEEP_SCROLL))

        assert error is None
        assert metadata == {
            "scrolls_done": 7,
            "posts_found": 1,
            "oldest_date": "2020-01-01",
            "newest_date": "2020-01-01",
            "reason": "complete",
            "throttled": False,
        }
        mock_page.mouse.move.assert_awaited_once_with(310, 120)
        assert mock_page.mouse.wheel.await_args_list == [call(0, 2000)] * 7

    @pytest.mark.parametrize(("max_scrolls", "expected_rounds"), [(None, 15), (2, 2)])
    async def test_max_scrolls_caps_a_growing_list(
        self, mock_page, max_scrolls, expected_rounds
    ):
        capture = _wheel_batches(mock_page, range(100, 130))
        main = mock_page.locator.return_value
        main.bounding_box.side_effect = RuntimeError("detached")

        metadata, error = await capture._deep_scroll(
            CapturePlan(CaptureMode.DEEP_SCROLL, max_scrolls=max_scrolls), None
        )

        assert error is None
        assert metadata["reason"] == "max_scrolls"
        assert metadata["scrolls_done"] == expected_rounds
        assert mock_page.mouse.wheel.await_count == expected_rounds
        assert metadata["oldest_date"] is metadata["newest_date"] is None
        mock_page.mouse.move.assert_awaited_once_with(500, 400)

    async def test_max_posts_counts_two_forms_of_a_post_once(self, mock_page):
        date = "2020-01-01"
        capture = _wheel_batches(
            mock_page,
            [100, 100, 100],
            [
                (_dated_post(date), _dated_post(date, slug=True)),
                (_dated_post("2020-02-01"),),
            ],
        )

        metadata, error = await self._run(
            capture, CapturePlan(CaptureMode.DEEP_SCROLL, max_posts=2)
        )

        assert error is None
        assert metadata["reason"] == "max_posts"
        assert metadata["posts_found"] == 2
        assert mock_page.mouse.wheel.await_count == 2

    async def test_since_date_requires_three_older_posts_after_pins(self, mock_page):
        cutoff = "2020-06-01"
        old = "2020-04-01"
        batches = [
            (_dated_post("2020-01-01"),),
            (_dated_post("2020-02-01"),),
            (_dated_post("2020-03-01"),),
            (_dated_post("2020-07-01"),),
            (_dated_post(old), _dated_post(old, slug=True)),
            (_dated_post("2020-05-01"),),
            (_dated_post(cutoff),),
            (_dated_post("2019-01-01"),),
            (_dated_post("2019-02-01"),),
            (_dated_post("2019-03-01"),),
        ]
        capture = _wheel_batches(mock_page, [100] * 11, batches)

        metadata, error = await self._run(
            capture,
            CapturePlan(
                CaptureMode.DEEP_SCROLL, since_date=cutoff, stop_on_since_date=True
            ),
        )

        assert error is None
        assert metadata == {
            "scrolls_done": 10,
            "posts_found": 10,
            "oldest_date": "2019-01-01",
            "newest_date": "2020-07-01",
            "reason": "since_date_reached",
            "throttled": False,
        }

    async def test_since_date_does_not_stop_early_when_order_is_not_chronological(
        self, mock_page
    ):
        cutoff = "2020-06-01"
        batches = [
            (_dated_post("2020-01-01"),),
            (_dated_post("2020-02-01"),),
            (_dated_post("2019-01-01"),),
            (_dated_post("2019-02-01"),),
            (_dated_post("2019-03-01"),),
            (_dated_post("2021-05-01"),),
        ]
        capture = _wheel_batches(mock_page, [100] * 7, batches)

        metadata, error = await self._run(
            capture,
            CapturePlan(CaptureMode.DEEP_SCROLL, since_date=cutoff, max_scrolls=6),
        )

        assert error is None
        assert metadata["reason"] == "max_scrolls"
        assert metadata["posts_found"] == 6
        assert metadata["newest_date"] == "2021-05-01"

    async def test_since_date_ignores_early_stop_when_search_dropped_date_sort(
        self, mock_page
    ):
        cutoff = "2020-06-01"
        mock_page.url = "https://www.linkedin.com/search/results/content/?keywords=ai"
        batches = [
            (_dated_post("2020-01-01"),),
            (_dated_post("2020-02-01"),),
            (_dated_post("2019-01-01"),),
            (_dated_post("2019-02-01"),),
            (_dated_post("2019-03-01"),),
            (_dated_post("2021-05-01"),),
        ]
        capture = _wheel_batches(mock_page, [100] * 7, batches)

        metadata, error = await self._run(
            capture,
            CapturePlan(
                CaptureMode.SEARCH_RESULTS | CaptureMode.DEEP_SCROLL,
                since_date=cutoff,
                stop_on_since_date=True,
                max_scrolls=6,
            ),
        )

        assert error is None
        assert metadata["reason"] == "max_scrolls"
        assert metadata["posts_found"] == 6
        assert metadata["newest_date"] == "2021-05-01"

    async def test_time_budget_keeps_eight_seconds(self, mock_page, monkeypatch):
        capture = _wheel_batches(mock_page, [100, 120])
        now = iter([100.0, 100.5, 102.0, 103.5, 103.5, 103.5])
        monkeypatch.setattr(
            PageSession, "monotonic", MagicMock(side_effect=lambda: next(now, 103.5))
        )

        metadata, error = await capture._deep_scroll(
            CapturePlan(CaptureMode.DEEP_SCROLL, deadline=111.0), None
        )

        assert error is None
        assert metadata["reason"] == "time_budget"
        assert metadata["scrolls_done"] == mock_page.mouse.wheel.await_count == 1

    @pytest.mark.parametrize(
        ("max_scrolls", "deadline", "scrolls_done"),
        [(10, 111.5, 3), (1, 108.5, 1)],
        ids=["third-stale-round", "final-allowed-round"],
    )
    async def test_expiry_during_round_keeps_captured_posts(
        self, mock_page, monkeypatch, max_scrolls, deadline, scrolls_done
    ):
        capture = _wheel_batches(mock_page, [100] * (scrolls_done + 1))
        now = 100.0

        async def advance_clock(seconds):
            nonlocal now
            now += seconds

        monkeypatch.setattr(PageSession, "monotonic", lambda self: now)
        monkeypatch.setattr(PageSession, "delay", AsyncMock(side_effect=advance_clock))
        listener = capture_module._PermalinkResponseListener(mock_page)
        listener.install()
        response = SimpleNamespace(
            url="https://www.linkedin.com/in/ada/recent-activity/all/",
            headers={"content-type": "text/html"},
            body=AsyncMock(return_value=_dated_post("2025-01-01").encode()),
        )
        try:
            for handler in mock_page.listeners["response"]:
                handler(response)
            metadata, error = await capture._deep_scroll(
                CapturePlan(
                    CaptureMode.DEEP_SCROLL, max_scrolls=max_scrolls, deadline=deadline
                ),
                listener,
            )
        finally:
            listener.remove()
            await listener.drain()

        assert error is None
        assert metadata["reason"] == "time_budget"
        assert metadata["scrolls_done"] == scrolls_done
        assert metadata["posts_found"] == 1

    async def test_tall_main_box_clips_wheel_target_into_viewport(self, mock_page):
        capture = _wheel_batches(mock_page, [100, 100, 100, 100])
        mock_page.viewport_size = {"width": 1000, "height": 700}
        mock_page.locator.return_value.bounding_box = AsyncMock(
            return_value={"x": 0, "y": 0, "width": 800, "height": 2000}
        )

        await capture._deep_scroll(CapturePlan(CaptureMode.DEEP_SCROLL), None)

        mock_page.mouse.move.assert_awaited_once_with(400.0, 350.0)

    async def test_one_wheel_round_can_reach_the_bottom_of_tall_main(self, mock_page):
        bottom = _scroll_state(8000)
        capture = _wheel_batches(mock_page, [_scroll_state(0), bottom, bottom])

        metadata, error = await capture._deep_scroll(
            CapturePlan(CaptureMode.DEEP_SCROLL, max_scrolls=1), None
        )

        assert error is None
        assert metadata["scrolls_done"] == mock_page.mouse.wheel.await_count == 1
        wheel_call = mock_page.mouse.wheel.await_args
        assert wheel_call is not None
        delta_x, delta_y = wheel_call.args
        assert delta_x == 0
        assert delta_y >= 8500

    async def test_recenters_mouse_on_round_after_show_more(self, mock_page):
        capture = _wheel_batches(mock_page, [_scroll_state(8000)] * 3)
        with patch.object(
            capture, "_click_deep_scroll_more", side_effect=[True, False]
        ) as click_more:
            actions = MagicMock()
            actions.attach_mock(mock_page.mouse, "mouse")
            actions.attach_mock(click_more, "show_more")

            await capture._deep_scroll(
                CapturePlan(CaptureMode.DEEP_SCROLL, max_scrolls=2), None
            )

        assert actions.mock_calls == [
            call.mouse.move(310, 250),
            call.mouse.wheel(0, 2000),
            call.show_more(deadline=None),
            call.mouse.move(310, 250),
            call.mouse.wheel(0, 2000),
            call.show_more(deadline=None),
        ]

    async def test_clicks_footer_without_probing_earlier_post_buttons(self, mock_page):
        mock_page.evaluate = AsyncMock(return_value="en-US")
        card_buttons = [held_in(MagicMock()), held_in(MagicMock())]
        footer = held_in(MagicMock())
        matches = [*card_buttons, footer]
        for candidate in matches:
            candidate.is_visible = AsyncMock(return_value=True)
            candidate.evaluate.side_effect = [mock_page.url, candidate is not footer]
            candidate.scroll_into_view_if_needed = AsyncMock()
            candidate.click = AsyncMock()
        buttons = mock_page.locator.return_value.filter.return_value
        buttons.count = AsyncMock(return_value=len(matches))
        buttons.nth.side_effect = matches.__getitem__

        assert await _capture(mock_page)._click_deep_scroll_more()

        footer.click.assert_awaited_once()
        for candidate in card_buttons:
            candidate.is_visible.assert_not_awaited()
            candidate.element_handle.assert_not_awaited()

    @pytest.mark.parametrize("lang", ["de-DE", "fr", ""])
    async def test_skips_deep_scroll_more_when_page_language_is_not_in_table(
        self, mock_page, lang
    ):
        mock_page.evaluate = AsyncMock(return_value=lang)
        footer = held_in(MagicMock())
        footer.is_visible = AsyncMock(return_value=True)
        footer.click = AsyncMock()
        buttons = mock_page.locator.return_value.filter.return_value
        buttons.count = AsyncMock(return_value=1)
        buttons.nth.return_value = footer

        assert await _capture(mock_page)._click_deep_scroll_more() is False
        footer.click.assert_not_awaited()
        mock_page.locator.assert_not_called()

    async def test_paired_activity_and_ugc_post_ids_do_not_double_count_max_posts(
        self, mock_page
    ):
        from pathlib import Path

        fixture_bytes = (
            Path(__file__).resolve().parents[1]
            / "fixtures"
            / "linkedin"
            / "content_search_document.html"
        ).read_bytes()
        listener = capture_module._PermalinkResponseListener(
            mock_page, preserve_order=True
        )
        listener.install()
        response = MagicMock()
        response.url = (
            "https://www.linkedin.com/search/results/content/?keywords=sample"
        )
        response.headers = {"content-type": "text/html; charset=utf-8"}
        response.body = AsyncMock(return_value=fixture_bytes)
        listener._handle_response(response)
        await listener.drain_ready(timeout=1.0)

        # Fixture has 3 real posts (6 URLs: 3 ugcPost slugs + 3 activity URNs).
        # With max_posts=4, deep scroll must NOT stop immediately at 3 posts.
        capture = _wheel_batches(
            mock_page,
            [_scroll_state(100), _scroll_state(100), None, _scroll_state(100)],
        )
        try:
            metadata, error = await capture._deep_scroll(
                CapturePlan(CaptureMode.DEEP_SCROLL, max_scrolls=1, max_posts=4),
                listener,
            )
        finally:
            listener.remove()
            await listener.drain()

        assert error is None
        assert metadata["posts_found"] == 3
        assert metadata["reason"] != "max_posts"
        assert metadata["scrolls_done"] == 1

    @pytest.mark.parametrize(
        "state",
        [
            None,
            True,
            "100",
            [],
            {"source": "root"},
            {**_scroll_state(0), "length": None},
            {**_scroll_state(0), "scrollTop": "bad"},
            {**_scroll_state(0), "x": float("nan")},
            {**_scroll_state(0), "y": False},
        ],
    )
    async def test_invalid_initial_state_stops_before_wheeling(self, mock_page, state):
        capture = _wheel_batches(mock_page, [state])

        metadata, error = await self._run(capture, CapturePlan(CaptureMode.DEEP_SCROLL))

        assert error is not None
        assert error["error_type"] == "list_incomplete"
        assert metadata["reason"] == "invalid_state"
        assert metadata["scrolls_done"] == 0
        mock_page.mouse.wheel.assert_not_awaited()

    @pytest.mark.parametrize(
        "state",
        [
            {"source": "root"},
            None,
            100,
            {
                key: value
                for key, value in _scroll_state(0).items()
                if key != "scrollTop"
            },
            {**_scroll_state(0), "scrollTop": None},
            {**_scroll_state(0), "clientHeight": "bad"},
            {**_scroll_state(0), "x": float("nan")},
        ],
    )
    async def test_invalid_post_wheel_target_skips_advance(self, mock_page, state):
        capture = _wheel_batches(
            mock_page, [_scroll_state(0), state, _scroll_state(8000)]
        )

        metadata, error = await self._run(
            capture, CapturePlan(CaptureMode.DEEP_SCROLL, max_scrolls=1)
        )

        assert error is None
        assert metadata["scrolls_done"] == 1
        scroll_programs = [
            args.args[0]
            for args in mock_page.evaluate.await_args_list
            if "documentElement.lang" not in args.args[0]
        ]
        assert len(scroll_programs) == 3
        assert all("deepScrollState" in program for program in scroll_programs)

    @pytest.mark.parametrize(
        "state",
        [
            None,
            {**_scroll_state(8000), "length": "bad"},
            {
                key: value
                for key, value in _scroll_state(8000).items()
                if key != "scrollHeight"
            },
            {**_scroll_state(8000), "scrollTop": float("inf")},
            True,
        ],
    )
    async def test_invalid_post_round_state_keeps_posts(self, mock_page, state):
        date = "2020-01-01"
        capture = _wheel_batches(
            mock_page, [_scroll_state(8000), state], [(_dated_post(date),)]
        )

        metadata, error = await self._run(
            capture, CapturePlan(CaptureMode.DEEP_SCROLL, max_posts=1)
        )

        assert error is not None
        assert error["error_type"] == "list_incomplete"
        assert metadata["reason"] == "invalid_state"
        assert metadata["scrolls_done"] == 1
        assert metadata["posts_found"] == 1
        assert metadata["oldest_date"] == date

    @pytest.mark.parametrize("after_wheel_top", [0, 2000])
    async def test_advances_only_when_wheel_did_not_move_scroll_top(
        self, mock_page, after_wheel_top
    ):
        after_wheel = _scroll_state(after_wheel_top)
        bottom = _scroll_state(8000)
        post_round = bottom if after_wheel_top == 0 else after_wheel
        states = iter([_scroll_state(0), after_wheel, post_round])
        advance = MagicMock(return_value=bottom)

        def evaluate(program):
            if "deepScrollAdvance" in program:
                mock_page.mouse.wheel.assert_awaited_once()
                return advance()
            return next(states)

        capture = _wheel_batches(mock_page, evaluate)
        await capture._deep_scroll(
            CapturePlan(CaptureMode.DEEP_SCROLL, max_scrolls=1), None
        )

        assert advance.call_count == (1 if after_wheel_top == 0 else 0)

    async def test_staleness_starts_at_bottom_when_scroll_keeps_moving(self, mock_page):
        positions = (0, 2000, 2000, 4000, 4000, 6000, 6000, 8000, 8000, 8000, 8000)
        capture = _wheel_batches(mock_page, [_scroll_state(top) for top in positions])

        metadata, error = await capture._deep_scroll(
            CapturePlan(CaptureMode.DEEP_SCROLL), None
        )

        assert error is None
        assert metadata["reason"] == "complete"
        assert metadata["scrolls_done"] == mock_page.mouse.wheel.await_count == 6

    @pytest.mark.parametrize(
        ("state", "throttled", "reason"),
        [
            (100, False, "max_posts"),
            (None, False, "invalid_state"),
            (None, True, "rate_limited"),
        ],
    )
    async def test_initial_payload_satisfying_max_posts_skips_wheeling(
        self, mock_page, monkeypatch, state, throttled, reason
    ):
        capture = _wheel_batches(mock_page, [state])
        if throttled:
            monkeypatch.setattr(
                capture_module,
                "throttled_count",
                lambda: mock_page.evaluate.await_count,
            )
            monkeypatch.setattr(
                capture_module, "throttle_evidence", lambda: "HTTP 429."
            )
        listener = capture_module._PermalinkResponseListener(
            mock_page, preserve_order=True
        )
        listener.install()
        response = SimpleNamespace(
            url="https://www.linkedin.com/in/ada/recent-activity/all/",
            headers={"content-type": "text/html"},
            body=AsyncMock(return_value=_dated_post("2025-01-01").encode()),
        )
        for handler in mock_page.listeners.get("response", []):
            handler(response)
        try:
            metadata, error = await capture._deep_scroll(
                CapturePlan(CaptureMode.DEEP_SCROLL, max_posts=1), listener
            )
        finally:
            listener.remove()
            await listener.drain()

        if state is None:
            assert error is not None
            assert error["error_type"] == "list_incomplete"
            if throttled:
                assert "HTTP 429" in error["error_message"]
        else:
            assert error is None
        assert metadata["reason"] == reason
        assert metadata["scrolls_done"] == 0
        assert metadata["posts_found"] == 1
        mock_page.mouse.wheel.assert_not_awaited()

    @pytest.mark.parametrize(
        ("until", "cap", "returned_dates"),
        [
            ("2020-02-01", 50, ["2020-02-01", "2020-01-01"]),
            (None, 1, ["2020-03-01"]),
            ("2020-02-01", 1, ["2020-02-01"]),
        ],
    )
    async def test_pagination_describes_the_returned_post_references(
        self, mock_page, until, cap, returned_dates
    ):
        batch = (
            _dated_post("2020-03-01"),
            _dated_post("2020-02-01", slug=True),
            _dated_post("2020-02-01"),
            _dated_post("2020-01-01"),
        )
        capture = _wheel_batches(mock_page, [100, 200], [batch])
        with (
            patch.object(PageSession, "check_rate_limit", new_callable=AsyncMock),
            patch.object(PageSession, "dismiss_modal", new_callable=AsyncMock),
            patch.object(
                capture._navigator, "_navigate_to_page", new_callable=AsyncMock
            ),
            patch.object(
                capture._content,
                "_extract_root_content",
                return_value={
                    "text": "Loaded posts",
                    "references": [
                        _raw_anchor("https://www.linkedin.com/in/ada/", "Ada")
                    ],
                },
            ),
        ):
            result = await capture.capture(
                mock_page.url,
                "posts",
                CapturePlan(
                    CaptureMode.DEEP_SCROLL | CaptureMode.POST_PERMALINKS,
                    max_scrolls=1,
                    permalink_cap=cap,
                    until_date=until,
                    include_published_at=True,
                ),
            )

        assert [ref["kind"] for ref in result.references] == [
            "person",
            *(["feed_post"] * len(returned_dates)),
        ]
        assert [
            ref["published_at"][:10]
            for ref in result.references
            if ref["kind"] == "feed_post"
        ] == returned_dates
        assert result.metadata == {
            "scrolls_done": 1,
            "posts_found": len(returned_dates),
            "oldest_date": min(returned_dates),
            "newest_date": max(returned_dates),
            "reason": "max_scrolls",
            "throttled": False,
        }

    async def test_max_posts_ignores_posts_newer_than_until_date(self, mock_page):
        batches = [
            (_dated_post("2020-05-01"), _dated_post("2020-04-01")),
            (_dated_post("2020-03-01"), _dated_post("2020-02-01")),
        ]
        capture = _wheel_batches(mock_page, [100, 200, 300], batches)
        with (
            patch.object(PageSession, "check_rate_limit", new_callable=AsyncMock),
            patch.object(PageSession, "dismiss_modal", new_callable=AsyncMock),
            patch.object(
                capture._navigator, "_navigate_to_page", new_callable=AsyncMock
            ),
            patch.object(
                capture._content,
                "_extract_root_content",
                return_value={"text": "Loaded posts", "references": []},
            ),
        ):
            result = await capture.capture(
                mock_page.url,
                "posts",
                CapturePlan(
                    CaptureMode.DEEP_SCROLL | CaptureMode.POST_PERMALINKS,
                    max_scrolls=5,
                    max_posts=2,
                    until_date="2020-03-31",
                    include_published_at=True,
                ),
            )

        assert [ref["published_at"][:10] for ref in result.references] == [
            "2020-03-01",
            "2020-02-01",
        ]
        assert result.metadata == {
            "scrolls_done": 2,
            "posts_found": 2,
            "oldest_date": "2020-02-01",
            "newest_date": "2020-03-01",
            "reason": "max_posts",
            "throttled": False,
        }

    @pytest.mark.parametrize("state", [200, None])
    async def test_throttle_keeps_partial_results(self, mock_page, monkeypatch, state):
        post = _dated_post("2020-01-01")
        batches = [(post, _dated_post("2020-02-01"))]
        capture = _wheel_batches(mock_page, [100, state], batches)
        monkeypatch.setattr(
            capture_module, "throttled_count", lambda: mock_page.mouse.wheel.await_count
        )
        monkeypatch.setattr(capture_module, "throttle_evidence", lambda: "HTTP 429.")
        monkeypatch.setattr(PageSession, "check_rate_limit", AsyncMock())
        monkeypatch.setattr(PageSession, "dismiss_modal", AsyncMock())
        scroll_body = AsyncMock()
        monkeypatch.setattr(PageSession, "scroll_body", scroll_body)
        monkeypatch.setattr(capture._navigator, "_navigate_to_page", AsyncMock())
        monkeypatch.setattr(
            capture._content,
            "_extract_root_content",
            AsyncMock(
                return_value={
                    "text": "A post that loaded before the refusal.",
                    "references": [
                        _raw_anchor("https://www.linkedin.com/in/ada/", "Ada"),
                        _raw_anchor("https://www.linkedin.com/in/grace/", "Grace"),
                    ],
                }
            ),
        )

        result = await capture.capture(
            mock_page.url,
            "posts",
            CapturePlan(
                CaptureMode.DEEP_SCROLL | CaptureMode.POST_PERMALINKS,
                permalink_cap=1,
                include_published_at=True,
                reference_cap=1,
            ),
        )

        scroll_body.assert_not_awaited()
        assert result.text == "A post that loaded before the refusal."
        assert result.error is not None
        assert result.error["error_type"] == "list_incomplete"
        assert "HTTP 429" in result.error["error_message"]
        assert result.metadata == {
            "scrolls_done": 1,
            "posts_found": 1,
            "oldest_date": "2020-01-01",
            "newest_date": "2020-01-01",
            "reason": "rate_limited",
            "throttled": True,
        }
        assert [ref["url"] for ref in result.references] == [
            "/in/ada/",
            f"/feed/update/{post}/",
        ]
        assert result.references[1]["published_at"] == "2020-01-01T00:00:00Z"


class TestSettleResult:
    """CaptureMode.SETTLE: a main page still loading is kept, and says so (#1563)."""

    @pytest.mark.parametrize(
        ("settled", "error_type"), [(True, None), (False, "page_incomplete")]
    )
    async def test_an_unsettled_page_keeps_its_text_and_says_so(
        self, mock_page, settled, error_type
    ):
        mock_page.evaluate = AsyncMock(
            return_value={
                "source": "root",
                "text": "Ada Lovelace\nAbout",
                "references": [],
            }
        )
        mock_page.wait_for_function = AsyncMock()
        capture = _capture(mock_page)

        with (
            patch.object(capture, "_settle", AsyncMock(return_value=settled)) as settle,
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
        ):
            result = await capture._capture_once(
                "https://www.linkedin.com/in/ada/",
                section_name="main_profile",
                plan=CapturePlan(CaptureMode.SETTLE),
            )

        settle.assert_awaited_once()
        assert result.text == "Ada Lovelace\nAbout"
        if settled:
            assert result.error is None
        else:
            assert result.error is not None
            assert result.error["error_type"] == error_type
            assert "still loading after 15 s" in result.error["error_message"]
