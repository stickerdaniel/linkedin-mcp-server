"""Tests for core utility functions (rate-limit detection, scrolling, modals)."""

from unittest.mock import AsyncMock, MagicMock

import pytest

from linkedin_mcp_server.core.exceptions import (
    AccountRestrictedError,
    AuthenticationError,
    OffLinkedInLandingError,
    RateLimitError,
)
from linkedin_mcp_server.core.utils import (
    detect_rate_limit,
    scroll_job_sidebar,
    scroll_to_bottom,
)


@pytest.fixture
def mock_page():
    """Create a mock Patchright page for rate-limit tests."""
    page = MagicMock()
    page.url = "https://www.linkedin.com/in/testuser/details/experience/"

    mock_locator = MagicMock()
    mock_locator.count = AsyncMock(return_value=0)
    mock_locator.inner_text = AsyncMock(return_value="")
    page.locator = MagicMock(return_value=mock_locator)
    return page


class TestDetectRateLimit:
    @pytest.mark.parametrize(
        "url",
        [
            "https://www.linkedin.com/checkpoint/challenge/123",
            "https://www.linkedin.com/authwall?trk=login",
        ],
    )
    async def test_challenge_url_needs_login(self, mock_page, url):
        """Waiting clears no challenge, so it must not read as a rate limit."""
        mock_page.url = url
        with pytest.raises(AuthenticationError, match="--login"):
            await detect_rate_limit(mock_page)

    @pytest.mark.parametrize(
        "url",
        [
            "https://www.linkedin.com/flagship-web/login/login-restriction/",
            # Also a `/login` route, so only the order keeps it a restriction.
            "https://www.linkedin.com/login/login-restriction/",
        ],
    )
    async def test_restriction_url_is_not_a_login(self, mock_page, url):
        mock_page.url = url
        with pytest.raises(AccountRestrictedError):
            await detect_rate_limit(mock_page)

    async def test_challenge_word_in_slug_passes(self, mock_page):
        """A false match here would retire a working session."""
        mock_page.url = "https://www.linkedin.com/in/authwall-checkpoint/"
        await detect_rate_limit(mock_page)

    async def test_normal_page_with_main_skips_body_heuristic(self, mock_page):
        """A normal page with <main> should NOT trigger body text checks."""
        main_locator = MagicMock()
        main_locator.count = AsyncMock(return_value=1)

        body_locator = MagicMock()
        # Body contains a phrase that would false-positive
        body_locator.inner_text = AsyncMock(
            return_value="Helping SaaS teams slow down churn with data-driven retention"
        )

        def locator_side_effect(selector):
            if selector == "main":
                return main_locator
            if selector == "body":
                return body_locator
            return MagicMock(count=AsyncMock(return_value=0))

        mock_page.locator = MagicMock(side_effect=locator_side_effect)
        # Should NOT raise — the page has <main>, so body heuristic is skipped
        await detect_rate_limit(mock_page)

    async def test_error_page_without_main_triggers_heuristic(self, mock_page):
        """A short error page without <main> with rate-limit text should raise."""
        main_locator = MagicMock()
        main_locator.count = AsyncMock(return_value=0)

        body_locator = MagicMock()
        body_locator.inner_text = AsyncMock(
            return_value="Too many requests. Slow down."
        )

        def locator_side_effect(selector):
            if selector == "main":
                return main_locator
            if selector == "body":
                return body_locator
            return MagicMock(count=AsyncMock(return_value=0))

        mock_page.locator = MagicMock(side_effect=locator_side_effect)
        with pytest.raises(RateLimitError, match="Rate limit message"):
            await detect_rate_limit(mock_page)

    async def test_long_body_without_main_does_not_trigger(self, mock_page):
        """A page without <main> but with long body text (>2000 chars) is not an error page."""
        main_locator = MagicMock()
        main_locator.count = AsyncMock(return_value=0)

        body_locator = MagicMock()
        # Long body with a matching phrase buried in content
        body_locator.inner_text = AsyncMock(
            return_value="x" * 2000 + " try again later"
        )

        def locator_side_effect(selector):
            if selector == "main":
                return main_locator
            if selector == "body":
                return body_locator
            return MagicMock(count=AsyncMock(return_value=0))

        mock_page.locator = MagicMock(side_effect=locator_side_effect)
        # Should NOT raise — body is too long to be an error page
        await detect_rate_limit(mock_page)

    async def test_normal_url_no_error_passes(self, mock_page):
        """A clean normal page passes all checks without raising."""
        main_locator = MagicMock()
        main_locator.count = AsyncMock(return_value=1)

        def locator_side_effect(selector):
            if selector == "main":
                return main_locator
            return MagicMock(count=AsyncMock(return_value=0))

        mock_page.locator = MagicMock(side_effect=locator_side_effect)
        await detect_rate_limit(mock_page)


