"""Tests for the page navigation lifecycle owner."""

from __future__ import annotations

from unittest.mock import AsyncMock, patch

from patchright.async_api import Error as PatchrightError

import pytest

from linkedin_mcp_server.core.exceptions import (
    AccountRestrictedError,
    AuthenticationError,
    OffLinkedInLandingError,
    ProxyConnectionError,
)
from linkedin_mcp_server.linkedin import session as session_module
from linkedin_mcp_server.linkedin.capture import SectionCapture
from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession
from .support.navigation import navigate


def _recorders_registered(page) -> list:
    """Every callback the page was handed, in the order it was handed them."""
    return [call.args[1] for call in page.on.call_args_list]


def _recorders_removed(page) -> list:
    """Every callback the page was asked to drop, in the same order."""
    return [call.args[1] for call in page.remove_listener.call_args_list]


class TestNavigationDiagnostics:
    async def test_goto_with_auth_checks_clicks_remember_me_and_retries(
        self, mock_page
    ):
        navigator = PageNavigator(PageSession(mock_page))
        retry_response = object()

        async def goto_side_effect(*args, **kwargs):
            if mock_page.goto.await_count == 1:
                raise Exception("net::ERR_TOO_MANY_REDIRECTS")
            return retry_response

        mock_page.goto = AsyncMock(side_effect=goto_side_effect)

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                side_effect=[True],
            ) as mock_resolve,
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier_quick",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            response = await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        assert response is retry_response
        assert mock_page.goto.await_count == 2
        mock_resolve.assert_awaited_once()

    async def test_a_chooser_wait_that_ends_on_a_portal_is_not_an_expired_session(
        self, mock_page
    ):
        """The chooser was on LinkedIn when found and on a portal by the click.

        The click refuses the portal and reports nothing clicked, which used to
        fall through to an authentication error, retiring a valid session.
        """
        navigator = PageNavigator(PageSession(mock_page))
        mock_page.url = "https://www.linkedin.com/in/testuser/"
        mock_page.goto = AsyncMock(return_value=None)

        async def refused_after_the_page_left(*args, **kwargs) -> bool:
            mock_page.url = "https://portal.invalid/interstitial"
            return False

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new=refused_after_the_page_left,
            ),
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier_quick",
                new_callable=AsyncMock,
                return_value="account picker",
            ),
            pytest.raises(OffLinkedInLandingError, match="https://portal.invalid"),
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

    async def test_goto_with_auth_checks_unhooks_outer_listener_before_retry(
        self, mock_page
    ):
        navigator = PageNavigator(PageSession(mock_page))
        listener_events: list[str] = []

        def record_on(event_name, callback):
            listener_events.append(f"on:{event_name}")

        def record_remove(event_name, callback):
            listener_events.append(f"off:{event_name}")

        mock_page.on.side_effect = record_on
        mock_page.remove_listener.side_effect = record_remove

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier_quick",
                new_callable=AsyncMock,
                side_effect=["account picker", None],
            ),
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        assert listener_events == [
            "on:framenavigated",
            "off:framenavigated",
            "on:framenavigated",
            "off:framenavigated",
        ]

    async def test_goto_with_auth_checks_records_original_failure_before_retry(
        self, mock_page
    ):
        navigator = PageNavigator(PageSession(mock_page))
        mock_page.goto = AsyncMock(
            side_effect=[
                Exception("net::ERR_TOO_MANY_REDIRECTS"),
                Exception("retry failed"),
            ]
        )

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                side_effect=[True, False],
            ),
            patch(
                "linkedin_mcp_server.linkedin.navigation.record_page_trace",
                new_callable=AsyncMock,
            ) as mock_trace,
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier",
                new_callable=AsyncMock,
                return_value=None,
            ),
            pytest.raises(Exception, match="retry failed"),
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        trace_steps = [call.args[1] for call in mock_trace.await_args_list]
        assert "extractor-navigation-error-before-remember-me-retry" in trace_steps

        trace_call = next(
            call
            for call in mock_trace.await_args_list
            if call.args[1] == "extractor-navigation-error-before-remember-me-retry"
        )
        assert (
            trace_call.kwargs["extra"]["error"]
            == "Exception: net::ERR_TOO_MANY_REDIRECTS"
        )

    async def test_a_hop_on_the_way_reaches_the_failure_log(self, mock_page):
        """Where a failed navigation went is the diagnostic it leaves behind.

        The recorder reads the address off the frame the event carries, so a
        double whose frame never moves records nothing while looking exactly
        like one that works. That the frame and `page.url` agree is not an
        accident this test could catch: patchright's `Page.url` returns
        `self._main_frame.url`, and the frame's `_url` is set before
        `framenavigated` is emitted, so for the main frame the two reads are
        the same value at dispatch time.
        """
        navigator = PageNavigator(PageSession(mock_page))
        checkpoint = "https://www.linkedin.com/checkpoint/challenge/"

        async def goto_then_fail(*args, **kwargs):
            navigate(mock_page, checkpoint)
            raise Exception("net::ERR_ABORTED")

        mock_page.goto = AsyncMock(side_effect=goto_then_fail)

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch.object(
                navigator,
                "_log_navigation_failure",
                new_callable=AsyncMock,
            ) as mock_log_failure,
            pytest.raises(Exception, match="ERR_ABORTED"),
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        logged = mock_log_failure.await_args
        assert logged is not None
        assert logged.args[3] == [checkpoint]

    async def test_goto_with_auth_checks_logs_failure_context(self, mock_page):
        navigator = PageNavigator(PageSession(mock_page))
        mock_page.goto = AsyncMock(side_effect=Exception("net::ERR_TOO_MANY_REDIRECTS"))

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch.object(
                navigator,
                "_log_navigation_failure",
                new_callable=AsyncMock,
            ) as mock_log_failure,
            pytest.raises(Exception, match="ERR_TOO_MANY_REDIRECTS"),
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        mock_log_failure.assert_awaited_once()
        mock_page.on.assert_called_once()
        mock_page.remove_listener.assert_called_once()


