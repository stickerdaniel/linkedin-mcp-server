"""How the profile lease is wired into the tool path and destructive operations.

`test_profile_lease.py` covers the lock itself. These tests cover the promises
that make it safe to rely on: contention never looks like an authentication
failure, and nothing deletes or moves the profile while a process is using it.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastmcp.exceptions import ToolError

from linkedin_mcp_server.exceptions import BrowserBusyError
from linkedin_mcp_server.profile_lease import get_profile_lease
from linkedin_mcp_server.sequential_tool_middleware import (
    SequentialToolExecutionMiddleware,
)
from linkedin_mcp_server.session_state import clear_auth_state, rotate_source_profile

_WORKER = Path(__file__).parent / "helpers" / "profile_lease_worker.py"


def _await_line(process: subprocess.Popen[str], expected: str) -> None:
    """Block until *process* prints a line containing *expected*.

    Fails rather than hangs when the worker dies early: ``readline`` returns
    ``""`` forever at EOF, so a loop that only checked its content would spin
    until the CI job's own timeout with no explanation.
    """
    assert process.stdout is not None
    while True:
        line = process.stdout.readline()
        if expected in line:
            return
        if line == "":  # EOF: the worker will never say anything more
            break
    stderr = process.stderr.read() if process.stderr else ""
    raise AssertionError(
        f"worker exited (status {process.poll()}) without reporting "
        f"{expected!r}: {stderr}"
    )


def _hold_profile(auth_root: Path, seconds: float) -> subprocess.Popen[str]:
    """Spawn a process that owns *auth_root*'s lease, and wait until it does."""
    process = subprocess.Popen(
        [sys.executable, str(_WORKER), "hold", str(auth_root), str(seconds)],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _await_line(process, "HELD")
    except AssertionError:
        process.kill()
        raise
    return process


def _signs_in(opened: list[bool] | None = None, *, then=None):
    """The browser half of a login that signs in, writing what Chromium would.

    Only the browser is replaced: the attempt directory, the lease and the
    promotion are the real ones.
    """

    async def body(pending, *, config, state, stop_when=None, login_viewer=False):
        if opened is not None:
            opened.append(True)
        (pending.profile_dir / "Default").mkdir(parents=True)
        (pending.profile_dir / "Default" / "Cookies").write_text("fresh")
        pending.cookie_path.write_text("[]")
        if then is not None:
            then(pending)
        state.close_confirmed = True
        return True

    return body


def _write_session(profile_dir: Path) -> str:
    """Put a usable session on disk and return its generation."""
    from linkedin_mcp_server.session_state import (
        portable_cookie_path,
        write_source_state,
    )

    (profile_dir / "Default").mkdir(parents=True, exist_ok=True)
    (profile_dir / "Default" / "Cookies").write_text("placeholder")
    portable_cookie_path(profile_dir).write_text("[]")
    return write_source_state(profile_dir).login_generation


def _call_context(tool_name: str = "get_person_profile") -> MagicMock:
    context = MagicMock()
    context.message.name = tool_name
    context.fastmcp_context = None
    return context


class TestBusyIsNotAnAuthFailure:
    """The single most important guarantee in this change.

    `AuthenticationError` is routed into `invalidate_auth_and_trigger_relogin`,
    which force-retires the shared profile. If contention were classified that
    way, a process that merely lost a race would destroy every other process's
    session — the exact opposite of what the lease is for.
    """

    def test_busy_error_is_not_an_authentication_error(self) -> None:
        from linkedin_mcp_server.core.exceptions import AuthenticationError
        from linkedin_mcp_server.exceptions import LinkedInMCPError

        assert issubclass(BrowserBusyError, LinkedInMCPError)
        assert not issubclass(BrowserBusyError, AuthenticationError)

    def test_error_handler_reports_it_without_issue_diagnostics(self) -> None:
        from linkedin_mcp_server.error_handler import raise_tool_error

        with pytest.raises(ToolError) as excinfo:
            raise_tool_error(BrowserBusyError(), "get_person_profile")

        message = str(excinfo.value)
        assert "using the browser" in message
        assert "session was not changed" in message
        # A bug report would carry diagnostics; contention is not a bug.
        assert "issue" not in message.lower()

    async def test_middleware_reports_busy_without_triggering_relogin(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("BROWSER_WAIT", "0.5")

        holder = _hold_profile(tmp_path, 30)
        try:
            lease = get_profile_lease(tmp_path / "profile")
            with (
                patch(
                    "linkedin_mcp_server.sequential_tool_middleware.get_profile_lease",
                    return_value=lease,
                ),
                patch(
                    "linkedin_mcp_server.bootstrap.invalidate_auth_and_trigger_relogin",
                    new_callable=AsyncMock,
                ) as relogin,
            ):
                middleware = SequentialToolExecutionMiddleware()
                call_next = AsyncMock()

                with pytest.raises(ToolError, match="using the browser"):
                    await middleware.on_call_tool(_call_context(), call_next)

                call_next.assert_not_awaited()
                relogin.assert_not_awaited()
        finally:
            holder.kill()
            holder.wait(timeout=10)


class TestDestructiveOperationsRefuse:
    def test_rotate_refuses_while_another_process_owns_the_profile(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profile = tmp_path / "profile"
        profile.mkdir(parents=True)
        (profile / "Default").mkdir()
        (profile / "Default" / "Cookies").write_text("x")

        holder = _hold_profile(tmp_path, 30)
        try:
            with pytest.raises(RuntimeError, match="in use by another process"):
                rotate_source_profile(profile)
            assert (profile / "Default" / "Cookies").exists(), (
                "the profile was moved despite another process using it"
            )
        finally:
            holder.kill()
            holder.wait(timeout=10)

    def test_clear_refuses_while_another_process_owns_the_profile(
        self, tmp_path: Path
    ) -> None:
        profile = tmp_path / "profile"
        profile.mkdir(parents=True)
        (profile / "Default").mkdir()
        (profile / "Default" / "Cookies").write_text("x")

        holder = _hold_profile(tmp_path, 30)
        try:
            with pytest.raises(RuntimeError, match="in use by another process"):
                clear_auth_state(profile)
            assert (profile / "Default" / "Cookies").exists(), (
                "the profile was deleted out from under a live browser"
            )
        finally:
            holder.kill()
            holder.wait(timeout=10)

    def test_rotate_refuses_while_this_process_has_a_browser_open(
        self, tmp_path: Path
    ) -> None:
        """The reference count alone cannot answer "is our own Chromium live?".

        A destructive helper asking our own lease for a reference simply gets
        one, so without an explicit flag rotation would move the profile out
        from under this process's running browser. That matters most after a
        close whose shutdown could not be confirmed, where the lease is kept
        precisely because Chromium may still be alive.
        """
        profile = tmp_path / "profile"
        profile.mkdir(parents=True)
        (profile / "Default").mkdir()
        (profile / "Default" / "Cookies").write_text("x")

        lease = get_profile_lease(profile)
        assert lease.try_acquire()
        lease.mark_browser_open()
        try:
            with pytest.raises(RuntimeError, match="browser open on the profile"):
                rotate_source_profile(profile)
            with pytest.raises(RuntimeError, match="browser open on the profile"):
                clear_auth_state(profile)
            assert (profile / "Default" / "Cookies").exists()
        finally:
            lease.mark_browser_closed()
            lease.release()

    def test_rotate_proceeds_once_our_browser_is_confirmed_closed(
        self, tmp_path: Path
    ) -> None:
        profile = tmp_path / "profile"
        profile.mkdir(parents=True)
        (profile / "Default").mkdir()
        (profile / "Default" / "Cookies").write_text("x")

        lease = get_profile_lease(profile)
        assert lease.try_acquire()
        lease.mark_browser_open()
        lease.mark_browser_closed()
        lease.release()

        assert rotate_source_profile(profile) is not None

    def test_rotate_succeeds_once_the_profile_is_free(self, tmp_path: Path) -> None:
        profile = tmp_path / "profile"
        profile.mkdir(parents=True)
        (profile / "Default").mkdir()
        (profile / "Default" / "Cookies").write_text("x")

        backup = rotate_source_profile(profile)
        assert backup is not None
        assert (backup / "profile" / "Default" / "Cookies").exists()


class TestMutationHoldsTheProfile:
    """The lease is held *through* the mutation, not merely checked before it.

    Checking and releasing first leaves a window in which another process
    launches Chromium against the very files being moved.
    """

    def test_rotation_holds_the_lease_while_it_moves_files(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        profile = tmp_path / "profile"
        profile.mkdir(parents=True)
        (profile / "Default").mkdir()
        (profile / "Default" / "Cookies").write_text("x")

        import shutil as shutil_module

        from linkedin_mcp_server import session_state

        observed: list[bool] = []
        real_move = shutil_module.move

        def spy(src: str, dst: str):  # type: ignore[no-untyped-def]
            # Ask a *separate* lease object, so this reflects what another
            # process would see rather than our own reference count.
            from linkedin_mcp_server.profile_lease import ProfileLease

            probe = ProfileLease(tmp_path)
            free = probe.try_acquire()
            if free:
                probe.release()
            observed.append(free)
            return real_move(src, dst)

        monkeypatch.setattr(session_state.shutil, "move", spy)
        assert rotate_source_profile(profile) is not None

        assert observed, "rotation moved nothing, so the test proved nothing"
        assert not any(observed), (
            "the profile was acquirable mid-rotation: another process could have "
            "launched Chromium against the files being moved"
        )


class TestIdleOwnerHandsOver:
    """An owner that has gone idle must still notice a waiter.

    Probing only after each tool call is not enough: a process that announces
    itself once the owner has stopped working would wait out its whole budget
    and get a busy error while the owner sat doing nothing.
    """

    async def test_poller_releases_the_profile_to_a_waiter(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import asyncio

        from linkedin_mcp_server.drivers import browser as browser_module

        monkeypatch.setattr(browser_module, "_HANDOFF_POLL_INTERVAL_SECONDS", 0.05)

        lease = get_profile_lease(tmp_path / "profile")
        assert lease.try_acquire()
        lease.mark_browser_open()

        fake_browser = MagicMock()
        fake_browser.close = AsyncMock(return_value=True)

        with patch.multiple(
            browser_module,
            _browser=fake_browser,
            _browser_cookie_export_path=None,
            _browser_lease=lease,
        ):
            watcher = asyncio.create_task(browser_module.watch_for_handoff_requests())
            waiter = subprocess.Popen(
                [
                    sys.executable,
                    str(_WORKER),
                    "announce",
                    # The auth root is the profile's *parent*, which is tmp_path
                    # itself. Deriving it by trimming the "/profile" suffix off
                    # the string worked only on POSIX separators.
                    str(tmp_path),
                    "5",
                ],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                _await_line(waiter, "ANNOUNCED")

                # No tool call happens here: only the poller can notice.
                deadline = time.monotonic() + 5
                while time.monotonic() < deadline and lease.held:
                    await asyncio.sleep(0.05)

                assert not lease.held, (
                    "an idle owner never handed the profile to a waiting process"
                )
                fake_browser.close.assert_awaited()
            finally:
                watcher.cancel()
                waiter.kill()
                waiter.wait(timeout=10)


class TestPollerDoesNotInterruptWork:
    """The poller runs outside the tool-call lock, so it must not close a
    browser a call is currently using: the tool holds a Page from it and would
    fail with a closed-target error."""

    async def test_poller_leaves_an_in_flight_call_alone(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from linkedin_mcp_server.drivers import browser as browser_module

        lease = get_profile_lease(tmp_path / "profile")
        assert lease.try_acquire()
        lease.mark_browser_open()

        fake_browser = MagicMock()
        fake_browser.close = AsyncMock(return_value=True)

        waiter = subprocess.Popen(
            [sys.executable, str(_WORKER), "announce", str(tmp_path), "5"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _await_line(waiter, "ANNOUNCED")

            with patch.multiple(
                browser_module,
                _browser=fake_browser,
                _browser_cookie_export_path=None,
                _browser_lease=lease,
            ):
                browser_module.note_call_started()
                closed = await browser_module.release_profile_if_idle_or_requested()
                assert not closed, "the poller closed a browser mid tool call"
                fake_browser.close.assert_not_awaited()

                # Once the call finishes and the hold window has passed, the
                # handoff goes through.
                browser_module.note_activity()
                monkeypatch.setenv("BROWSER_MIN_HOLD", "0")
                from linkedin_mcp_server.config import reset_config

                reset_config()
                assert await browser_module.release_profile_if_idle_or_requested()
                fake_browser.close.assert_awaited()
        finally:
            waiter.kill()
            waiter.wait(timeout=10)

    async def test_a_call_arriving_during_the_close_still_keeps_the_browser(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The guard runs before the lifecycle lock, so it can go stale.

        Taking that lock waits on any close already in progress, across the
        cookie export and the Chromium teardown. A call that starts inside that
        wait was not there when the counter was read, and the sibling test above
        cannot see it: there the call is already in flight when the decision is
        taken.
        """
        import asyncio

        from linkedin_mcp_server.config import reset_config
        from linkedin_mcp_server.drivers import browser as browser_module

        monkeypatch.setenv("BROWSER_MIN_HOLD", "0")
        reset_config()

        lease = get_profile_lease(tmp_path / "profile")
        assert lease.try_acquire()
        lease.mark_browser_open()

        fake_browser = MagicMock()
        fake_browser.close = AsyncMock(return_value=True)

        waiter = subprocess.Popen(
            [sys.executable, str(_WORKER), "announce", str(tmp_path), "5"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _await_line(waiter, "ANNOUNCED")

            with patch.multiple(
                browser_module,
                _browser=fake_browser,
                _browser_cookie_export_path=None,
                _browser_lease=lease,
                # `asyncio.Lock` binds to a loop the first time an acquire has
                # to *wait*: the uncontended path returns before `_get_loop()`
                # is ever called, which is why the rest of the suite never
                # notices. Contending it is the whole point here, and the
                # module-level lock outlives every test while each test gets a
                # fresh loop, so this one brings its own.
                _browser_lifecycle_lock=asyncio.Lock(),
            ):
                browser_module.note_activity()  # a call just finished

                # Holding the lock is what a close in progress does, and it is
                # the only way to open this window deterministically.
                await browser_module._browser_lifecycle_lock.acquire()
                handover = asyncio.create_task(
                    browser_module.release_profile_if_idle_or_requested()
                )
                try:
                    # Let the decision run until it blocks on the lock. It
                    # cannot get past that while this test holds it.
                    for _ in range(20):
                        await asyncio.sleep(0)
                    assert not handover.done(), (
                        "the handover finished without waiting for the lock, so "
                        "this test never opened the window it is about"
                    )

                    browser_module.note_call_started()
                finally:
                    browser_module._browser_lifecycle_lock.release()

                closed = await handover

            assert not closed, (
                "a tool call that started while the close waited for the "
                "lifecycle lock had its browser closed underneath it"
            )
            fake_browser.close.assert_not_awaited()
            assert lease.held, "the profile was handed away from a running call"
        finally:
            waiter.kill()
            waiter.wait(timeout=10)
            browser_module.note_activity()
            lease.mark_browser_closed()
            lease.release()

    async def test_a_call_arriving_after_the_recheck_still_keeps_the_browser(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The narrower window, one scheduling point later than the test above.

        Checking the counter and then starting the teardown as a task leaves a
        gap: `asyncio.create_task` does not begin the coroutine, so anything
        already runnable goes first. A tool call in that gap takes the live
        browser through the fast path in `get_or_create_browser` and then has it
        closed underneath it. The sibling test cannot see this: it starts its
        call before the lock is released, so the check has not run yet.
        """
        import asyncio

        from linkedin_mcp_server.config import reset_config
        from linkedin_mcp_server.drivers import browser as browser_module

        monkeypatch.setenv("BROWSER_MIN_HOLD", "0")
        reset_config()

        lease = get_profile_lease(tmp_path / "profile")
        assert lease.try_acquire()
        lease.mark_browser_open()

        fake_browser = MagicMock()
        fake_browser.close = AsyncMock(return_value=True)

        # What the teardown saw, rather than only what it did: an assertion on
        # the outcome alone would pass on a close that merely lost its own race.
        seen: dict[str, int] = {}
        real_teardown = browser_module._close_browser_locked

        async def watched_teardown() -> None:
            seen["calls_in_flight"] = browser_module._calls_in_flight
            await real_teardown()

        waiter = subprocess.Popen(
            [sys.executable, str(_WORKER), "announce", str(tmp_path), "5"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _await_line(waiter, "ANNOUNCED")

            with patch.multiple(
                browser_module,
                _browser=fake_browser,
                _browser_cookie_export_path=None,
                _browser_lease=lease,
                _close_browser_locked=watched_teardown,
                # Its own, for the loop-binding reason given in the sibling
                # test above.
                _browser_lifecycle_lock=asyncio.Lock(),
            ):
                browser_module.note_activity()  # a call just finished
                arrive = asyncio.Event()

                async def a_tool_call_starts() -> None:
                    await arrive.wait()
                    browser_module.note_call_started()

                await browser_module._browser_lifecycle_lock.acquire()
                handover = asyncio.create_task(
                    browser_module.release_profile_if_idle_or_requested()
                )
                call = asyncio.create_task(a_tool_call_starts())
                # Both park: the handover on the lock, the call on the event.
                for _ in range(10):
                    await asyncio.sleep(0)
                assert not handover.done() and not call.done(), (
                    "neither task parked, so this test never built the ordering "
                    "it is about"
                )

                # Releasing the lock schedules the handover; setting the event
                # schedules the call immediately behind it. So the handover
                # runs, decides, and yields, and the call runs next.
                browser_module._browser_lifecycle_lock.release()
                arrive.set()

                closed = await handover
                await call

            assert not closed, (
                "a tool call that started one scheduling point after the "
                "re-check had its browser closed underneath it"
            )
            assert "calls_in_flight" not in seen, (
                f"the teardown ran anyway, with {seen.get('calls_in_flight')} "
                "calls in flight"
            )
            fake_browser.close.assert_not_awaited()
            assert lease.held, "the profile was handed away from a running call"
        finally:
            waiter.kill()
            waiter.wait(timeout=10)
            browser_module.note_activity()
            lease.mark_browser_closed()
            lease.release()


class TestMinimumHoldWindow:
    """The hold window bounds how often ownership can move.

    Every handoff costs a browser reopen, and a reopen re-validates `/feed/`, so
    two busy clients trading the browser on every call would multiply LinkedIn
    requests. The window is measured from when the profile was taken, not from
    idleness: by the time the check runs the call has already finished, so an
    idle-based test would always pass and the window would silently never apply.
    """

    async def test_recent_owner_keeps_the_browser(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from linkedin_mcp_server.drivers import browser as browser_module

        monkeypatch.setenv("BROWSER_MIN_HOLD", "300")

        lease = get_profile_lease(tmp_path / "profile")
        assert lease.try_acquire()
        lease.mark_browser_open()

        fake_browser = MagicMock()
        fake_browser.close = AsyncMock(return_value=True)

        waiter = subprocess.Popen(
            [sys.executable, str(_WORKER), "announce", str(tmp_path), "5"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            _await_line(waiter, "ANNOUNCED")

            with patch.multiple(
                browser_module,
                _browser=fake_browser,
                _browser_cookie_export_path=None,
                _browser_lease=lease,
            ):
                browser_module.note_activity()  # a call just finished
                closed = await browser_module.release_profile_if_idle_or_requested()

            assert not closed, (
                "handed the browser over inside the hold window, so busy clients "
                "would trade it on every call and multiply feed validations"
            )
            fake_browser.close.assert_not_awaited()
        finally:
            waiter.kill()
            waiter.wait(timeout=10)
            lease.mark_browser_closed()
            lease.release()

    async def test_an_owner_at_the_end_of_the_window_hands_over(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from linkedin_mcp_server.config import get_config, reset_config
        from linkedin_mcp_server.drivers import browser as browser_module

        monkeypatch.setenv("BROWSER_MIN_HOLD", "20")
        reset_config()

        lease = MagicMock()
        lease.handoff_requested.return_value = True
        lease.held_seconds = get_config().browser.browser_min_hold_seconds
        fake_browser = MagicMock()
        fake_browser.close = AsyncMock(return_value=True)

        with patch.multiple(
            browser_module,
            _browser=fake_browser,
            _browser_cookie_export_path=None,
            _browser_lease=lease,
        ):
            browser_module.note_activity()
            closed = await browser_module.release_profile_if_idle_or_requested()

        assert closed, (
            "an owner that held the profile for exactly the hold window kept it, "
            "so the waiter is told to wait past the window it was promised"
        )
        fake_browser.close.assert_awaited_once()
        lease.release.assert_called_once()


class TestTheHandoffAsksTheLeaseTheBrowserHolds:
    """Both handoff questions are about the profile this browser is sitting on.

    Every other test in this file gives the retained lease and the registry the
    same object, so none of them can see which one the code consulted. These two
    hand out different objects. `handoff_requested()` probes a file under the
    lease's own auth root, so a resolved one answers about a profile nobody is
    waiting for; `held_seconds` counts from acquisition, so a fresh one reports
    zero and the hold window never elapses. The second is the failure that would
    strand a waiter outright.
    """

    @staticmethod
    def _leases(*, retained_wants_handoff: bool, retained_held: float):
        retained = MagicMock()
        retained.handoff_requested.return_value = retained_wants_handoff
        retained.held_seconds = retained_held

        # What the registry would hand back for whatever path the config points
        # at now: nobody waiting on it, and taken a moment ago.
        resolved = MagicMock()
        resolved.handoff_requested.return_value = False
        resolved.held_seconds = 0.0
        return retained, resolved

    async def test_the_waiter_is_the_retained_leases_waiter(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from linkedin_mcp_server.config import reset_config
        from linkedin_mcp_server.drivers import browser as browser_module

        monkeypatch.setenv("BROWSER_MIN_HOLD", "0")
        reset_config()

        retained, resolved = self._leases(
            retained_wants_handoff=True, retained_held=300.0
        )
        fake_browser = MagicMock()
        fake_browser.close = AsyncMock(return_value=True)

        with (
            patch.multiple(
                browser_module,
                _browser=fake_browser,
                _browser_cookie_export_path=None,
                _browser_lease=retained,
            ),
            patch.object(
                browser_module, "get_profile_lease", return_value=resolved
            ) as looked_up,
        ):
            browser_module.note_activity()  # a call just finished
            closed = await browser_module.release_profile_if_idle_or_requested()

        assert closed, (
            "a process waiting on the profile this browser holds was ignored, "
            "because the handoff probe went to a lease resolved from the path"
        )
        fake_browser.close.assert_awaited()
        looked_up.assert_not_called()
        resolved.handoff_requested.assert_not_called()

    async def test_the_hold_window_runs_from_the_retained_acquisition(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from linkedin_mcp_server.config import reset_config
        from linkedin_mcp_server.drivers import browser as browser_module

        monkeypatch.setenv("BROWSER_MIN_HOLD", "60")
        reset_config()

        retained, resolved = self._leases(
            retained_wants_handoff=True, retained_held=300.0
        )
        # Same answer on the waiter, so only the hold window can decide this one.
        resolved.handoff_requested.return_value = True

        fake_browser = MagicMock()
        fake_browser.close = AsyncMock(return_value=True)

        with (
            patch.multiple(
                browser_module,
                _browser=fake_browser,
                _browser_cookie_export_path=None,
                _browser_lease=retained,
            ),
            patch.object(
                browser_module, "get_profile_lease", return_value=resolved
            ) as looked_up,
        ):
            browser_module.note_activity()
            closed = await browser_module.release_profile_if_idle_or_requested()

        assert closed, (
            "an owner well past its hold window refused to hand over, because "
            "the window was measured from a lease acquired just now"
        )
        fake_browser.close.assert_awaited()
        looked_up.assert_not_called()


class TestAFailedLoginLeavesTheSession:
    """A login that does not sign in never touches the previous session.

    The browser runs in an attempt directory of its own, so nothing has to be
    restored: the source is only replaced once a new session exists.
    """

    async def test_the_previous_session_is_still_there(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from linkedin_mcp_server import setup as setup_module

        profile = tmp_path / "profile"
        profile.mkdir(parents=True)
        (profile / "Default").mkdir()
        (profile / "Default" / "Cookies").write_text("previous session")

        async def failing_login(pending, *, config, state, **_kwargs):  # type: ignore[no-untyped-def]
            state.close_confirmed = True  # the browser did close cleanly
            return False

        monkeypatch.setattr(setup_module, "_login_into_fresh_profile", failing_login)
        monkeypatch.setattr(setup_module, "close_browser", AsyncMock(return_value=None))

        assert await setup_module.interactive_login(profile) is False
        assert (profile / "Default" / "Cookies").read_text() == "previous session"


class TestConfirmedClose:
    """The lease is released only when Chromium is confirmed gone.

    `BrowserManager.close()` bounds its cleanup steps and swallows their
    failures, so it can return while Chromium is still running. Releasing the
    profile then would hand it to another process mid-shutdown.
    """

    async def test_unconfirmed_close_keeps_the_lease(self, tmp_path: Path) -> None:
        from linkedin_mcp_server.drivers import browser as browser_module

        lease = get_profile_lease(tmp_path / "profile")
        assert lease.try_acquire()

        fake_browser = MagicMock()
        fake_browser.close = AsyncMock(return_value=False)  # shutdown not confirmed

        monkey = patch.multiple(
            browser_module,
            _browser=fake_browser,
            _browser_cookie_export_path=None,
            _browser_lease=lease,
        )
        with monkey:
            with patch.object(browser_module, "get_profile_lease", return_value=lease):
                await browser_module.close_browser()

        assert lease.held, "the lease was released on an unconfirmed close"
        lease.release()

    async def test_a_cancelled_close_keeps_the_lease_on_the_retry(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The real manager, because the hole was in its answer, not the caller's.

        A cancel mid-teardown leaves the handles taken and Chromium possibly
        running. The retry that follows used to find nothing left to close and
        report success from that alone, which released the profile to the next
        process.
        """
        import asyncio

        from linkedin_mcp_server.core.browser import BrowserManager
        from linkedin_mcp_server.drivers import browser as browser_module

        lease = get_profile_lease(tmp_path / "profile")
        assert lease.try_acquire()

        entered = asyncio.Event()

        async def never_returns() -> None:
            entered.set()
            await asyncio.sleep(3600)

        manager = BrowserManager(user_data_dir=tmp_path / "profile")
        manager._context = MagicMock(close=AsyncMock(side_effect=never_returns))
        manager._playwright = MagicMock(stop=AsyncMock())
        monkeypatch.setattr(
            "linkedin_mcp_server.core.browser.drain_browser_process_marker",
            # Chromium is still there to be found
            lambda _marker, **_containment: False,
        )

        cancelled = asyncio.ensure_future(manager.close())
        await entered.wait()
        cancelled.cancel()
        with pytest.raises(asyncio.CancelledError):
            await cancelled

        with patch.multiple(
            browser_module,
            _browser=manager,
            _browser_cookie_export_path=None,
            _browser_lease=lease,
        ):
            with patch.object(browser_module, "get_profile_lease", return_value=lease):
                await browser_module.close_browser()

        assert lease.held, "the retry released the profile it could not prove free"
        lease.release()

    async def test_confirmed_close_releases_the_lease(self, tmp_path: Path) -> None:
        from linkedin_mcp_server.drivers import browser as browser_module

        lease = get_profile_lease(tmp_path / "profile")
        assert lease.try_acquire()

        fake_browser = MagicMock()
        fake_browser.close = AsyncMock(return_value=True)

        with patch.multiple(
            browser_module,
            _browser=fake_browser,
            _browser_cookie_export_path=None,
            _browser_lease=lease,
        ):
            with patch.object(browser_module, "get_profile_lease", return_value=lease):
                await browser_module.close_browser()

        assert not lease.held


class TestALoginDoesNotHoldTheProfile:
    """The login browser opens while another process holds the profile.

    Only the promotion takes the source lease, and only once the browser has
    closed. Past the handover window an explicit login reports the browser
    busy and leaves the source as it was; a guarded one whose peer published
    meanwhile reports success.
    """

    async def test_the_browser_opens_while_a_holder_keeps_it_and_promotion_waits(
        self, isolate_profile_dir, monkeypatch
    ):
        from linkedin_mcp_server.session_state import load_source_state
        from linkedin_mcp_server.setup import interactive_login

        holder = _hold_profile(isolate_profile_dir.parent, seconds=2.0)
        held_since = time.monotonic()
        held_at_launch: list[bool] = []

        def note(_pending) -> None:
            held_at_launch.append(holder.poll() is None)

        monkeypatch.setattr(
            "linkedin_mcp_server.setup._login_into_fresh_profile",
            _signs_in(then=note),
        )
        monkeypatch.setattr("linkedin_mcp_server.setup.close_browser", AsyncMock())

        try:
            assert await interactive_login(isolate_profile_dir) is True
            assert time.monotonic() - held_since >= 1.0
        finally:
            holder.wait(timeout=10)

        assert held_at_launch == [True]
        assert load_source_state(isolate_profile_dir) is not None

    async def test_past_the_deadline_an_explicit_login_is_busy_and_changes_nothing(
        self, isolate_profile_dir, monkeypatch
    ):
        from linkedin_mcp_server.exceptions import BrowserBusyError
        from linkedin_mcp_server.login_attempt import attempts_root
        from linkedin_mcp_server.session_state import load_source_state
        from linkedin_mcp_server.setup import interactive_login

        previous = _write_session(isolate_profile_dir)
        holder = _hold_profile(isolate_profile_dir.parent, seconds=30)

        monkeypatch.setattr(
            "linkedin_mcp_server.setup.PROFILE_HANDOVER_WAIT_SECONDS", 0.3
        )
        monkeypatch.setattr("linkedin_mcp_server.setup.close_browser", AsyncMock())
        monkeypatch.setattr(
            "linkedin_mcp_server.setup._login_into_fresh_profile", _signs_in()
        )

        try:
            with pytest.raises(BrowserBusyError):
                await interactive_login(isolate_profile_dir)
        finally:
            holder.kill()
            holder.wait(timeout=10)

        state = load_source_state(isolate_profile_dir)
        assert state is not None and state.login_generation == previous
        assert list(attempts_root(isolate_profile_dir).iterdir()) == []

    async def test_a_guarded_login_whose_peer_published_while_it_waited_succeeds(
        self, isolate_profile_dir, monkeypatch
    ):
        from linkedin_mcp_server import profile_lease
        from linkedin_mcp_server.session_state import load_source_state
        from linkedin_mcp_server.setup import interactive_login

        holder = _hold_profile(isolate_profile_dir.parent, seconds=30)
        published: list[str] = []
        real_acquire = profile_lease.ProfileLease.acquire

        async def peer_publishes_as_we_ask(self, timeout):
            if not published:
                published.append(_write_session(isolate_profile_dir))
            return await real_acquire(self, timeout)

        monkeypatch.setattr(
            profile_lease.ProfileLease, "acquire", peer_publishes_as_we_ask
        )
        monkeypatch.setattr(
            "linkedin_mcp_server.setup.PROFILE_HANDOVER_WAIT_SECONDS", 0.3
        )
        monkeypatch.setattr("linkedin_mcp_server.setup.close_browser", AsyncMock())
        monkeypatch.setattr(
            "linkedin_mcp_server.setup._login_into_fresh_profile", _signs_in()
        )

        try:
            assert (
                await interactive_login(isolate_profile_dir, superseded_by=None) is True
            )
        finally:
            holder.kill()
            holder.wait(timeout=10)

        state = load_source_state(isolate_profile_dir)
        assert state is not None and state.login_generation == published[0]


class TestALateLoginDoesNotUndoAnEarlierOne:
    """The window the generation check in `interactive_login` exists for.

    Two clients told to sign in for one dead session both look, both see it dead,
    and both queue for the profile. The one that waited then holds an opinion
    formed before the winner finished. Its login rotates the profile as soon as it
    has the lease, and rotation does not ask whose session it is retiring.

    So the check cannot live where the decision to log in is made. It has to be
    where the profile is actually held, which is the first moment the answer
    cannot change underneath it.
    """

    def _write_session(self, profile_dir) -> str:
        """Put a usable session on disk and return its generation."""
        from linkedin_mcp_server.session_state import (
            portable_cookie_path,
            write_source_state,
        )

        (profile_dir / "Default").mkdir(parents=True, exist_ok=True)
        (profile_dir / "Default" / "Cookies").write_text("placeholder")
        portable_cookie_path(profile_dir).write_text("[]")
        return write_source_state(profile_dir).login_generation

    def _login_without_a_browser(self, monkeypatch) -> list[bool]:
        """Stub only the browser half, so the real rotation still runs.

        Returns a list that gains an entry each time a login would have opened,
        which is how the tests below tell "stood down" from "signed in".
        """
        import linkedin_mcp_server.setup as setup
        from linkedin_mcp_server.config import set_config
        from linkedin_mcp_server.config.schema import AppConfig

        # Installed because `_login_holding_the_profile` reads the process-global
        # config and this test needs a known value there.
        set_config(AppConfig())

        opened: list[bool] = []
        monkeypatch.setattr(setup, "_login_into_fresh_profile", _signs_in(opened))
        monkeypatch.setattr(setup, "close_browser", AsyncMock())
        return opened

    async def test_without_the_generation_the_later_login_destroys_the_earlier(
        self, isolate_profile_dir, monkeypatch
    ):
        # The damage, reproduced, so the guarded case below is not asserting thin
        # air. This is what the old call shape did.
        from linkedin_mcp_server.session_state import load_source_state
        from linkedin_mcp_server.setup import interactive_login

        self._write_session(isolate_profile_dir)
        self._login_without_a_browser(monkeypatch)

        # The winner finishes and writes a fresh generation.
        fresh = self._write_session(isolate_profile_dir)

        # The loser's login proceeds anyway, knowing nothing.
        assert await interactive_login(isolate_profile_dir) is True

        surviving = load_source_state(isolate_profile_dir)
        assert surviving is None or surviving.login_generation != fresh

    async def test_the_generation_makes_the_later_login_stand_down(
        self, isolate_profile_dir, monkeypatch
    ):
        from linkedin_mcp_server.session_state import load_source_state
        from linkedin_mcp_server.setup import interactive_login

        stale = self._write_session(isolate_profile_dir)
        self._login_without_a_browser(monkeypatch)

        fresh = self._write_session(isolate_profile_dir)
        assert fresh != stale

        # Reports success, because from the caller's point of view there is now a
        # usable session, which is what it asked for.
        assert await interactive_login(isolate_profile_dir, superseded_by=stale) is True

        surviving = load_source_state(isolate_profile_dir)
        assert surviving is not None
        assert surviving.login_generation == fresh

    async def test_it_still_logs_in_when_the_session_really_is_the_dead_one(
        self, isolate_profile_dir, monkeypatch
    ):
        # The guard must not stop the client that is right, which is every
        # ordinary case: same generation, so nobody has repaired anything.
        from linkedin_mcp_server.setup import interactive_login

        stale = self._write_session(isolate_profile_dir)

        opened = self._login_without_a_browser(monkeypatch)

        assert await interactive_login(isolate_profile_dir, superseded_by=stale) is True

        assert opened == [True]

    async def test_an_abandoned_peer_attempt_does_not_stop_the_next_login(
        self, isolate_profile_dir, monkeypatch
    ):
        # A rotated profile has no generation, which also differs from the stale
        # one. Standing down there would mean nobody ever signs in.
        from linkedin_mcp_server.session_state import (
            load_source_state,
            rotate_source_profile,
        )
        from linkedin_mcp_server.setup import interactive_login

        stale = self._write_session(isolate_profile_dir)

        opened = self._login_without_a_browser(monkeypatch)

        rotate_source_profile(isolate_profile_dir)
        assert load_source_state(isolate_profile_dir) is None

        assert await interactive_login(isolate_profile_dir, superseded_by=stale) is True

        assert opened == [True]

    async def test_a_new_generation_without_a_usable_session_does_not_stop_it(
        self, isolate_profile_dir, monkeypatch
    ):
        """A different generation is not on its own proof that anyone succeeded.

        The abandoned case above never reaches this: rotation removes the state
        file entirely, so the check stops at "there is no generation". This is the
        other shape, where a generation *is* written and the session still is not
        usable, and it is what the readiness half of the condition is for.
        Measured: without it, the login stands down while nothing on disk works,
        and the user is left with no session and no way to get one.
        """
        from linkedin_mcp_server.session_state import (
            portable_cookie_path,
        )
        from linkedin_mcp_server.setup import interactive_login

        stale = self._write_session(isolate_profile_dir)
        opened = self._login_without_a_browser(monkeypatch)

        # A newer generation, but the cookies that make it usable are gone.
        assert self._write_session(isolate_profile_dir) != stale
        portable_cookie_path(isolate_profile_dir).unlink()

        assert await interactive_login(isolate_profile_dir, superseded_by=stale) is True

        assert opened == [True]

    async def test_an_observed_empty_profile_is_guarded_too(
        self, isolate_profile_dir, monkeypatch
    ):
        """Two clients meeting an empty profile need the same protection.

        A profile with no session reads as no generation at all, so the observed
        value and "nothing asked for a guard" would be the same thing if both were
        spelled None. Measured with them conflated: the second client rotated away
        the session the first had just created, on a profile that started empty.
        """
        from linkedin_mcp_server.session_state import load_source_state
        from linkedin_mcp_server.setup import interactive_login

        opened = self._login_without_a_browser(monkeypatch)
        assert load_source_state(isolate_profile_dir) is None

        # The winner signs in where there was nothing.
        fresh = self._write_session(isolate_profile_dir)

        # The loser decided when the profile was empty, so it observed None.
        assert await interactive_login(isolate_profile_dir, superseded_by=None) is True

        surviving = load_source_state(isolate_profile_dir)
        assert surviving is not None
        assert surviving.login_generation == fresh
        assert opened == []

    async def test_a_login_with_nothing_to_compare_is_left_alone(
        self, isolate_profile_dir, monkeypatch
    ):
        # `--login` typed at a terminal has no peer to defer to and must always
        # sign in, however new the session on disk looks.
        from linkedin_mcp_server.setup import interactive_login

        self._write_session(isolate_profile_dir)
        opened = self._login_without_a_browser(monkeypatch)
        self._write_session(isolate_profile_dir)

        assert await interactive_login(isolate_profile_dir) is True

        assert opened == [True]

    async def test_the_guard_releases_the_profile_when_it_fails(
        self, isolate_profile_dir, monkeypatch
    ):
        # The check runs with the profile held, so a failure inside it has to
        # release. Left outside the try, an unreadable profile directory kept the
        # lease until the process exited, locking out every other client.
        import linkedin_mcp_server.setup as setup
        from linkedin_mcp_server.profile_lease import get_profile_lease
        from linkedin_mcp_server.setup import interactive_login

        self._login_without_a_browser(monkeypatch)
        monkeypatch.setattr(
            setup,
            "a_peer_already_signed_in",
            MagicMock(side_effect=PermissionError("cannot read the profile")),
        )

        with pytest.raises(PermissionError):
            await interactive_login(isolate_profile_dir, superseded_by="g0")

        assert get_profile_lease(isolate_profile_dir).held is False


class TestALateImportDoesNotUndoALogin:
    """The import rotates the profile too, so it needs the same guard.

    `start_login_if_needed` tries an auto-import before it opens a login window,
    and the import retires the current session as soon as it holds the profile.
    A client whose keychain read or profile discovery ran long is exactly the late
    arrival this protects against.
    """

    def _write_session(self, profile_dir) -> str:
        from linkedin_mcp_server.session_state import (
            portable_cookie_path,
            write_source_state,
        )

        (profile_dir / "Default").mkdir(parents=True, exist_ok=True)
        (profile_dir / "Default" / "Cookies").write_text("placeholder")
        portable_cookie_path(profile_dir).write_text("[]")
        return write_source_state(profile_dir).login_generation

    def _import_without_a_browser(self, monkeypatch) -> list[bool]:
        """Stub discovery and validation; the real rotation still runs."""
        import linkedin_mcp_server.browser_import.orchestrate as orchestrate
        from linkedin_mcp_server.config import set_config
        from linkedin_mcp_server.config.schema import AppConfig

        set_config(AppConfig())
        committed: list[bool] = []

        async def imported(live, cookie_path, user_data_dir):
            committed.append(True)
            return True

        monkeypatch.setattr(orchestrate, "_import_first_accepted", imported)
        # Imported inside the function, so patched at the source module.
        monkeypatch.setattr(
            "linkedin_mcp_server.drivers.browser.close_browser", AsyncMock()
        )
        monkeypatch.setattr(
            orchestrate,
            "_discover_and_rank",
            MagicMock(return_value=([(MagicMock(), MagicMock())], [])),
        )
        return committed

    async def test_a_late_import_stands_down(self, isolate_profile_dir, monkeypatch):
        from linkedin_mcp_server.browser_import.orchestrate import (
            import_session_from_browser,
        )
        from linkedin_mcp_server.session_state import load_source_state

        stale = self._write_session(isolate_profile_dir)
        committed = self._import_without_a_browser(monkeypatch)

        # A peer signs in while this import is still reading the keychain.
        fresh = self._write_session(isolate_profile_dir)

        assert (
            await import_session_from_browser(
                None, user_data_dir=isolate_profile_dir, superseded_by=stale
            )
            is True
        )

        surviving = load_source_state(isolate_profile_dir)
        assert surviving is not None
        assert surviving.login_generation == fresh
        assert committed == []

    async def test_an_import_with_nothing_to_compare_still_runs(
        self, isolate_profile_dir, monkeypatch
    ):
        # `--import-from-browser` typed at a terminal has no peer to defer to.
        from linkedin_mcp_server.browser_import.orchestrate import (
            import_session_from_browser,
        )

        self._write_session(isolate_profile_dir)
        committed = self._import_without_a_browser(monkeypatch)

        assert (
            await import_session_from_browser(None, user_data_dir=isolate_profile_dir)
            is True
        )

        assert committed == [True]


class TestEveryLaunchPathStartsAGuardian:
    """A crash frees a lock; the guardian is what keeps holding it.

    ``drivers.browser`` starts one for the shared launch on the source lease.
    A login starts its own on its attempt lock, and the session import starts
    one on the source lease, because each builds a ``BrowserManager`` of its
    own. Asserted on the descriptor, because a guardian handed anything else
    holds nothing, and on the release after a proved teardown.
    """

    async def test_the_login_starts_one_holding_its_attempt_lock(
        self, isolate_profile_dir, monkeypatch
    ):
        import linkedin_mcp_server.login_attempt as login_attempt
        import linkedin_mcp_server.setup as setup_module

        events: list[str] = []

        class Recorded:
            def release(self) -> None:
                events.append("release")

        monkeypatch.setattr(
            login_attempt,
            "start_browser_guardian",
            lambda fd: (events.append(f"start {fd}"), Recorded())[1],
        )
        attempt_locks: list[int] = []
        monkeypatch.setattr(
            setup_module,
            "_login_into_fresh_profile",
            _signs_in(then=lambda pending: attempt_locks.append(pending.lock_fd)),
        )
        monkeypatch.setattr(setup_module, "close_browser", AsyncMock())

        assert await setup_module.interactive_login(isolate_profile_dir)

        assert events == [f"start {attempt_locks[0]}", "release"]

    async def test_the_import_starts_one_holding_its_own_lease(
        self, isolate_profile_dir, monkeypatch
    ):
        import linkedin_mcp_server.browser_import.orchestrate as orchestrate

        lease = get_profile_lease(isolate_profile_dir)
        assert lease.try_acquire()
        try:
            events: list[str] = []

            class Recorded:
                def release(self) -> None:
                    events.append("release")

            monkeypatch.setattr(
                orchestrate,
                "start_browser_guardian",
                lambda fd: (events.append(f"start {fd}"), Recorded())[1],
            )
            monkeypatch.setattr(
                orchestrate, "rotate_shielded", AsyncMock(return_value=None)
            )
            monkeypatch.setattr(
                orchestrate, "_import_first_accepted", AsyncMock(return_value=True)
            )

            assert await orchestrate._import_holding_the_profile(
                [], isolate_profile_dir / "cookies.json", isolate_profile_dir, lease
            )

            assert events == [f"start {lease.guardian_fd()}", "release"]
        finally:
            lease.release()


class TestAMomentaryHolderDoesNotCancelTheRepair:
    """A profile held for a moment must not defeat the wait built to survive it.

    `invalidate_auth_and_trigger_relogin` retires the dead session before it
    starts a login. That rotation takes the profile, and it does not wait for it,
    so a holder anywhere else made it fail. Refusing the login there was right
    when the login also demanded the profile outright; now that it waits, refusing
    throws away the wait before it happens.
    """

    async def test_the_login_still_starts_while_another_process_holds_it(
        self, isolate_profile_dir, monkeypatch
    ):
        from unittest.mock import AsyncMock

        import linkedin_mcp_server.bootstrap as bootstrap
        from linkedin_mcp_server.config import set_config
        from linkedin_mcp_server.config.schema import AppConfig
        from linkedin_mcp_server.exceptions import AuthenticationStartedError
        from linkedin_mcp_server.profile_lease import get_profile_lease
        from linkedin_mcp_server.session_state import (
            portable_cookie_path,
            write_source_state,
        )

        config = AppConfig()
        config.browser.user_data_dir = str(isolate_profile_dir)
        set_config(config)
        monkeypatch.setattr(bootstrap, "get_config", lambda: config)

        # A complete session, so the rotation has something to move and really
        # reaches for the profile.
        (isolate_profile_dir / "Default").mkdir(parents=True, exist_ok=True)
        (isolate_profile_dir / "Default" / "Cookies").write_text("placeholder")
        portable_cookie_path(isolate_profile_dir).write_text("[]")
        write_source_state(isolate_profile_dir)

        holder = _hold_profile(get_profile_lease(isolate_profile_dir).auth_root, 1.5)
        monkeypatch.setattr(bootstrap, "_run_login_flow", AsyncMock())

        try:
            # Started, not refused. Before this, the rotation raised "the browser
            # profile is in use" and no login was ever attempted.
            with pytest.raises(AuthenticationStartedError):
                await bootstrap.invalidate_auth_and_trigger_relogin()
        finally:
            holder.wait(timeout=10)

        assert bootstrap.get_bootstrap_state().login_task is not None

    async def test_a_direct_server_still_opens_a_window_after_the_delay(
        self, isolate_profile_dir, monkeypatch
    ):
        """The end of the path, not just its start, and it caught a real defect.

        The test above stubs the login task away, so it proves the repair is
        *attempted* and nothing more. This one lets the real login run, and with
        the earlier code it exposed the worst available failure: the server
        reported that a login window had opened, opened none, kept the dead
        session, and left readiness saying the session was fine.

        The cause was a single-process server reaching the rotation with no
        generation to compare against, so the guard read the dead session as
        somebody else's repair and stood down.
        """
        import linkedin_mcp_server.bootstrap as bootstrap
        import linkedin_mcp_server.setup as setup
        from linkedin_mcp_server.config import set_config
        from linkedin_mcp_server.config.schema import AppConfig
        from linkedin_mcp_server.exceptions import AuthenticationStartedError
        from linkedin_mcp_server.profile_lease import get_profile_lease
        from linkedin_mcp_server.session_state import (
            load_source_state,
            portable_cookie_path,
            write_source_state,
        )

        config = AppConfig()
        config.browser.user_data_dir = str(isolate_profile_dir)
        set_config(config)
        monkeypatch.setattr(bootstrap, "get_config", lambda: config)

        (isolate_profile_dir / "Default").mkdir(parents=True, exist_ok=True)
        (isolate_profile_dir / "Default" / "Cookies").write_text("placeholder")
        portable_cookie_path(isolate_profile_dir).write_text("[]")
        dead = write_source_state(isolate_profile_dir).login_generation

        opened: list[bool] = []
        monkeypatch.setattr(setup, "_login_into_fresh_profile", _signs_in(opened))
        monkeypatch.setattr(setup, "close_browser", AsyncMock())
        monkeypatch.setattr(bootstrap, "close_browser", AsyncMock())
        monkeypatch.setattr(bootstrap, "_ensure_browser_installed", AsyncMock())

        holder = _hold_profile(get_profile_lease(isolate_profile_dir).auth_root, 1.5)
        try:
            with pytest.raises(AuthenticationStartedError):
                await bootstrap.invalidate_auth_and_trigger_relogin(
                    stale_generation=dead
                )
            task = bootstrap.get_bootstrap_state().login_task
            assert task is not None
            await task
        finally:
            holder.wait(timeout=10)

        # A window really opened, and the dead session is gone.
        assert opened == [True]
        surviving = load_source_state(isolate_profile_dir)
        assert surviving is None or surviving.login_generation != dead

    async def test_an_observed_empty_profile_still_guards_the_rotation(
        self, isolate_profile_dir, monkeypatch
    ):
        """Observing no session is an observation, not the absence of one.

        A stale failure can arrive with the profile already empty, and then the
        generation reads as None. If that were also how "nobody asked for a
        guard" were spelled, this rotation would run unguarded and retire a
        session a peer had established in the meantime.
        """
        import linkedin_mcp_server.bootstrap as bootstrap
        from linkedin_mcp_server.config import set_config
        from linkedin_mcp_server.config.schema import AppConfig
        from linkedin_mcp_server.session_state import (
            PeerSessionInPlaceError,
            load_source_state,
            portable_cookie_path,
            write_source_state,
        )

        config = AppConfig()
        config.browser.user_data_dir = str(isolate_profile_dir)
        set_config(config)
        monkeypatch.setattr(bootstrap, "get_config", lambda: config)
        monkeypatch.setattr(bootstrap, "_run_login_flow", AsyncMock())

        # Observed empty, then a peer signs in.
        assert load_source_state(isolate_profile_dir) is None
        (isolate_profile_dir / "Default").mkdir(parents=True, exist_ok=True)
        (isolate_profile_dir / "Default" / "Cookies").write_text("placeholder")
        portable_cookie_path(isolate_profile_dir).write_text("[]")
        peer = write_source_state(isolate_profile_dir).login_generation

        # Reported as the peer win it is, and no login is scheduled: the rotation
        # decides that under the lock and says so.
        with pytest.raises(PeerSessionInPlaceError):
            await bootstrap.invalidate_auth_and_trigger_relogin(stale_generation=None)

        surviving = load_source_state(isolate_profile_dir)
        assert surviving is not None
        assert surviving.login_generation == peer

    async def test_the_guard_asks_about_the_profile_it_was_given(
        self, isolate_profile_dir, monkeypatch, tmp_path
    ):
        """Readiness has to be asked of the same directory the generation came from.

        `interactive_login` and the browser import both accept an explicit profile
        alongside the generation, and the check read the generation from that one
        while asking the *configured* profile whether a session was usable.
        Measured with the two apart: a peer's fresh session in the explicit
        profile was rotated away, because the configured one happened to be empty.
        """
        from linkedin_mcp_server.config import set_config
        from linkedin_mcp_server.config.schema import AppConfig
        from linkedin_mcp_server.session_state import (
            load_source_state,
            portable_cookie_path,
            write_source_state,
        )
        from linkedin_mcp_server.setup import a_peer_already_signed_in

        # The configured profile is empty, so its readiness is False.
        config = AppConfig()
        config.browser.user_data_dir = str(isolate_profile_dir)
        set_config(config)

        # A different profile, handed in explicitly, holds a complete session.
        other = tmp_path / "other" / "profile"
        (other / "Default").mkdir(parents=True)
        (other / "Default" / "Cookies").write_text("placeholder")
        portable_cookie_path(other).write_text("[]")
        fresh = write_source_state(other).login_generation
        assert load_source_state(isolate_profile_dir) is None

        # Asked about `other`, the answer is yes: somebody has signed in there.
        assert a_peer_already_signed_in(other, "a-different-generation") is True
        # And the same call still says no when the generation is the one in hand.
        assert a_peer_already_signed_in(other, fresh) is False


class TestTheComparisonHappensUnderTheLock:
    """Deciding first and rotating afterwards leaves a gap wide enough to lose a
    session in.

    Every automatic path used to compare generations at the call site and then
    call a rotation that takes the profile itself. A peer completing a login
    between those two points had its fresh session quarantined by a process
    acting on a view formed before that session existed. Five review rounds
    missed it, because reproducing it needs the peer to land at the rotation
    boundary rather than anywhere earlier.

    Moving the comparison inside the lock is what closes it: there, the answer
    cannot change between reading it and acting on it.
    """

    def _write_session(self, profile_dir) -> str:
        from linkedin_mcp_server.session_state import (
            portable_cookie_path,
            write_source_state,
        )

        (profile_dir / "Default").mkdir(parents=True, exist_ok=True)
        (profile_dir / "Default" / "Cookies").write_text("placeholder")
        portable_cookie_path(profile_dir).write_text("[]")
        return write_source_state(profile_dir).login_generation

    def test_a_peer_landing_at_the_rotation_keeps_its_session(
        self, isolate_profile_dir, monkeypatch
    ):
        import linkedin_mcp_server.session_state as session_state
        from linkedin_mcp_server.session_state import (
            PeerSessionInPlaceError,
            load_source_state,
            rotate_source_profile,
        )

        stale = self._write_session(isolate_profile_dir)

        real_lock = session_state._exclusive_profile
        landed: list[str] = []

        def peer_signs_in_then_we_lock(profile_dir, *, action):
            # The peer finishes exactly at the boundary: after any caller-side
            # decision, before this rotation holds anything.
            if not landed:
                landed.append(self._write_session(isolate_profile_dir))
            return real_lock(profile_dir, action=action)

        monkeypatch.setattr(
            session_state, "_exclusive_profile", peer_signs_in_then_we_lock
        )

        # Raised rather than returning None, so a caller can tell "a peer won"
        # from "there was nothing to retire" and stop instead of promising a
        # login window it will not open.
        with pytest.raises(PeerSessionInPlaceError):
            rotate_source_profile(isolate_profile_dir, superseded_by=stale)

        surviving = load_source_state(isolate_profile_dir)
        assert surviving is not None
        assert surviving.login_generation == landed[0]

    def test_it_still_retires_the_session_it_was_told_about(self, isolate_profile_dir):
        # The guard must not stop the ordinary case, which is every rotation
        # where nobody else has done anything.
        from linkedin_mcp_server.session_state import (
            load_source_state,
            rotate_source_profile,
        )

        stale = self._write_session(isolate_profile_dir)

        retired = rotate_source_profile(isolate_profile_dir, superseded_by=stale)

        assert retired is not None
        assert load_source_state(isolate_profile_dir) is None

    def test_an_unguarded_rotation_is_unchanged(self, isolate_profile_dir):
        # `--login` and `--logout` rotate without a generation, and must keep
        # retiring whatever is there.
        from linkedin_mcp_server.session_state import (
            load_source_state,
            rotate_source_profile,
        )

        self._write_session(isolate_profile_dir)

        assert rotate_source_profile(isolate_profile_dir) is not None
        assert load_source_state(isolate_profile_dir) is None

    async def test_both_automatic_paths_hand_their_generation_to_the_rotation(
        self, isolate_profile_dir, monkeypatch
    ):
        """The comparison is only under the lock if the generation gets there.

        Moving it inside `rotate_source_profile` is half the fix; the other half
        is every automatic caller passing what it observed. A call site that
        stopped forwarding would leave the rotation unguarded again, and nothing
        else would notice.
        """
        from unittest.mock import AsyncMock

        import linkedin_mcp_server.bootstrap as bootstrap
        from linkedin_mcp_server.config import set_config
        from linkedin_mcp_server.config.schema import AppConfig
        from linkedin_mcp_server.exceptions import (
            AuthenticationInProgressError,
            AuthenticationStartedError,
        )

        config = AppConfig()
        config.browser.user_data_dir = str(isolate_profile_dir)
        config.browser.auto_import_from_browser = False
        set_config(config)
        monkeypatch.setattr(bootstrap, "get_config", lambda: config)
        monkeypatch.setattr(bootstrap, "_run_login_flow", AsyncMock())

        seen: list[object] = []

        def capture(profile_dir=None, *, superseded_by=None):
            seen.append(superseded_by)
            return None

        monkeypatch.setattr(bootstrap, "rotate_source_profile", capture)

        # The stale path.
        self._write_session(isolate_profile_dir)
        with pytest.raises(AuthenticationStartedError):
            await bootstrap.invalidate_auth_and_trigger_relogin(
                stale_generation="the-stale-one"
            )
        assert seen == ["the-stale-one"], seen

        # The missing path rotates nothing up front: the login's promotion
        # does, under the lease, with the generation the login carries.
        seen.clear()
        bootstrap.reset_bootstrap_for_testing()
        monkeypatch.setattr(bootstrap, "get_config", lambda: config)
        monkeypatch.setattr(bootstrap, "_run_login_flow", AsyncMock())
        monkeypatch.setattr(bootstrap, "rotate_source_profile", capture)
        monkeypatch.setattr(bootstrap, "_auth_ready", lambda *_a, **_k: False)

        with pytest.raises(AuthenticationInProgressError):
            await bootstrap._start_login_if_needed(superseded_by="the-missing-one")
        assert seen == [], seen
        assert bootstrap.get_bootstrap_state().login_supersedes == "the-missing-one"

    async def test_a_peer_win_is_reported_as_one(
        self, isolate_profile_dir, monkeypatch
    ):
        """Preserving a peer's session is not the same as retiring one.

        The rotation returns None for "there was nothing to retire", so signalling
        a peer win the same way made the two indistinguishable. The caller then
        carried on and promised a login window, and the task stood down the moment
        it held the profile, so none opened. The data was safe and the report was
        a lie, which is the same user-visible failure as an earlier round's
        blocker without the wedge.
        """
        from unittest.mock import AsyncMock

        import linkedin_mcp_server.bootstrap as bootstrap
        import linkedin_mcp_server.setup as setup
        from linkedin_mcp_server.config import set_config
        from linkedin_mcp_server.config.schema import AppConfig
        from linkedin_mcp_server.session_state import (
            PeerSessionInPlaceError,
            load_source_state,
        )

        config = AppConfig()
        config.browser.user_data_dir = str(isolate_profile_dir)
        config.browser.auto_import_from_browser = False
        set_config(config)
        monkeypatch.setattr(bootstrap, "get_config", lambda: config)

        opened: list[bool] = []
        monkeypatch.setattr(setup, "_login_into_fresh_profile", _signs_in(opened))
        monkeypatch.setattr(setup, "close_browser", AsyncMock())
        monkeypatch.setattr(bootstrap, "close_browser", AsyncMock())

        stale = self._write_session(isolate_profile_dir)
        peer = self._write_session(isolate_profile_dir)

        with pytest.raises(PeerSessionInPlaceError, match="already signed in"):
            await bootstrap.invalidate_auth_and_trigger_relogin(stale_generation=stale)

        # No task, so nothing to await and nothing that could have opened.
        assert bootstrap.get_bootstrap_state().login_task is None
        assert opened == []
        surviving = load_source_state(isolate_profile_dir)
        assert surviving is not None
        assert surviving.login_generation == peer


_LOGIN_WORKER = Path(__file__).parent / "helpers" / "login_attempt_worker.py"
_POSIX_ONLY = pytest.mark.skipif(sys.platform == "win32", reason="POSIX guardians")


def _login_worker(*args: str, tag: str = "") -> subprocess.Popen[str]:
    return subprocess.Popen(
        [sys.executable, str(_LOGIN_WORKER), *args],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={**os.environ, "LOGIN_WORKER_TAG": tag},
    )


def _say_go(process: subprocess.Popen[str]) -> None:
    assert process.stdin is not None
    process.stdin.write("go\n")
    process.stdin.flush()


def _result(process: subprocess.Popen[str]) -> str:
    assert process.stdout is not None
    while True:
        line = process.stdout.readline()
        if line.startswith("RESULT "):
            return line.split(" ", 1)[1].strip()
        if line == "":
            stderr = process.stderr.read() if process.stderr else ""
            raise AssertionError(f"worker ended without a result: {stderr}")


def _end(process: subprocess.Popen[str]) -> None:
    if process.poll() is None:
        process.kill()
    process.wait(timeout=30)


class TestTheFirstCommittedLoginWins:
    """Two guarded logins in two processes, each in its own attempt directory.

    The one whose promotion commits first wins; the other reports success
    without publishing. Which one saw its cookie first does not decide it.
    """

    @pytest.mark.parametrize("held_at", ["close", "lease"])
    def test_the_one_that_got_its_cookie_first_but_was_held_back_loses(
        self, isolate_profile_dir, held_at
    ):
        from linkedin_mcp_server.session_state import load_source_state

        profile = str(isolate_profile_dir)
        early = _login_worker("login", profile, "none", held_at, tag="early")
        late = None
        try:
            _await_line(early, "HELD")
            late = _login_worker("login", profile, "none", "none", tag="late")
            assert _result(late) == "True"
            winner = load_source_state(isolate_profile_dir)
            assert winner is not None

            _say_go(early)
            assert _result(early) == "True"
            assert early.wait(timeout=30) == 0
            assert late.wait(timeout=30) == 0
        finally:
            _end(early)
            if late is not None:
                _end(late)

        surviving = load_source_state(isolate_profile_dir)
        assert surviving is not None
        assert surviving.login_generation == winner.login_generation
        cookies = (isolate_profile_dir / "Default" / "Cookies").read_text()
        assert cookies == "login late"


class TestAnAttemptOutlivesItsOwnersDoubt:
    """An attempt is deleted only once its browser is provably gone."""

    def test_an_unconfirmed_close_keeps_the_attempt_from_another_sweep(
        self, isolate_profile_dir
    ):
        from linkedin_mcp_server.login_attempt import attempts_root, sweep

        root = attempts_root(isolate_profile_dir)
        owner = _login_worker(
            "login", str(isolate_profile_dir), "unguarded", "unconfirmed"
        )
        try:
            assert _result(owner) == "False"
            kept = sorted(entry.name for entry in root.iterdir())
            assert len(kept) == 2

            sweep(root)

            assert sorted(entry.name for entry in root.iterdir()) == kept
        finally:
            _say_go(owner)
            _end(owner)

        # Its guardian lets go once it has seen the owner's exit settle.
        deadline = time.monotonic() + 30
        while list(root.iterdir()):
            assert time.monotonic() < deadline, "the lock outlived its owner"
            time.sleep(0.05)
            sweep(root)

    @_POSIX_ONLY
    def test_a_killed_owner_s_attempt_stays_until_its_guardian_drained(
        self, isolate_profile_dir
    ):
        import signal

        from linkedin_mcp_server.login_attempt import attempts_root, sweep

        root = attempts_root(isolate_profile_dir)
        owner = _login_worker("crash", str(isolate_profile_dir), "attempt")
        try:
            assert owner.stdout is not None
            _, directory, browser = owner.stdout.readline().split()
            os.kill(owner.pid, signal.SIGKILL)
            owner.wait(timeout=30)

            sweep(root)
            assert Path(directory).is_dir(), "swept while its browser could run"

            deadline = time.monotonic() + 30
            while Path(directory).exists():
                assert time.monotonic() < deadline, "the guardian never let go"
                time.sleep(0.05)
                sweep(root)
            with pytest.raises(ProcessLookupError):
                os.kill(int(browser), 0)
        finally:
            _end(owner)


class TestEachLockHasItsOwnGuardian:
    """A pending login and a serving browser can be live in one process.

    A peer publishes, the next tool call opens the serving browser, and the
    pending login has not polled yet. Each holds its own lock through its own
    guardian, and closing one does not release the other.
    """

    @_POSIX_ONLY
    def test_releasing_the_serving_guardian_keeps_the_attempt_guarded(
        self, isolate_profile_dir
    ):
        import signal

        from linkedin_mcp_server.login_attempt import attempts_root, sweep

        root = attempts_root(isolate_profile_dir)
        owner = _login_worker("crash", str(isolate_profile_dir), "released")
        try:
            assert owner.stdout is not None
            _, directory, browser = owner.stdout.readline().split()
            os.kill(owner.pid, signal.SIGKILL)
            owner.wait(timeout=30)

            sweep(root)
            assert Path(directory).is_dir(), "the attempt lost its guardian"

            deadline = time.monotonic() + 30
            while Path(directory).exists():
                assert time.monotonic() < deadline, "the guardian never let go"
                time.sleep(0.05)
                sweep(root)
            with pytest.raises(ProcessLookupError):
                os.kill(int(browser), 0)
        finally:
            _end(owner)

    @_POSIX_ONLY
    def test_a_crash_with_both_live_frees_neither_lock_before_its_browsers(
        self, isolate_profile_dir
    ):
        import signal

        from linkedin_mcp_server.login_attempt import attempts_root, sweep
        from linkedin_mcp_server.profile_lease import ProfileLease

        root = attempts_root(isolate_profile_dir)
        owner = _login_worker("crash", str(isolate_profile_dir), "both")
        contender = ProfileLease(isolate_profile_dir.parent)
        try:
            assert owner.stdout is not None
            _, directory, *browsers = owner.stdout.readline().split()
            os.kill(owner.pid, signal.SIGKILL)
            owner.wait(timeout=30)

            sweep(root)
            assert Path(directory).is_dir()

            deadline = time.monotonic() + 30
            while not contender.try_acquire():
                assert time.monotonic() < deadline, "the source lease stayed held"
                time.sleep(0.01)
            for pid in browsers:
                with pytest.raises(ProcessLookupError):
                    os.kill(int(pid), 0)
            while Path(directory).exists():
                assert time.monotonic() < deadline, "the attempt lock stayed held"
                time.sleep(0.05)
                sweep(root)
        finally:
            contender.release()
            _end(owner)


class TestALogoutFencesAnOpenLogin:
    """A login open across a logout must not publish after it."""

    async def test_a_logout_between_the_cookie_and_the_promotion_wins(
        self, isolate_profile_dir, monkeypatch
    ):
        from linkedin_mcp_server.session_state import load_source_state
        from linkedin_mcp_server.setup import interactive_login

        _write_session(isolate_profile_dir)
        monkeypatch.setattr(
            "linkedin_mcp_server.setup._login_into_fresh_profile",
            _signs_in(then=lambda _pending: clear_auth_state(isolate_profile_dir)),
        )
        monkeypatch.setattr("linkedin_mcp_server.setup.close_browser", AsyncMock())

        assert await interactive_login(isolate_profile_dir) is False

        assert load_source_state(isolate_profile_dir) is None
        assert not isolate_profile_dir.exists()

    async def test_the_logout_command_on_an_empty_source_fences_it_too(
        self, isolate_profile_dir, monkeypatch, capsys
    ):
        from linkedin_mcp_server.session_state import load_source_state
        from linkedin_mcp_server.setup import interactive_login

        logged_out: list[subprocess.CompletedProcess[str]] = []

        def logout(_pending) -> None:
            logged_out.append(
                subprocess.run(
                    [sys.executable, "-m", "linkedin_mcp_server", "--logout"],
                    capture_output=True,
                    encoding="utf-8",
                    timeout=120,
                    env={
                        **os.environ,
                        "USER_DATA_DIR": str(isolate_profile_dir),
                        "PYTHONIOENCODING": "utf-8",
                    },
                )
            )

        monkeypatch.setattr(
            "linkedin_mcp_server.setup._login_into_fresh_profile",
            _signs_in(then=logout),
        )
        monkeypatch.setattr("linkedin_mcp_server.setup.close_browser", AsyncMock())

        assert await interactive_login(isolate_profile_dir) is False

        assert logged_out[0].returncode == 0, logged_out[0].stdout
        assert "Nothing to clear." in logged_out[0].stdout
        assert load_source_state(isolate_profile_dir) is None
        assert "Signed out while this login was open" in capsys.readouterr().out

    def test_a_session_saved_during_the_logout_check_is_kept(
        self, isolate_profile_dir, monkeypatch, capsys
    ):
        import linkedin_mcp_server.cli_main as cli_main
        from linkedin_mcp_server.session_state import load_source_state

        published: list[str] = []
        real = cli_main.source_state_path

        class SavedRightAfterLooking:
            def __init__(self, path: Path) -> None:
                self._path = path

            def exists(self) -> bool:
                seen = self._path.exists()
                published.append(_write_session(isolate_profile_dir))
                return seen

        monkeypatch.setattr(
            cli_main,
            "source_state_path",
            lambda profile: SavedRightAfterLooking(real(profile)),
        )

        with pytest.raises(SystemExit) as exited:
            cli_main.clear_profile_and_exit()

        assert exited.value.code == 1
        assert "run --logout again" in capsys.readouterr().out
        state = load_source_state(isolate_profile_dir)
        assert state is not None and state.login_generation == published[0]


class TestReadinessFollowsTheSessionOnDisk:
    """A finished login reports a session only while one is stored.

    A guarded login that stood down for a peer returns success, and a logout
    from another process can remove the peer's session before anyone reads
    the task. Neither the reconciled state nor the status may then claim one.
    """

    async def test_a_peer_hint_then_a_logout_is_not_a_signed_in_login(
        self, isolate_profile_dir, monkeypatch
    ):
        import asyncio

        import linkedin_mcp_server.bootstrap as bootstrap
        from linkedin_mcp_server.session_status import session_status
        from linkedin_mcp_server.setup import interactive_login

        monkeypatch.setattr("linkedin_mcp_server.setup.close_browser", AsyncMock())
        _write_session(isolate_profile_dir)

        async def login_flow() -> None:
            assert await interactive_login(
                isolate_profile_dir, superseded_by="the-dead-one"
            )

        task = asyncio.ensure_future(login_flow())
        await task
        state = bootstrap.get_bootstrap_state()
        state.login_task = task

        stored = session_status()
        assert stored["session"]["stored"] is True
        assert stored["login"] == "auth_ready"

        clear_auth_state(isolate_profile_dir)

        before_refresh = session_status()
        assert before_refresh["session"]["stored"] is False
        assert before_refresh["login"] != "auth_ready"

        await bootstrap._refresh_background_task_state()
        assert state.auth_state is not bootstrap.AuthState.READY
        assert session_status()["login"] != "auth_ready"

    async def test_a_stored_ready_state_does_not_outlive_a_logout(
        self, isolate_profile_dir
    ):
        import linkedin_mcp_server.bootstrap as bootstrap
        from linkedin_mcp_server.session_status import session_status

        _write_session(isolate_profile_dir)
        bootstrap.get_bootstrap_state().auth_state = bootstrap.AuthState.READY
        assert session_status()["login"] == "auth_ready"

        clear_auth_state(isolate_profile_dir)

        status = session_status()
        assert status["session"]["stored"] is False
        assert status["login"] != "auth_ready"


class TestAMissingSessionStartsItsOwnLogin:
    """A login starts while a peer holds the profile to promote its own.

    Retiring leftovers needs the lease, and the promotion does that under it.
    Asking for it before the login starts turned a momentary holder into a
    refusal, and the second attempt never opened.
    """

    async def test_a_held_profile_does_not_stop_the_login_from_starting(
        self, isolate_profile_dir, monkeypatch
    ):
        import linkedin_mcp_server.bootstrap as bootstrap
        from linkedin_mcp_server.config import set_config
        from linkedin_mcp_server.config.schema import AppConfig
        from linkedin_mcp_server.exceptions import AuthenticationInProgressError

        config = AppConfig()
        config.browser.user_data_dir = str(isolate_profile_dir)
        config.browser.auto_import_from_browser = False
        config.browser.login_inline_wait_seconds = 0
        set_config(config)
        monkeypatch.setattr(bootstrap, "get_config", lambda: config)
        monkeypatch.setattr(bootstrap, "_run_login_flow", AsyncMock())

        # Leftovers of an earlier session, so there is something to retire.
        (isolate_profile_dir / "Default").mkdir(parents=True)
        (isolate_profile_dir / "Default" / "Cookies").write_text("leftover")

        holder = _hold_profile(isolate_profile_dir.parent, seconds=30)
        try:
            with pytest.raises(AuthenticationInProgressError):
                await bootstrap._start_login_if_needed(superseded_by=None)
        finally:
            holder.kill()
            holder.wait(timeout=10)

        assert bootstrap.get_bootstrap_state().login_task is not None
