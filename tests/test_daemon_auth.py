"""Carrying an auth failure from the owner to the process that can fix it.

The owner drives the browser and notices bad LinkedIn auth; it has no terminal, so
it cannot repair it. The frontend can. These tests cover the crossing between them
and the decisions made at each end, because every one of them is a way to either
lose the signal or act on it wrongly.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator, Awaitable, Generator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import httpx2
import mcp.types as mt
import pytest
from fastmcp import Client, Context, FastMCP
from fastmcp.exceptions import ToolError
from fastmcp.server.middleware import Middleware
from fastmcp.tools import ToolResult
from owner_hop import Forward, Interceptor, method_of

from linkedin_mcp_server.daemon import auth_repair as daemon_auth
from linkedin_mcp_server.daemon import proxy as daemon_proxy
from linkedin_mcp_server.daemon.auth_repair import (
    MARKER_KEY,
    MARKER_VERSION,
    OwnerAuthSignalMiddleware,
)
from linkedin_mcp_server.daemon.forwarder import OwnerForwarder
from linkedin_mcp_server.daemon.proxy import FrontendCallMiddleware
from linkedin_mcp_server.core.exceptions import AccountRestrictedError
from linkedin_mcp_server.error_handler import ERROR_META_KEY, raise_tool_error
from linkedin_mcp_server.tools import WRITES_WHEN_META_KEY
from linkedin_mcp_server.exceptions import (
    AuthenticationStartedError,
    AuthMissingOnOwnerError,
    AuthStaleOnOwnerError,
)


def _owner_that_fails_with(
    error: Exception, *, then: str = "read ok"
) -> tuple[FastMCP, list[int]]:
    """An owner whose tool fails with *error* once, then succeeds.

    Through the production middleware and through ``raise_tool_error``, which is
    how every real tool body ends. The second part matters more than it looks:
    ``mask_error_details`` replaces the text of anything that is not already a
    ``ToolError`` before the middleware ever sees it, so a test that raised the
    domain exception raw would assert against ``"Error calling tool 'read_page'"``
    and conclude the owner's wording is lost when it is not.
    """
    owner = FastMCP("owner", mask_error_details=True)
    calls: list[int] = []

    # Annotated read-only, like the reading tools it stands for. The annotation
    # is load-bearing rather than decoration: only a tool that declares itself
    # read-only is ever replayed, because a replay the client never sees the
    # result of would repeat whatever the tool did.
    @owner.tool(annotations={"readOnlyHint": True})
    async def read_page() -> str:
        calls.append(1)
        if len(calls) == 1:
            raise_tool_error(error, "read_page")
        return then

    owner.add_middleware(OwnerAuthSignalMiddleware())
    return owner, calls


#: The owner each frontend built here forwards to, or an interceptor around
#: it, by the address it was given.
_OWNERS: dict[str, FastMCP | Interceptor] = {}
_HOME: list[Path] = []


@pytest.fixture(autouse=True)
def _owners_in_process(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    """Reach every owner a frontend here forwards to in process, over the real hop."""
    from owner_hop import reach_owners_in_process

    _OWNERS.clear()
    _HOME[:] = [tmp_path]
    reach_owners_in_process(monkeypatch, _OWNERS.get)
    yield
    _OWNERS.clear()
    _HOME.clear()


def _proxy_to(
    owner: FastMCP, *, repairing: bool = True, budget: float = 30.0
) -> FastMCP:
    """A frontend forwarding to *owner* in process, wired as production does.

    *budget* is the call's one deadline, handed to the middleware the way
    ``create_mcp_server`` does rather than left to the configuration: a test that
    set only the config would be measuring a number the production path never
    reads. The middleware's backend is never asked for anything here, because
    the in-process owner never goes away.
    """
    from test_daemon_proxy import _attachment, _backend

    attachment = _attachment(_HOME[0], port=52000 + len(_OWNERS))
    _OWNERS[attachment.descriptor.url] = owner
    front = FastMCP("front", mask_error_details=True)
    front.add_provider(OwnerForwarder(_backend(attachment, _HOME[0]), timeout=30.0))
    if repairing:
        front.add_middleware(FrontendCallMiddleware(MagicMock(), budget=budget))
    return front


class TestTheMarkerSurvivesTheHop:
    """A raise loses everything that identifies the failure; a result does not."""

    async def test_the_owner_marks_a_missing_session(self):
        owner, calls = _owner_that_fails_with(
            AuthMissingOnOwnerError("no session", nothing_ran_yet=True)
        )

        with patch(
            "linkedin_mcp_server.daemon.auth_repair._browser_still_holds_the_profile",
            return_value=False,
        ):
            async with Client(owner) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        assert result.is_error is True
        assert result.meta is not None
        assert result.meta[MARKER_KEY] == {
            "v": MARKER_VERSION,
            "reason": "missing",
            "replayable": True,
            "browser_open": False,
            "generation": None,
        }
        assert result.meta[ERROR_META_KEY]["code"] == "auth_required"

    async def test_the_marker_reaches_the_outer_client_through_the_proxy(self):
        # The property the whole design rests on. Measured before this existed: a
        # middleware that re-raised delivered meta=None and a generic message,
        # because mask_error_details had already discarded the type.
        owner, calls = _owner_that_fails_with(
            AuthStaleOnOwnerError("session stopped working", nothing_ran_yet=False)
        )

        with patch(
            "linkedin_mcp_server.daemon.auth_repair._browser_still_holds_the_profile",
            return_value=False,
        ):
            # No repair middleware: this asserts what crosses the hop, which a
            # working frontend consumes.
            async with Client(_proxy_to(owner, repairing=False)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        assert result.meta[MARKER_KEY]["reason"] == "stale"
        assert result.meta[MARKER_KEY]["replayable"] is False
        # The owner's own wording survives too, so a client that knows nothing
        # about markers still gets a usable message rather than a bare failure.
        assert "session stopped working" in result.content[0].text

    async def test_a_raising_client_still_gets_a_tool_error(self):
        # is_error is kept true deliberately. A success carrying no data would be
        # worse than a failure: a client would treat the empty result as an answer.
        owner, calls = _owner_that_fails_with(AuthMissingOnOwnerError("no session"))

        with patch(
            "linkedin_mcp_server.daemon.auth_repair._browser_still_holds_the_profile",
            return_value=False,
        ):
            async with Client(owner) as client:
                with pytest.raises(ToolError, match="no session"):
                    await client.call_tool("read_page")

    async def test_an_unrelated_failure_is_left_alone(self):
        # The middleware must not turn every error into an invitation to log in.
        owner, _calls = _owner_that_fails_with(RuntimeError("the page moved"))

        async with Client(owner) as client:
            result = await client.call_tool("read_page", raise_on_error=False)

        assert result.is_error is True
        assert MARKER_KEY not in (result.meta or {})

    async def test_the_marker_is_found_through_the_wrapping_tool_error(self):
        # Nothing that leaves a tool is the original exception: raise_tool_error
        # wraps it. Reading `type(exc)` would see only ToolError, so the chain has
        # to be walked, and this asserts the walk rather than the ideal case.
        owner = FastMCP("owner", mask_error_details=True)

        @owner.tool
        async def read_page() -> str:
            try:
                raise_tool_error(
                    AuthMissingOnOwnerError("no session", nothing_ran_yet=True),
                    "read_page",
                )
            except Exception as exc:  # what a real tool body does next
                raise_tool_error(exc, "read_page")

        owner.add_middleware(OwnerAuthSignalMiddleware())

        with patch(
            "linkedin_mcp_server.daemon.auth_repair._browser_still_holds_the_profile",
            return_value=False,
        ):
            async with Client(owner) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        assert result.meta[MARKER_KEY]["reason"] == "missing"


class TestTheFrontendActsOnTheMarker:
    """Repairing and replaying are separate decisions, and both can go wrong."""

    @pytest.fixture(autouse=True)
    def _a_real_config(self):
        """The replay reads its deadline from the configuration.

        Installed explicitly so the replay deadline cannot depend on config
        left behind by another test.
        """
        from linkedin_mcp_server.config import set_config
        from linkedin_mcp_server.config.schema import AppConfig

        set_config(AppConfig())

    def _repair(self):
        """Watch the login without running one."""
        return patch(
            "linkedin_mcp_server.daemon.auth_repair._repair_auth_locally",
            new_callable=AsyncMock,
        )

    def _profile_is_free(self):
        return patch(
            "linkedin_mcp_server.daemon.auth_repair._browser_still_holds_the_profile",
            return_value=False,
        )

    async def test_a_replayable_failure_is_run_again_exactly_once(self):
        owner, calls = _owner_that_fails_with(
            AuthMissingOnOwnerError("no session", nothing_ran_yet=True)
        )

        with self._profile_is_free(), self._repair() as repair:
            async with Client(_proxy_to(owner)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        repair.assert_awaited_once_with("missing", None)
        # Twice on the owner: the failure, then the replay. Not three times, which
        # is what a retry loop without a bound would give.
        assert len(calls) == 2
        assert result.is_error is False
        assert result.content[0].text == "read ok"

    async def test_a_restricted_account_reaches_the_client_without_a_repair(self):
        # LinkedIn's restriction is not bad auth: a login cannot lift it, so the
        # frontend must neither open one nor replay the call. The owner's words
        # still have to arrive, the way any other tool error's do.
        owner, calls = _owner_that_fails_with(AccountRestrictedError())

        with self._profile_is_free(), self._repair() as repair:
            async with Client(_proxy_to(owner)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        repair.assert_not_awaited()
        assert len(calls) == 1
        assert result.is_error is True
        assert MARKER_KEY not in (result.meta or {})
        assert result.content[0].text == str(AccountRestrictedError())

    @pytest.mark.parametrize("found_by", ["repair", "wait"])
    async def test_a_restriction_found_while_signing_in_is_the_answer(
        self, found_by: str
    ):
        # Either the login refused to start because an earlier one ended on the
        # restriction, or the one started here just did. The owner's own wording
        # asks for a retry, which would only be refused again.
        owner, calls = _owner_that_fails_with(
            AuthMissingOnOwnerError("no session", nothing_ran_yet=True)
        )
        repair_error = (
            AccountRestrictedError()
            if found_by == "repair"
            else AuthenticationStartedError("A login browser window has been opened.")
        )

        with (
            self._profile_is_free(),
            patch(
                "linkedin_mcp_server.daemon.auth_repair._repair_auth_locally",
                AsyncMock(side_effect=repair_error),
            ),
            patch(
                "linkedin_mcp_server.daemon.auth_repair._wait_for_the_sign_in",
                AsyncMock(side_effect=AccountRestrictedError()),
            ),
        ):
            async with Client(_proxy_to(owner)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        assert len(calls) == 1
        assert result.is_error is True
        assert result.content[0].text == str(AccountRestrictedError())
        assert result.meta[ERROR_META_KEY]["code"] == "account_restricted"

    async def test_a_call_that_had_already_started_is_never_run_again(self):
        # The one that protects LinkedIn state. Some of these tools send messages
        # and connection requests, so a replay could repeat a side effect the user
        # never asked for twice.
        owner, calls = _owner_that_fails_with(
            AuthStaleOnOwnerError("session died mid-read", nothing_ran_yet=False)
        )

        with self._profile_is_free(), self._repair() as repair:
            async with Client(_proxy_to(owner)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        # Repaired, because the next call should succeed, but not replayed.
        repair.assert_awaited_once_with("stale", None)
        assert len(calls) == 1
        assert result.is_error is True

    async def test_no_login_starts_while_the_profile_may_still_be_held(self):
        # A login takes the profile exclusively. Starting one while the owner's
        # Chromium may still be on it fails on a lease it cannot get, and the user
        # sees a login that refuses to open for no visible reason.
        owner, calls = _owner_that_fails_with(
            AuthMissingOnOwnerError("no session", nothing_ran_yet=True)
        )

        with (
            patch(
                "linkedin_mcp_server.daemon.auth_repair._browser_still_holds_the_profile",
                return_value=True,
            ),
            self._repair() as repair,
        ):
            async with Client(_proxy_to(owner)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        repair.assert_not_awaited()
        assert len(calls) == 1
        assert result.is_error is True

    async def test_a_marker_from_a_newer_build_is_ignored(self):
        # An older frontend attaches to a newer owner on purpose, so it will meet
        # markers whose fields it cannot be sure of. Guessing at them would act on
        # a shape that may mean something else.
        owner = FastMCP("owner", mask_error_details=True)

        @owner.tool
        async def read_page() -> str:
            return "unreachable"

        class FromTheFuture(Middleware):
            async def on_call_tool(self, context, call_next):
                return ToolResult(
                    content=[mt.TextContent(type="text", text="please sign in")],
                    meta={
                        MARKER_KEY: {
                            "v": MARKER_VERSION + 1,
                            "reason": "missing",
                            "replayable": True,
                            "browser_open": False,
                            "generation": None,
                        }
                    },
                    is_error=True,
                )

        owner.add_middleware(FromTheFuture())

        with self._repair() as repair:
            async with Client(_proxy_to(owner)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        repair.assert_not_awaited()
        assert result.is_error is True

    async def test_a_malformed_marker_is_ignored(self):
        # Every field is checked rather than assumed, because this runs on
        # whatever arrived over the hop.
        owner = FastMCP("owner", mask_error_details=True)

        @owner.tool
        async def read_page() -> str:
            return "unreachable"

        class Malformed(Middleware):
            async def on_call_tool(self, context, call_next):
                return ToolResult(
                    content=[mt.TextContent(type="text", text="please sign in")],
                    # replayable is a string, not a bool: acting on this would be
                    # a truthiness bug that replays a mutating call.
                    meta={
                        MARKER_KEY: {
                            "v": MARKER_VERSION,
                            "reason": "missing",
                            "replayable": "yes",
                            "browser_open": False,
                            "generation": None,
                        }
                    },
                    is_error=True,
                )

        owner.add_middleware(Malformed())

        with self._repair() as repair:
            async with Client(_proxy_to(owner)) as client:
                await client.call_tool("read_page", raise_on_error=False)

        repair.assert_not_awaited()

    async def test_a_failed_login_leaves_the_owners_answer_standing(self):
        owner, calls = _owner_that_fails_with(
            AuthMissingOnOwnerError("no session", nothing_ran_yet=True)
        )

        with (
            self._profile_is_free(),
            patch(
                "linkedin_mcp_server.daemon.auth_repair._repair_auth_locally",
                new_callable=AsyncMock,
                side_effect=RuntimeError("the user closed the window"),
            ),
        ):
            async with Client(_proxy_to(owner)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        # No replay against an owner that still cannot serve the call, and the
        # failure the owner reported is still the honest answer.
        assert len(calls) == 1
        assert result.is_error is True

    async def test_an_ordinary_success_is_untouched(self):
        owner = FastMCP("owner", mask_error_details=True)

        @owner.tool
        async def read_page() -> str:
            return "read ok"

        with self._repair() as repair:
            async with Client(_proxy_to(owner)) as client:
                result = await client.call_tool("read_page")

        repair.assert_not_awaited()
        assert result.content[0].text == "read ok"
        # And no control value rides along on a success, which a second proxy
        # layer would otherwise read and act on.
        assert MARKER_KEY not in (result.meta or {})

    async def test_a_login_that_does_not_help_stops_after_one_retry(self):
        """The bound has to hold when the repair changes nothing.

        The happy path cannot show this: there the replay succeeds, so a recursive
        or looping implementation would stop anyway and look correct. An owner that
        keeps refusing is what separates "runs the call again" from "runs the call
        again until something gives", and the second would hammer LinkedIn through
        a shared browser on every forwarded call.
        """
        owner = FastMCP("owner", mask_error_details=True)
        calls: list[int] = []

        @owner.tool(annotations={"readOnlyHint": True})
        async def read_page() -> str:
            calls.append(1)
            raise_tool_error(
                AuthMissingOnOwnerError("still no session", nothing_ran_yet=True),
                "read_page",
            )

        owner.add_middleware(OwnerAuthSignalMiddleware())

        with self._profile_is_free(), self._repair() as repair:
            async with Client(_proxy_to(owner)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        assert len(calls) == 2
        # And the login is attempted once, not once per attempt.
        repair.assert_awaited_once()
        assert result.is_error is True

    async def test_a_peer_win_still_replays_the_call(self):
        """Somebody else signing in is a repair, not a failed one.

        The session the call needs exists either way. Treating the peer win as a
        failure refused the replay and sent the user back for a retry that was
        not needed, while a usable session was already on disk.
        """
        from linkedin_mcp_server.session_state import PeerSessionInPlaceError

        owner, calls = _owner_that_fails_with(
            AuthMissingOnOwnerError("no session", nothing_ran_yet=True)
        )

        with (
            self._profile_is_free(),
            patch(
                "linkedin_mcp_server.daemon.auth_repair._repair_auth_locally",
                new_callable=AsyncMock,
                side_effect=PeerSessionInPlaceError("another client signed in"),
            ),
        ):
            async with Client(_proxy_to(owner)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        # Replayed, and the owner served it the second time.
        assert len(calls) == 2
        assert result.is_error is False
        assert result.content[0].text == "read ok"


class TestTheRepairRunsForReal:
    """The same replay, with the production repair instead of a stand-in.

    Every test above replaces ``_repair_auth_locally`` with a mock that returns
    or raises on command. That is the right shape for asking what the middleware
    does with an outcome, and the wrong one for asking whether the outcome ever
    occurs: both functions behind it report a *started* login by raising, while
    the window is still open. Mocked away, the middleware was measured to abandon
    every repair one step before it worked, on both paths, and the tests above
    stayed green throughout.

    So these stub only the login itself -- the one thing a test cannot do -- and
    let the real bootstrap code run in between.
    """

    def _profile_is_free(self):
        return patch(
            "linkedin_mcp_server.daemon.auth_repair._browser_still_holds_the_profile",
            return_value=False,
        )

    def _a_login_that(self, *, takes: float, succeeds: bool = True):
        """Stub the login flow, and with it what readiness reports afterwards.

        *takes* is what separates the two cases that matter: a login finishing
        inside the inline budget returns through the normal path, while a slower
        one leaves ``_start_login_if_needed`` raising "in progress" -- which is
        every login a person actually performs.
        """
        done: list[bool] = []

        async def login() -> None:
            await asyncio.sleep(takes)
            if succeeds:
                done.append(True)

        return patch.multiple(
            "linkedin_mcp_server.bootstrap",
            _run_login_flow=AsyncMock(side_effect=login),
            _force_move_auth_state_aside=lambda *a, **k: None,
            _auto_import_allowed=lambda *a, **k: False,
            # A login that succeeded has written a session; one that failed has
            # not. This is what the wait reads to decide whether to replay.
            _auth_ready=lambda *a, **k: bool(done),
        )

    @contextlib.contextmanager
    def _the_deadline_passes_once(
        self, passed: asyncio.Event
    ) -> Generator[list[float]]:
        """Pass the call's deadline when *passed* is set, and not before.

        Every wait a call makes goes through ``proxy._by`` with the call's one
        deadline. Here each wait also ends the way that deadline ends it once
        *passed* is set, so a test chooses the step the deadline lands in. A
        budget raced against the wall clock instead lands wherever the runner
        stalls: a pause before the repair's answer spent a one second budget
        before the replay ever started. Yields every deadline a wait was given.
        """
        real_by = daemon_proxy._by
        deadlines: list[float] = []

        async def by[T](deadline: float, awaitable: Awaitable[T]) -> T:
            deadlines.append(deadline)
            work = asyncio.ensure_future(real_by(deadline, awaitable))
            passing = asyncio.ensure_future(passed.wait())
            try:
                await asyncio.wait({work, passing}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                passing.cancel()
            if not work.done():
                work.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await work
                raise daemon_proxy._OutOfTime
            return work.result()

        with patch.object(daemon_proxy, "_by", by):
            yield deadlines

    @pytest.fixture(autouse=True)
    def _short_budget(self, monkeypatch):
        """Scale the inline wait down, keeping the shape of the real timings.

        Installed explicitly so the shortened budget cannot depend on config
        left behind by another test.
        """
        from linkedin_mcp_server.config import set_config
        from linkedin_mcp_server.config.schema import AppConfig

        config = AppConfig()
        config.browser.login_inline_wait_seconds = 0.2
        # Not what budgets the repair: that is the call's one deadline, which
        # `_proxy_to` hands the middleware the way `create_mcp_server` does.
        config.server.tool_timeout_seconds = 6.0
        set_config(config)

    async def test_a_stale_session_is_replayed_once_the_login_succeeds(self):
        """The path that never replayed: this one raises immediately, always."""
        owner, calls = _owner_that_fails_with(
            AuthStaleOnOwnerError("dead", nothing_ran_yet=True, generation="g-old")
        )

        with self._profile_is_free(), self._a_login_that(takes=0.05):
            async with Client(_proxy_to(owner)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        assert len(calls) == 2, "the call was never run again"
        assert result.is_error is False
        assert result.content[0].text == "read ok"

    async def test_a_slow_sign_in_is_still_replayed(self):
        """A login outlasting the inline budget, which is every human one.

        The missing path used to pass only because the stub finished at once.
        Give it a login somebody has to type into and it raised "in progress",
        which the frontend read as a failed repair.
        """
        owner, calls = _owner_that_fails_with(
            AuthMissingOnOwnerError("no session", nothing_ran_yet=True)
        )

        with self._profile_is_free(), self._a_login_that(takes=0.6):
            async with Client(_proxy_to(owner)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        assert len(calls) == 2, "a login slower than the budget was not waited out"
        assert result.is_error is False

    async def test_a_login_that_fails_is_not_replayed(self):
        """Waiting is not the same as assuming success."""
        owner, calls = _owner_that_fails_with(
            AuthMissingOnOwnerError("no session", nothing_ran_yet=True)
        )

        with self._profile_is_free(), self._a_login_that(takes=0.05, succeeds=False):
            async with Client(_proxy_to(owner)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        assert len(calls) == 1, "the call was replayed with no session to serve it"
        assert result.is_error is True

    async def test_a_sign_in_slower_than_the_wait_gives_up_without_replaying(self):
        """The client is blocked on this call, so the wait cannot be unbounded.

        Giving up costs only this attempt: the login keeps running, and the next
        call finds the session it writes.
        """
        from linkedin_mcp_server.config import get_config

        owner, calls = _owner_that_fails_with(
            AuthMissingOnOwnerError("no session", nothing_ran_yet=True)
        )
        get_config().server.tool_timeout_seconds = 0.4

        with self._profile_is_free(), self._a_login_that(takes=5.0):
            async with Client(_proxy_to(owner, budget=0.4)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        assert len(calls) == 1
        assert result.is_error is True

    async def test_the_wait_stays_inside_a_shortened_tool_budget(self):
        """A user who lowers TOOL_TIMEOUT must still get the readable answer.

        The wait was a fixed 150 seconds once. Measured against
        ``TOOL_TIMEOUT=60``: the client's call was cut short while the middleware
        was still waiting, so the user got a bare timeout instead of "sign-in
        still in progress". Nothing was corrupted -- the login survived and the
        next call worked -- but the explanation is the part a person acts on.

        The budget asked for is asserted rather than the wall clock it produces.
        A first version timed the whole call and compared against the timeout: it
        passed alone and failed inside the full suite at 1.22s against 1.2s,
        because everything else in the call is also on that clock and a loaded
        machine stretches all of it. That measures the runner, not the code.

        Both halves of the arithmetic are checked. Asserting only "less than the
        timeout" left the subtraction untested: dropping ``- already_spent``
        yields five sixths of the budget, which is still under it, and the test
        stayed green while the overrun it exists for came back.

        The deadline passes once the wait has begun, never on the wall clock: a
        one second budget raced against the runner was spent by a pause before
        the wait was reached, and the test then saw no wait at all.
        """
        # The TOOL_TIMEOUT above, which no step of this call comes near.
        budget = 60.0
        owner, calls = _owner_that_fails_with(
            AuthMissingOnOwnerError("no session", nothing_ran_yet=True)
        )
        asked_for: list[float] = []
        waiting = asyncio.Event()

        real_wait = daemon_auth._wait_for_the_sign_in

        async def record(timeout: float) -> bool:
            asked_for.append(timeout)
            waiting.set()
            return await real_wait(timeout)

        with (
            self._profile_is_free(),
            self._a_login_that(takes=30.0),
            patch.object(daemon_auth, "_wait_for_the_sign_in", record),
            self._the_deadline_passes_once(waiting),
        ):
            async with Client(_proxy_to(owner, budget=budget)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        assert asked_for, "the sign-in was never waited for"
        share = budget * 5 / 6
        # Strictly under the share, because time had already gone before this was
        # reached. Comparing against the share rather than against a second clock
        # reading: an earlier version subtracted a duration measured from the
        # start of the *test*, which includes client setup the middleware's own
        # clock never saw, and it failed at 1.22s against 1.2s under full-suite
        # load while passing alone. That measured the runner.
        assert asked_for[0] < share, "the spent time was not subtracted"
        assert result.is_error is True
        assert len(calls) == 1
        # The exact arithmetic, away from the clock, is pinned where it is
        # decided: `test_daemon_call_core.py`, the sign-in wait's end.

    async def test_a_replay_that_runs_long_does_not_hang_the_client(self):
        """Waiting bounded and replaying unbounded still overruns the deadline.

        Once nothing bounded the whole path: the forwarded call got its own
        deadline per hop, so the first call, the wait and the replay each stayed
        inside one while their sum stayed inside nothing. A sign-in finishing
        near the end of the wait, followed by a slow replay, put the client past
        its deadline with the answer already in hand. The replay now ends at the
        call's one deadline like every other wait.

        The owner's readable failure is the right answer then: the session now
        exists, so the next call succeeds, and a bare transport error would say
        none of that.

        Read-only, which is what makes giving up safe here: an abandoned read
        costs a wasted page load. The mutating case below must not do this.

        The deadline passes once the replay has started, never on the wall
        clock, and every wait of the call must have been given that deadline.
        """
        owner = FastMCP("owner", mask_error_details=True)
        calls: list[int] = []
        replaying = asyncio.Event()

        @owner.tool(annotations={"readOnlyHint": True})
        async def read_page() -> str:
            calls.append(1)
            if len(calls) == 1:
                raise_tool_error(
                    AuthMissingOnOwnerError("no session", nothing_ran_yet=True),
                    "read_page",
                )
            replaying.set()
            await asyncio.sleep(30)  # a replay that outlives the call
            return "read ok"

        owner.add_middleware(OwnerAuthSignalMiddleware())
        with (
            self._profile_is_free(),
            self._a_login_that(takes=0.05),
            self._the_deadline_passes_once(replaying) as deadlines,
        ):
            async with Client(_proxy_to(owner, budget=20.0)) as client:
                result = await client.call_tool("read_page", raise_on_error=False)

        assert len(calls) == 2, "the replay never ran"
        # Every wait of the call, the replay's included, ended at one deadline,
        # so the replay got no budget of its own.
        assert len(set(deadlines)) == 1, deadlines
        # The owner's own words, not a timeout: the client is told what happened
        # and that retrying now works.
        assert result.is_error is True
        assert "no session" in result.content[0].text

    async def test_a_tool_that_changes_something_is_never_replayed(self):
        """Repaired, and left for the caller to run again.

        No bound on the replay can make this safe, and two attempts showed why.
        Bounding it locally left the owner finishing the mutation after the
        frontend had reported failure, because cancellation is not forwarded
        across the hop: measured over a real loopback owner, the client was
        answered at 0.66s with an error and the effect landed 0.7s later.
        Removing the bound only moved the deadline: an MCP client cancelling its
        own call produced the same orphan, and the retry sent the message twice.

        So the decision goes to the user, who knows whether it happened. Asking
        costs one retry; guessing wrong sends it twice.
        """
        owner = FastMCP("owner", mask_error_details=True)
        calls: list[int] = []
        sent: list[str] = []

        @owner.tool(annotations={"destructiveHint": True})
        async def send() -> str:
            calls.append(1)
            if len(calls) == 1:
                raise_tool_error(
                    AuthMissingOnOwnerError("no session", nothing_ran_yet=True),
                    "send",
                )
            sent.append("message")
            return "sent"

        owner.add_middleware(OwnerAuthSignalMiddleware())
        with self._profile_is_free(), self._a_login_that(takes=0.05):
            async with Client(_proxy_to(owner, budget=5.0)) as client:
                result = await client.call_tool("send", raise_on_error=False)
            # Repaired all the same, which is what makes the retry the message
            # asks for work. Read inside the patch, where readiness reflects the
            # stubbed login rather than the real filesystem.
            from linkedin_mcp_server.bootstrap import _auth_ready

            repaired = _auth_ready()

        assert calls == [1], "a mutating call was run again on its own"
        assert sent == [], "the message was sent without the user asking twice"
        assert repaired, "the auth was not repaired either"
        assert result.is_error is True
        assert "no session" in result.content[0].text

    async def test_an_unannotated_tool_counts_as_mutating(self):
        """A tool that promised nothing is not treated as safe.

        Only ``readOnlyHint`` earns a replay. Defaulting the other way would make
        every future tool replayable until someone remembered to annotate it, and
        the failure would be silent and irreversible.
        """
        owner = FastMCP("owner", mask_error_details=True)
        calls: list[int] = []

        @owner.tool  # no annotations at all
        async def act() -> str:
            calls.append(1)
            if len(calls) == 1:
                raise_tool_error(
                    AuthMissingOnOwnerError("no session", nothing_ran_yet=True),
                    "act",
                )
            return "done"

        owner.add_middleware(OwnerAuthSignalMiddleware())
        with self._profile_is_free(), self._a_login_that(takes=0.05):
            async with Client(_proxy_to(owner, budget=5.0)) as client:
                result = await client.call_tool("act", raise_on_error=False)

        assert calls == [1], "an unannotated tool was replayed"
        assert result.is_error is True

    @pytest.mark.parametrize(
        ("arguments", "replayed"),
        [({}, True), ({"items": None}, True), ({"items": []}, True)]
        + [({"items": ["1"]}, False)],
        ids=["absent", "null", "empty", "given"],
    )
    async def test_a_writing_argument_left_out_makes_the_call_a_read(
        self, arguments: dict[str, Any], replayed: bool
    ):
        """A tool that writes only through one argument, read through its meta.

        Annotated as the writer it can be, so the annotations alone keep every
        call from a replay. The meta entry crosses the hop with the listing,
        and a call that passed none of the arguments it names is run again
        like any read; one that passed one is left to the caller.
        """
        owner = FastMCP("owner", mask_error_details=True)
        calls: list[int] = []

        @owner.tool(
            annotations={"readOnlyHint": False, "destructiveHint": True},
            meta={WRITES_WHEN_META_KEY: ["items"]},
        )
        async def search(items: list[str] | None = None) -> str:
            calls.append(1)
            if len(calls) == 1:
                raise_tool_error(
                    AuthMissingOnOwnerError("no session", nothing_ran_yet=True),
                    "search",
                )
            return "read ok"

        owner.add_middleware(OwnerAuthSignalMiddleware())
        with self._profile_is_free(), self._a_login_that(takes=0.05):
            async with Client(_proxy_to(owner, budget=5.0)) as client:
                result = await client.call_tool(
                    "search", arguments, raise_on_error=False
                )

        assert len(calls) == (2 if replayed else 1)
        assert result.is_error is not replayed


def _answer_in(body: bytes, media: str) -> dict[str, Any]:
    """The JSON-RPC answer in a tool call's response body, JSON or event stream."""
    if media.startswith("application/json"):
        return json.loads(body)
    events = [
        json.loads(line.removeprefix(b"data:"))
        for line in body.splitlines()
        if line.startswith(b"data:")
    ]
    (answer,) = [event for event in events if "id" in event and "method" not in event]
    return answer