class TestNavigationListenerIdentity:
    """The callback removed has to be the callback that was registered.

    `remove_listener` matches on the object, so removing anything else is a
    silent no-op and the recorder stays attached: one more listener on the
    page per navigation, for the life of the session. Counting the calls
    cannot see that, because the call happens either way. What the page still
    holds afterwards can.
    """

    async def test_a_failed_navigation_leaves_no_recorder_behind(self, mock_page):
        navigator = PageNavigator(PageSession(mock_page))
        mock_page.goto = AsyncMock(side_effect=Exception("net::ERR_TOO_MANY_REDIRECTS"))

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier",
                new_callable=AsyncMock,
                return_value=None,
            ),
            pytest.raises(Exception, match="ERR_TOO_MANY_REDIRECTS"),
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        assert _recorders_removed(mock_page) == _recorders_registered(mock_page)
        assert mock_page.listeners["framenavigated"] == []

    async def test_a_retry_after_a_failed_navigation_removes_both_recorders(
        self, mock_page
    ):
        """The retry unhooks before it recurses, and the `finally` above it
        then has nothing left to do.

        Removing an object already gone is silent, so a guard that stopped
        working would show up nowhere except in the removals outnumbering the
        registrations.
        """
        navigator = PageNavigator(PageSession(mock_page))

        async def goto_side_effect(*args, **kwargs):
            if mock_page.goto.await_count == 1:
                raise Exception("net::ERR_TOO_MANY_REDIRECTS")
            return None

        mock_page.goto = AsyncMock(side_effect=goto_side_effect)

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier_quick",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        assert len(_recorders_registered(mock_page)) == 2
        assert _recorders_removed(mock_page) == _recorders_registered(mock_page)
        assert mock_page.listeners["framenavigated"] == []

    async def test_a_retry_behind_a_barrier_removes_both_recorders(self, mock_page):
        navigator = PageNavigator(PageSession(mock_page))

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier_quick",
                new_callable=AsyncMock,
                side_effect=["account picker", None],
            ),
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        assert len(_recorders_registered(mock_page)) == 2
        assert _recorders_removed(mock_page) == _recorders_registered(mock_page)
        assert mock_page.listeners["framenavigated"] == []

    def test_the_watcher_removes_the_recorder_it_registered(self, mock_page):
        navigator = PageNavigator(PageSession(mock_page))

        with navigator._watching_navigations():
            navigate(mock_page)

        assert _recorders_removed(mock_page) == _recorders_registered(mock_page)
        assert mock_page.listeners["framenavigated"] == []