class TestScrollDeadline:
    """A spent scroll budget must not turn into no deadline at all."""

    @staticmethod
    def _page() -> MagicMock:
        page = MagicMock()
        page.url = "https://www.linkedin.com/jobs/search/?keywords=python"
        page.wait_for_selector = AsyncMock()
        page.evaluate = AsyncMock(return_value={"status": "gone"})
        return page

    async def test_a_spent_budget_skips_the_scroll(self):
        """Patchright reads a zero timeout as no timeout.

        A search that has spent its budget would then wait on a page with no
        job card until the tool is cancelled, and cancellation throws away
        every page gathered before it.
        """
        page = self._page()

        assert await scroll_job_sidebar(page, deadline=0) is False
        page.wait_for_selector.assert_not_called()

    async def test_a_sliver_of_budget_is_still_a_timeout(self):
        """`int(0.0004 * 1000)` is zero, which the guard above does not catch."""
        page = self._page()

        await scroll_job_sidebar(page, deadline=0.0004)

        assert page.wait_for_selector.await_args.kwargs["timeout"] == 1

    async def test_a_deadline_spent_releasing_the_rail_still_ends_the_call(self):
        """Releasing the rail handle is shielded, so a tool deadline that falls
        inside it would otherwise be swallowed and the scroll return normally
        after the caller's time was up."""
        import asyncio

        import anyio

        page = self._page()
        holder = MagicMock()

        async def slow_dispose() -> None:
            await asyncio.sleep(0.3)

        holder.dispose = AsyncMock(side_effect=slow_dispose)
        page.evaluate_handle = AsyncMock(return_value=holder)

        with pytest.raises(TimeoutError):
            with anyio.fail_after(0.1):
                await scroll_job_sidebar(page)

        holder.dispose.assert_awaited_once()


class TestScrollToBottomContainer:
    async def test_container_scroll_rejects_off_linkedin_redirect_after_pause(self):
        page = MagicMock()
        page.url = "https://www.linkedin.com/search/results/content/?keywords=python"
        page.viewport_size = {"width": 1280, "height": 800}
        page.mouse = MagicMock()
        page.mouse.move = AsyncMock()

        async def wheel_side_effect(_dx, _dy):
            page.url = "https://example.invalid/phish"

        page.mouse.wheel = AsyncMock(side_effect=wheel_side_effect)

        async def evaluate_side_effect(script):
            if "getComputedStyle" in script:
                return {"x": 400, "y": 300, "height": 1200}
            return 800

        page.evaluate = AsyncMock(side_effect=evaluate_side_effect)

        with pytest.raises(OffLinkedInLandingError):
            await scroll_to_bottom(page, pause_time=0.0, max_scrolls=1)

    async def test_container_handoff_to_body_continues_scrolling(self):
        page = MagicMock()
        page.url = "https://www.linkedin.com/search/results/content/?keywords=python"
        page.viewport_size = None
        page.mouse = MagicMock()
        page.mouse.move = AsyncMock()
        page.mouse.wheel = AsyncMock()
        targets = [{"x": 400, "y": 300, "height": 1200}, None, None]
        body_heights = [720, 1200, 1200, 1800, 1800, 1800]
        window_scrolls = 0

        async def evaluate_side_effect(script):
            nonlocal window_scrolls
            if "getComputedStyle" in script:
                return targets.pop(0) if targets else None
            if "window.scrollTo" in script:
                window_scrolls += 1
                return None
            return body_heights.pop(0)

        page.evaluate = AsyncMock(side_effect=evaluate_side_effect)

        await scroll_to_bottom(page, pause_time=0.0, max_scrolls=4)

        page.mouse.wheel.assert_awaited_once_with(0, 1200)
        assert window_scrolls == 2