class _Cut(httpx2.AsyncByteStream):
    """A body that ends after *delivered*, with *reset* raised there if given."""

    def __init__(self, delivered: bytes, reset: httpx2.ReadError | None) -> None:
        self.delivered = delivered
        self.reset = reset

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.delivered
        if self.reset is not None:
            raise self.reset

    async def aclose(self) -> None:
        return None


class _LosesTheFirstMarker(Interceptor):
    """An owner whose first auth marker never reaches the frontend whole.

    Every request reaches the owner, and every tool answer is read here in full
    and kept with its media type. The first one carrying a marker is then
    delivered cut, as *cut* says: ``"reset"`` resets the body half way,
    ``"event stream"`` ends the stream without the blank line that would end
    its last event. Every other answer passes through intact.
    """

    def __init__(self, owner: FastMCP, *, cut: str) -> None:
        super().__init__(owner)
        self.cut = cut
        #: Each tool answer's media type and marker, as the owner produced them.
        self.answers: list[tuple[str, dict[str, Any] | None]] = []
        #: The bytes of the cut answer that never reached the frontend.
        self.withheld: bytes | None = None

    async def handle(
        self, message: dict[str, Any] | None, request: httpx2.Request, forward: Forward
    ) -> httpx2.Response:
        response = await forward()
        if method_of(message) != "tools/call":
            return response
        body = await response.aread()
        media = response.headers.get("content-type", "")
        result = _answer_in(body, media).get("result", {})
        marker = result.get("_meta", {}).get(MARKER_KEY)
        self.answers.append((media, marker))
        if self.withheld is not None or marker is None:
            return httpx2.Response(
                response.status_code, headers=response.headers, content=body
            )
        reset: httpx2.ReadError | None = None
        if self.cut == "reset":
            delivered = body[: len(body) // 2]
            reset = httpx2.ReadError(
                "the owner's connection was reset", request=request
            )
        else:
            # The last event's data line keeps its own line break; only the
            # blank line after it, which completes the event, is withheld.
            kept = body.rstrip(b"\r\n")
            delivered = body[: len(kept) + (len(body) - len(kept)) // 2]
        self.withheld = body[len(delivered) :]
        headers = [
            (name, value)
            for name, value in response.headers.multi_items()
            if name.lower() != "content-length"
        ]
        return httpx2.Response(
            response.status_code, headers=headers, stream=_Cut(delivered, reset)
        )


class TestALostMarkerResponse:
    """H-R16: the owner's stale marker is produced, then lost on the hop back.

    The owner has already closed its browser and latched by the time its answer
    leaves, so losing that answer must leave the decision with the user and the
    repair with the next call. Production on both sides of the hop: the owner's
    readiness gate, ``handle_auth_error``, latch and marker, and a proxy as
    ``create_mcp_server`` assembles it, with a backend whose election finds the
    same owner again. Only the browser, the login and the socket are stood in.
    """

    @pytest.fixture
    def session(self, tmp_path: Path) -> Path:
        """A working session on disk, under this test's profile only."""
        from linkedin_mcp_server.config import set_config
        from linkedin_mcp_server.config.schema import AppConfig
        from linkedin_mcp_server.session_state import (
            portable_cookie_path,
            write_source_state,
        )

        profile = tmp_path / "profile"
        config = AppConfig()
        config.browser.user_data_dir = str(profile)
        # Never launched: it only takes the gate past the managed browser
        # install, straight to the auth check.
        config.browser.chrome_path = str(tmp_path / "chrome")
        set_config(config)
        (profile / "Default").mkdir(parents=True, exist_ok=True)
        (profile / "Default" / "Cookies").write_text("placeholder")
        portable_cookie_path(profile).write_text("[]")
        write_source_state(profile)
        return profile

    @staticmethod
    def _session_files(profile: Path) -> dict[Path, bytes]:
        from linkedin_mcp_server.session_state import (
            portable_cookie_path,
            source_state_path,
        )

        files = (
            profile / "Default" / "Cookies",
            portable_cookie_path(profile),
            source_state_path(profile),
        )
        return {path: path.read_bytes() for path in files}

    @pytest.mark.parametrize("cut", ["reset", "event stream"])
    async def test_the_caller_is_told_it_is_unknown_and_the_next_call_repairs(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path, session: Path, cut: str
    ):
        from test_daemon_proxy import _attachment, _backend, _elected

        from linkedin_mcp_server import dependencies
        from linkedin_mcp_server.bootstrap import (
            RuntimePolicy,
            current_login_generation,
            initialize_bootstrap,
        )
        from linkedin_mcp_server.core.exceptions import AuthenticationError
        from linkedin_mcp_server.dependencies import get_ready_extractor, tool_errors
        from linkedin_mcp_server.server import create_mcp_server
        from linkedin_mcp_server.server_role import (
            ServerRole,
            reset_process_role_for_testing,
            set_process_role,
        )

        broken = current_login_generation()
        assert broken is not None
        before = self._session_files(session)

        owner = FastMCP("owner", mask_error_details=True)
        runs: list[str] = []
        acquired: list[MagicMock] = []
        # The hop always asks for progress, and the owner answers as an event
        # stream once it reports some, and as one JSON body otherwise.
        streams = cut == "event stream"

        # Mutating, so a read-only replay cannot paper over the loss.
        @owner.tool(annotations={"destructiveHint": True})
        @tool_errors
        async def send_message(message: str, ctx: Context) -> str:
            await get_ready_extractor(ctx, tool_name="send_message")
            runs.append(message)
            if streams:
                await ctx.report_progress(progress=1, total=2, message="sending")
            # The session dies after the tool has started acting.
            raise AuthenticationError("LinkedIn signed this session out")

        owner.add_middleware(OwnerAuthSignalMiddleware())

        async def a_live_browser() -> MagicMock:
            browser = MagicMock()
            browser.page.is_closed.return_value = False
            browser.page_crashed = False
            browser.context.browser.is_connected.return_value = True
            acquired.append(browser)
            return browser

        monkeypatch.setattr(dependencies, "get_or_create_browser", a_live_browser)
        monkeypatch.setattr(dependencies, "ensure_authenticated", AsyncMock())
        initialize_bootstrap(RuntimePolicy.MANAGED)

        attachment = _attachment(tmp_path)
        hop = _LosesTheFirstMarker(owner, cut=cut)
        _OWNERS[attachment.descriptor.url] = hop
        monkeypatch.setattr(
            "linkedin_mcp_server.daemon.election.obtain_owner",
            lambda *_a, **_k: _elected(attachment),
        )
        proxy = create_mcp_server(
            role=ServerRole.PROXY,
            proxy_backend=_backend(attachment, tmp_path),
            tool_timeout=10.0,
        )
        # One process hosts both halves. The proxy claims its role as it is
        # assembled and reads none on this path afterwards, while the owner's
        # gates read theirs at call time.
        reset_process_role_for_testing()
        set_process_role(ServerRole.OWNER)

        progress: list[str | None] = []

        async def heard(_progress: float, _total: float | None, text: str | None):
            progress.append(text)

        with patch.object(
            daemon_auth, "_repair_auth_locally", new_callable=AsyncMock
        ) as repair:
            async with Client(proxy, progress_handler=heard) as client:
                lost = await asyncio.wait_for(
                    client.call_tool(
                        "send_message", {"message": "hi"}, raise_on_error=False
                    ),
                    30,
                )

                # 1. The owner did produce the marker, for the broken session,
                # as not replayable, and it was the answer that was cut.
                ((media, produced),) = hop.answers
                expected = "text/event-stream" if streams else "application/json"
                assert media.startswith(expected), media
                assert produced is not None
                assert produced["reason"] == "stale"
                assert produced["generation"] == broken
                assert produced["replayable"] is False
                if streams:
                    # Its progress event arrived; only the final event's
                    # terminating blank line did not.
                    assert progress == ["sending"]
                    assert hop.withheld in (b"\r\n", b"\n", b"\r")
                else:
                    assert hop.withheld
                # 2. The caller is told nobody knows, and nothing reads as success.
                assert lost.is_error is True
                assert lost.structured_content is not None
                assert lost.structured_content["status"] == "outcome_unknown"
                assert lost.structured_content["retry_safe"] is False
                assert MARKER_KEY not in (lost.meta or {})
                # 3. Ran once, and the lost marker started no repair.
                assert runs == ["hi"]
                repair.assert_not_awaited()
                # 4. Nothing touched the session it named.
                assert self._session_files(session) == before
                assert current_login_generation() == broken

                again = await asyncio.wait_for(
                    client.call_tool(
                        "send_message", {"message": "hi"}, raise_on_error=False
                    ),
                    30,
                )

        # 5. The intact answer names the same session, refused before the tool
        # body, so now replayable, without the browser being taken again.
        assert len(acquired) == 1, "the latched owner took the browser again"
        assert runs == ["hi"], "the tool body ran again"
        assert again.is_error is True
        assert again.meta is not None
        marker = again.meta[MARKER_KEY]
        assert marker["reason"] == "stale"
        assert marker["generation"] == broken
        assert marker["replayable"] is True
        # 6. That answer is the one the repair starts from.
        repair.assert_awaited_once_with("stale", broken)


class TestWhichRolesGetWhichHalf:
    """Each half belongs to exactly one role, and the wrong pairing is silent."""

    def _built(self, role):
        """A server of *role*, built as a freshly spawned process would.

        Reuses the helper in ``test_server.py`` rather than growing a second one:
        it already knows the arguments each role cannot be built without, and the
        role is process state, so each build has to start from an unset one.
        """
        from test_server import _server_for  # tests/ is on the path, not a package

        return _server_for(role)

    def test_only_the_owner_signals(self):
        from linkedin_mcp_server.server_role import ServerRole

        for role in ServerRole:
            has_it = any(
                isinstance(m, OwnerAuthSignalMiddleware)
                for m in self._built(role).middleware
            )
            assert has_it == (role is ServerRole.OWNER), role

    def test_only_the_proxy_repairs(self):
        from linkedin_mcp_server.server_role import ServerRole

        # A DIRECT server must not get it either: it already repairs its own auth
        # inline, and a second path would run a login on top of that one.
        for role in ServerRole:
            has_it = any(
                isinstance(m, FrontendCallMiddleware)
                for m in self._built(role).middleware
            )
            assert has_it == (role is ServerRole.PROXY), role

    def test_the_owners_signal_sits_outside_the_serializing_middleware(self):
        # Not a safety requirement, and an earlier version of this claimed it was:
        # close_browser does not consult the in-flight count, so quiescence works
        # from the inner position too. It is asserted because the marker reports
        # whether the profile is still held, and from inside that answer describes
        # the layer below rather than the process.
        from linkedin_mcp_server.sequential_tool_middleware import (
            SequentialToolExecutionMiddleware,
        )
        from linkedin_mcp_server.server_role import ServerRole

        kinds = [type(m) for m in self._built(ServerRole.OWNER).middleware]

        assert kinds.index(OwnerAuthSignalMiddleware) < kinds.index(
            SequentialToolExecutionMiddleware
        )