class TestRememberMeRetriesOnlyOnce:
    """The second attempt stands on its own, whatever the page keeps showing.

    A prompt that resolves and re-renders on the next load is resolved again,
    and a retry that hands its own permission down recurses until the
    interpreter stops it. That is a `RecursionError` inside a tool call, from
    a page that did nothing but keep asking.
    """

    async def test_a_prompt_behind_a_failing_navigation_retries_once(self, mock_page):
        navigator = PageNavigator(PageSession(mock_page))
        mock_page.goto = AsyncMock(side_effect=Exception("net::ERR_TOO_MANY_REDIRECTS"))

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_resolve,
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier",
                new_callable=AsyncMock,
                return_value=None,
            ),
            pytest.raises(Exception, match="ERR_TOO_MANY_REDIRECTS") as excinfo,
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        assert not isinstance(excinfo.value, RecursionError)
        assert mock_page.goto.await_count == 2
        assert mock_resolve.await_count == 1

    async def test_a_prompt_behind_a_standing_barrier_retries_once(self, mock_page):
        navigator = PageNavigator(PageSession(mock_page))

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=True,
            ) as mock_resolve,
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier_quick",
                new_callable=AsyncMock,
                return_value="account picker",
            ),
            pytest.raises(AuthenticationError),
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        assert mock_page.goto.await_count == 2
        assert mock_resolve.await_count == 1

    async def test_a_deadline_shortens_the_goto_timeout(self, mock_page, monkeypatch):
        """A page admitted with four seconds left may not navigate for thirty."""
        monkeypatch.setattr(session_module.time, "monotonic", lambda: 10.0)
        navigator = PageNavigator(PageSession(mock_page))

        with patch(
            "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ):
            await navigator._navigate_to_page(
                "https://www.linkedin.com/jobs/search/?keywords=test", deadline=14.0
            )
            await navigator._navigate_to_page(
                "https://www.linkedin.com/jobs/search/?keywords=test", deadline=100.0
            )
            await navigator._navigate_to_page(
                "https://www.linkedin.com/jobs/search/?keywords=test", deadline=9.0
            )

        # Shortened, never lengthened, and never zero, which Playwright reads
        # as no timeout at all.
        assert [call.kwargs["timeout"] for call in mock_page.goto.await_args_list] == [
            4000.0,
            30000,
            1.0,
        ]

    @pytest.mark.parametrize("prompt_after", ["failed_goto", "barrier"])
    async def test_the_remember_me_retry_gets_only_what_is_left(
        self, mock_page, monkeypatch, prompt_after
    ):
        """The retry works its timeout out again rather than inheriting one.

        Both places that retry behind the prompt: after a `goto` that failed
        and after one that landed on a barrier. Carrying the first attempt's
        relative timeout into the retry lets it spend the same four seconds
        twice.
        """
        now = [0.0]
        monkeypatch.setattr(session_module.time, "monotonic", lambda: now[0])
        navigator = PageNavigator(PageSession(mock_page))

        async def goto(*args, **kwargs):
            if mock_page.goto.await_count == 1:
                now[0] += 2.5
                if prompt_after == "failed_goto":
                    raise Exception("net::ERR_TOO_MANY_REDIRECTS")

        mock_page.goto = AsyncMock(side_effect=goto)
        barriers = ["remember me", None] if prompt_after == "barrier" else [None]
        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=True,
            ),
            patch(
                "linkedin_mcp_server.linkedin.navigation.detect_auth_barrier_quick",
                new_callable=AsyncMock,
                side_effect=barriers,
            ),
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/jobs/search/?keywords=test", deadline=4.0
            )

        assert [call.kwargs["timeout"] for call in mock_page.goto.await_args_list] == [
            4000.0,
            1500.0,
        ]


class TestWatchingNavigations:
    def test_records_main_frame_hops_without_deduplicating_and_cleans_up(
        self, mock_page
    ):
        navigator = PageNavigator(PageSession(mock_page))

        with navigator._watching_navigations() as hops:
            navigate(mock_page)
            navigate(mock_page)
            for callback in list(mock_page.listeners["framenavigated"]):
                callback(object())

        assert hops == [mock_page.url, mock_page.url]
        assert mock_page.listeners["framenavigated"] == []

    def test_cleans_up_when_the_watched_block_raises(self, mock_page):
        navigator = PageNavigator(PageSession(mock_page))

        with pytest.raises(RuntimeError, match="synthetic failure"):
            with navigator._watching_navigations():
                raise RuntimeError("synthetic failure")

        assert mock_page.listeners["framenavigated"] == []


