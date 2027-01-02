"""Tests for core utility functions (rate-limit detection, scrolling, modals)."""

from unittest.mock import AsyncMock, MagicMock, call

import pytest

from linkedin_mcp_server.core.exceptions import (
    AccountRestrictedError,
    AuthenticationError,
    OffLinkedInLandingError,
    RateLimitError,
)
from linkedin_mcp_server.core.utils import (
    ADVANCE_MAIN_SCROLL_JS,
    MAIN_SCROLL_TARGET_JS,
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
    @pytest.mark.parametrize("height", [1200, 1200.5])
    async def test_scrolls_main_when_body_is_taller_than_viewport(
        self, mock_page, height
    ):
        page = mock_page
        page.viewport_size = {"width": 1280, "height": 800}
        page.mouse.move = AsyncMock()
        page.mouse.wheel = AsyncMock()
        responses = {
            "document.body.scrollHeight": 801,
            MAIN_SCROLL_TARGET_JS: {"x": 400, "y": 300, "height": height},
        }
        page.evaluate = AsyncMock(side_effect=responses.get)

        await scroll_to_bottom(page, pause_time=0.0)

        page.mouse.move.assert_awaited_once_with(400, 300)
        page.mouse.wheel.assert_awaited_once_with(0, 1200)
        assert page.mouse.wheel.await_args is not None
        assert isinstance(page.mouse.wheel.await_args.args[1], int)

    @pytest.mark.parametrize("wheel_top", [0, 100], ids=["stalled", "moved"])
    async def test_fallback_depends_on_wheel_progress(self, mock_page, wheel_top):
        page = mock_page
        page.viewport_size = {"width": 1280, "height": 800}
        page.mouse.move = AsyncMock()
        scroll_top = 0
        scroll_actions = []

        async def wheel(_dx, _dy):
            nonlocal scroll_top
            scroll_actions.append("wheel")
            scroll_top = wheel_top

        async def evaluate(script):
            nonlocal scroll_top
            if script == ADVANCE_MAIN_SCROLL_JS:
                scroll_actions.append("advance")
                scroll_top = 600
            return {
                "x": 400,
                "y": 300,
                "height": 1200,
                "scrollTop": scroll_top,
                "clientHeight": 600,
            }

        page.mouse.wheel = AsyncMock(side_effect=wheel)
        page.evaluate = AsyncMock(side_effect=evaluate)

        await scroll_to_bottom(page, pause_time=0.0)

        assert scroll_actions == (["wheel", "advance"] if wheel_top == 0 else ["wheel"])

    async def test_fallback_rejects_redirect_during_wheel(self, mock_page):
        page = mock_page
        page.viewport_size = {"width": 1280, "height": 800}
        page.mouse.move = AsyncMock()

        async def wheel(_dx, _dy):
            page.url = "https://example.invalid/phish"

        page.mouse.wheel = AsyncMock(side_effect=wheel)
        page.evaluate = AsyncMock(
            return_value={
                "x": 400,
                "y": 300,
                "height": 1200,
                "scrollTop": 0,
                "clientHeight": 600,
            }
        )

        with pytest.raises(OffLinkedInLandingError):
            await scroll_to_bottom(page, pause_time=0.0)

        page.evaluate.assert_awaited_once_with(MAIN_SCROLL_TARGET_JS)

    async def test_redirect_during_mouse_move_skips_wheel(self, mock_page):
        page = mock_page
        page.viewport_size = {"width": 1280, "height": 800}

        async def move(_x, _y):
            page.url = "https://example.invalid/phish"

        page.mouse.move = AsyncMock(side_effect=move)
        page.mouse.wheel = AsyncMock()
        page.evaluate = AsyncMock(
            return_value={
                "x": 400,
                "y": 300,
                "height": 1200,
                "scrollTop": 0,
                "clientHeight": 600,
            }
        )

        with pytest.raises(OffLinkedInLandingError):
            await scroll_to_bottom(page, pause_time=0.0, max_scrolls=1)

        page.mouse.wheel.assert_not_awaited()

    @pytest.mark.parametrize(
        "target",
        [
            {"x": 400, "y": 300, "height": 1200, "scrollTop": None},
            {"x": 400, "y": 300, "height": 1200, "scrollTop": "10"},
            {"x": 400, "y": 300, "height": "1200"},
            {"x": 400, "y": 300, "height": 1200, "clientHeight": "600"},
            {"x": 400, "y": 300, "height": 1200, "clientHeight": float("nan")},
            {"x": 400, "y": 300, "height": 1200, "clientHeight": True},
            {"x": None, "y": 300, "height": 1200},
            {"x": 400, "y": 300, "height": float("nan")},
            {"x": 400, "y": 300, "height": True},
            {"source": "root", "text": "profile", "references": []},
        ],
    )
    async def test_malformed_initial_target_falls_back_to_window_scroll(
        self, mock_page, target
    ):
        page = mock_page
        page.mouse.move = AsyncMock()
        page.mouse.wheel = AsyncMock()
        page.evaluate = AsyncMock(side_effect=[target, 800, None, 800])

        await scroll_to_bottom(page, pause_time=0.0)

        page.mouse.move.assert_not_awaited()
        page.mouse.wheel.assert_not_awaited()
        assert page.evaluate.await_args_list == [
            call(MAIN_SCROLL_TARGET_JS),
            call("document.body.scrollHeight"),
            call("window.scrollTo(0, document.body.scrollHeight)"),
            call("document.body.scrollHeight"),
        ]

    @pytest.mark.parametrize(
        "after_wheel",
        [
            {"source": "root"},
            {"height": 1200, "clientHeight": 600},
            {"scrollTop": None, "height": 1200, "clientHeight": 600},
            {"scrollTop": 0, "height": 1200, "clientHeight": "600"},
            {"scrollTop": 0, "height": float("inf"), "clientHeight": 600},
            {"scrollTop": 0, "height": 1200, "clientHeight": float("-inf")},
            {"scrollTop": False, "height": 1200, "clientHeight": 600},
        ],
    )
    async def test_malformed_post_wheel_probe_skips_advance(
        self, mock_page, after_wheel
    ):
        page = mock_page
        page.mouse.move = AsyncMock()
        page.mouse.wheel = AsyncMock()
        target = {
            "x": 400,
            "y": 300,
            "height": 1200,
            "scrollTop": 0,
            "clientHeight": 600,
        }
        page.evaluate = AsyncMock(side_effect=[target, after_wheel, target])

        await scroll_to_bottom(page, pause_time=0.0)

        page.mouse.wheel.assert_awaited_once_with(0, 1200)
        assert page.evaluate.await_args_list == [call(MAIN_SCROLL_TARGET_JS)] * 3

    @pytest.mark.parametrize("height", ["bad", None, True, float("nan")])
    async def test_malformed_post_pause_height_checks_document_height(
        self, mock_page, height
    ):
        page = mock_page
        page.viewport_size = None
        page.mouse.move = AsyncMock()
        page.mouse.wheel = AsyncMock()
        page.evaluate = AsyncMock(
            side_effect=[{"x": 400, "y": 300, "height": 1200}, {"height": height}, True]
        )

        await scroll_to_bottom(page, pause_time=0.0)

        assert page.evaluate.await_args_list == [
            call(MAIN_SCROLL_TARGET_JS),
            call(MAIN_SCROLL_TARGET_JS),
            call("document.body.scrollHeight"),
        ]

    async def test_document_scroll_rejects_redirect_before_reading_height(
        self, mock_page
    ):
        page = mock_page

        async def evaluate(script):
            if script == MAIN_SCROLL_TARGET_JS:
                return None
            if script == "window.scrollTo(0, document.body.scrollHeight)":
                page.url = "https://example.invalid/phish"
                return None
            return 1200

        page.evaluate = AsyncMock(side_effect=evaluate)

        with pytest.raises(OffLinkedInLandingError):
            await scroll_to_bottom(page, pause_time=0.0)

        assert page.evaluate.await_args_list == [
            call(MAIN_SCROLL_TARGET_JS),
            call("document.body.scrollHeight"),
            call("window.scrollTo(0, document.body.scrollHeight)"),
        ]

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
        targets = [{"x": 400, "y": 300, "height": 1200}, None, None, None]
        body_heights = [1200, 1200, 1800, 1800, 1800]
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