class TestSettleNavigation:
    """The listener decides whether anything happened; the URL cannot."""

    class Clock:
        def __init__(self) -> None:
            self.now = 0.0

        def monotonic(self) -> float:
            return self.now

    @staticmethod
    def _sleep(clock, hops, page, schedule=()):
        """Advance the clock per poll, landing each hop at its own moment.

        Each hop replaces the document, which is what a reload and a redirect
        both do. A same-document change is spelled by leaving `time_origin`
        alone instead.
        """
        pending = list(schedule)

        async def sleep(seconds: float) -> None:
            clock.now += seconds
            while pending and pending[0] <= clock.now:
                pending.pop(0)
                hops.append("hop")
                page.time_origin += 1.0

        return sleep

    async def test_a_destroyed_context_reads_as_no_document(self, mock_page):
        """A navigation in flight takes the context the reading needs with it.

        The class patchright raises for that is `Error`, measured, and not a
        `RuntimeError`. A handler narrowed to the latter would turn the
        ordinary case this reading exists for into an unhandled exception,
        so the double is held to the real class.
        """
        navigator = PageNavigator(PageSession(mock_page))
        mock_page.evaluate = AsyncMock(
            side_effect=PatchrightError(
                "Page.evaluate: Execution context was destroyed, "
                "most likely because of a navigation."
            )
        )

        assert await navigator._document_origin() is None

    async def test_a_page_going_nowhere_costs_the_lag_and_not_the_quiet(
        self, mock_page
    ):
        """An ordinary failure has no navigation behind it.

        Charging it the quiet window spends half a second on every DOM error,
        and a call near its tool timeout loses the diagnostic it was about to
        build.
        """
        clock = self.Clock()
        navigator = PageNavigator(PageSession(mock_page))
        hops: list[str] = []

        with (
            patch.object(session_module, "time", clock),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                side_effect=self._sleep(clock, hops, mock_page),
            ),
        ):
            assert (
                await navigator._settle_navigation(hops, mock_page.time_origin) is False
            )

        assert clock.now < PageNavigator._URL_SETTLE_QUIET
        assert clock.now >= PageNavigator._URL_SETTLE_LAG

    async def test_a_reload_is_a_navigation_though_the_address_holds(self, mock_page):
        """A reload replaces the document and leaves the address alone.

        Comparing addresses calls the replacement the same page, so a picker
        served by a reload was read as search results. The event says so.
        """
        clock = self.Clock()
        navigator = PageNavigator(PageSession(mock_page))
        hops: list[str] = []

        with (
            patch.object(session_module, "time", clock),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                side_effect=self._sleep(clock, hops, mock_page, [0.05]),
            ),
        ):
            assert (
                await navigator._settle_navigation(hops, mock_page.time_origin) is True
            )

        assert mock_page.wait_for_load_state.await_count == 1

    async def test_a_chain_is_followed_to_its_last_hop(self, mock_page):
        """Hops are counted, not compared.

        A chain that returns to the route it started on reads as one that
        never left, and its last hop is what decides whether this is a
        checkpoint.
        """
        clock = self.Clock()
        navigator = PageNavigator(PageSession(mock_page))
        hops: list[str] = []

        with (
            patch.object(session_module, "time", clock),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                side_effect=self._sleep(clock, hops, mock_page, [0.05, 0.4]),
            ),
        ):
            assert (
                await navigator._settle_navigation(hops, mock_page.time_origin) is True
            )

        assert len(hops) == 2
        assert clock.now >= 0.4 + PageNavigator._URL_SETTLE_QUIET

    async def test_a_history_change_is_not_a_navigation(self, mock_page):
        """LinkedIn rewrites its own address, and the event cannot tell.

        `pushState`, `replaceState` and a hash change each fire
        `framenavigated` on the main frame, and a search page appends
        `currentJobId` that way by itself. Settling on the event alone charges
        every healthy page the quiet window plus a document wait plus the
        barrier check that follows from it. The document surviving is what
        says nothing was replaced.
        """
        clock = self.Clock()
        navigator = PageNavigator(PageSession(mock_page))
        origin = mock_page.time_origin
        navigate(mock_page, same_document=True)
        hops = ["https://www.linkedin.com/jobs/search/?currentJobId=1"]

        with (
            patch.object(session_module, "time", clock),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                side_effect=self._sleep(clock, hops, mock_page),
            ),
        ):
            assert await navigator._settle_navigation(hops, origin) is False

        assert clock.now >= PageNavigator._URL_SETTLE_LAG
        assert clock.now < PageNavigator._URL_SETTLE_QUIET
        assert mock_page.wait_for_load_state.await_count == 0

    async def test_a_redirect_behind_a_history_change_is_still_caught(self, mock_page):
        """The address is announced before the checkpoint commits.

        A search page names its selected job the moment a card is chosen, and
        a checkpoint arriving right behind it would be waved through by a
        settler that left on the first hop. The wait is for a replaced
        document, so the second hop is what ends it.
        """
        clock = self.Clock()
        navigator = PageNavigator(PageSession(mock_page))
        origin = mock_page.time_origin
        navigate(mock_page, same_document=True)
        hops = ["https://www.linkedin.com/jobs/search/?currentJobId=1"]

        with (
            patch.object(session_module, "time", clock),
            patch(
                "linkedin_mcp_server.linkedin.session.asyncio.sleep",
                side_effect=self._sleep(clock, hops, mock_page, [0.05]),
            ),
        ):
            assert await navigator._settle_navigation(hops, origin) is True

        assert mock_page.wait_for_load_state.await_count == 1


class TestProxyNavigationFailures:
    """A proxy outage during an ordinary tool call is reported as itself."""

    async def test_proxy_error_is_raised_instead_of_a_page_read_failure(
        self, mock_page
    ):
        navigator = PageNavigator(PageSession(mock_page))
        mock_page.goto = AsyncMock(
            side_effect=Exception("net::ERR_PROXY_CONNECTION_FAILED at …")
        )

        with pytest.raises(ProxyConnectionError):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

    async def test_proxy_error_is_converted_before_it_reaches_a_trace(self, mock_page):
        # The trace records the raw exception text, which for a proxy failure
        # can quote the proxy URL and put a password into trace.jsonl.
        navigator = PageNavigator(PageSession(mock_page))
        mock_page.goto = AsyncMock(
            side_effect=Exception("net::ERR_TUNNEL_CONNECTION_FAILED")
        )

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.record_page_trace",
                new_callable=AsyncMock,
            ) as mock_trace,
            pytest.raises(ProxyConnectionError),
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        recorded = [call.args[1] for call in mock_trace.await_args_list]
        assert "extractor-navigation-error" not in recorded

    async def test_ordinary_navigation_failure_is_unaffected(self, mock_page):
        navigator = PageNavigator(PageSession(mock_page))
        mock_page.goto = AsyncMock(side_effect=Exception("net::ERR_ABORTED"))

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            pytest.raises(Exception) as excinfo,
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        assert not isinstance(excinfo.value, ProxyConnectionError)


class TestNavigationFailureLogRedaction:
    """The navigation-failure log must not carry proxy credentials.

    It reaches the log even for errors the marker check does not recognise as
    proxy faults, and that log is what users paste into issue reports.
    """

    async def test_credentials_are_redacted_from_the_log(
        self, mock_page, monkeypatch, caplog
    ):
        import logging

        from linkedin_mcp_server.config.schema import AppConfig

        config = AppConfig()
        config.browser.proxy_server = "http://gate.example:7000"
        config.browser.proxy_username = "acctzone9"
        config.browser.proxy_password = "s3cr3t"
        monkeypatch.setattr("linkedin_mcp_server.config.get_config", lambda: config)

        navigator = PageNavigator(PageSession(mock_page))
        # No proxy marker, so it is not converted and reaches the logger.
        mock_page.goto = AsyncMock(
            side_effect=Exception(
                "failed via http://acctzone9:s3cr3t@gate.example:7000"
            )
        )

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            caplog.at_level(logging.WARNING),
            pytest.raises(Exception),
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        assert "s3cr3t" not in caplog.text
        assert "acctzone9" not in caplog.text


class TestNavigationFailureCrossesTheToolBoundaryClean:
    """The re-raised exception itself must be credential-free.

    Redacting the extractor's own trace and log is not enough: everything
    downstream logs the exception too, starting with the catch-all in
    error_handler and FastMCP's handler above it.
    """

    async def test_reraised_exception_carries_no_credentials(
        self, mock_page, monkeypatch
    ):
        from linkedin_mcp_server.config.schema import AppConfig

        config = AppConfig()
        config.browser.proxy_server = "http://gate.example:7000"
        config.browser.proxy_username = "acctzone9"
        config.browser.proxy_password = "s3cr3t"
        monkeypatch.setattr("linkedin_mcp_server.config.get_config", lambda: config)

        navigator = PageNavigator(PageSession(mock_page))
        mock_page.goto = AsyncMock(
            side_effect=Exception(
                "failed via http://acctzone9:s3cr3t@gate.example:7000"
            )
        )

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            pytest.raises(Exception) as excinfo,
        ):
            await navigator._goto_with_auth_checks(
                "https://www.linkedin.com/in/testuser/"
            )

        assert "s3cr3t" not in str(excinfo.value)
        assert "acctzone9" not in str(excinfo.value)
        # The raw error must not survive as a cause either: the handlers
        # downstream print the whole chain.
        assert excinfo.value.__cause__ is None


class TestARestrictedAccountStopsTheRead:
    """LinkedIn's restriction page is neither content nor a login to redo."""

    @pytest.mark.parametrize(
        "navigation_fails", [False, True], ids=["redirect", "failed navigation"]
    )
    async def test_the_restriction_page_raises_before_extraction(
        self, mock_page, navigation_fails: bool
    ):
        async def land_on_the_restriction(*_args, **_kwargs):
            navigate(
                mock_page,
                "https://www.linkedin.com/flagship-web/login/login-restriction/",
            )
            if navigation_fails:
                raise PatchrightError("net::ERR_ABORTED")

        mock_page.goto = AsyncMock(side_effect=land_on_the_restriction)
        session = PageSession(mock_page)
        capture = SectionCapture(
            session, PageNavigator(session), PageContentReader(session)
        )

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            pytest.raises(AccountRestrictedError, match="identity verification"),
        ):
            await capture.extract_page(
                "https://www.linkedin.com/company/testco/posts/",
                section_name="posts",
            )


class TestALandingOffLinkedInStopsTheRead:
    """A portal or filter answering in LinkedIn's place is not the page asked for."""

    @pytest.mark.parametrize(
        "landing",
        [
            "https://portal.invalid/login",
            "https://linkedin.com.filter.example/in/testuser/",
            "about:blank",
        ],
    )
    async def test_the_navigation_refuses_it_before_any_auth_check(
        self, mock_page, landing: str
    ):
        # What a LinkedIn sign-in page would show, so only the host can tell
        # the two apart.
        mock_page.title = AsyncMock(return_value="LinkedIn Login")

        async def land_off_linkedin(*_args, **_kwargs):
            navigate(mock_page, landing)

        mock_page.goto = AsyncMock(side_effect=land_off_linkedin)
        navigator = PageNavigator(PageSession(mock_page))

        with (
            patch(
                "linkedin_mcp_server.linkedin.navigation.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=True,
            ) as remember_me,
            pytest.raises(OffLinkedInLandingError) as excinfo,
        ):
            await navigator._navigate_to_page("https://www.linkedin.com/in/testuser/")

        assert not isinstance(excinfo.value, AuthenticationError)
        remember_me.assert_not_awaited()
        assert mock_page.goto.await_count == 1

    async def test_a_read_the_redirect_cut_short_reports_where_it_went(self, mock_page):
        """The redirect lands mid-read and takes the read's context with it."""

        async def leave_mid_read(script, *_args, **_kwargs):
            if "timeOrigin" in script:
                return mock_page.time_origin
            # Only the content read, after navigation has judged the page.
            if "selectors" not in script:
                return ""
            navigate(mock_page, "https://portal.invalid/interstitial")
            raise PatchrightError(
                "Page.evaluate: Execution context was destroyed, most likely "
                "because of a navigation."
            )

        mock_page.evaluate = AsyncMock(side_effect=leave_mid_read)
        session = PageSession(mock_page)
        capture = SectionCapture(
            session, PageNavigator(session), PageContentReader(session)
        )

        with (
            patch.object(session_module, "scroll_to_bottom", new_callable=AsyncMock),
            patch.object(session_module, "detect_rate_limit", new_callable=AsyncMock),
            pytest.raises(OffLinkedInLandingError, match="portal.invalid"),
        ):
            await capture.extract_page(
                "https://www.linkedin.com/in/testuser/", section_name="main_profile"
            )

    async def test_a_request_that_failed_outright_keeps_its_own_error(self, mock_page):
        """The browser's error page is the failure itself, not a portal."""

        async def fail_to_resolve(*_args, **_kwargs):
            navigate(mock_page, "chrome-error://chromewebdata/")
            raise PatchrightError("net::ERR_NAME_NOT_RESOLVED")

        mock_page.goto = AsyncMock(side_effect=fail_to_resolve)
        session = PageSession(mock_page)
        capture = SectionCapture(
            session, PageNavigator(session), PageContentReader(session)
        )

        result = await capture.extract_page(
            "https://www.linkedin.com/in/testuser/", section_name="main_profile"
        )

        assert result.text == ""
        assert result.error is not None
        assert "ERR_NAME_NOT_RESOLVED" in result.error["error_message"]
