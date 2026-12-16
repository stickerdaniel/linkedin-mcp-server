"""Every browser call hands the next one a fresh tab, however it ends.

The soak in ``test_tab_renewal_soak.py`` measures what the renewal is for;
these cases pin when it runs: inside the call's hold on the browser, after a
failed or cancelled call as well, and never in the way of the lease.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import anyio
import pytest

import linkedin_mcp_server.drivers.browser as driver
from linkedin_mcp_server.core.tab_retention import retain_tool_tab
from linkedin_mcp_server.sequential_tool_middleware import (
    SequentialToolExecutionMiddleware,
)


@pytest.fixture
def held(monkeypatch):
    """A lease and a browser whose events are recorded in order."""
    events: list[str] = []
    lease = MagicMock()
    lease.try_acquire.return_value = True
    lease.release.side_effect = lambda: events.append("lease released")
    monkeypatch.setattr(
        "linkedin_mcp_server.sequential_tool_middleware.get_profile_lease",
        lambda: lease,
    )
    monkeypatch.setattr(driver, "note_activity", lambda: events.append("call ended"))
    monkeypatch.setattr(driver, "release_profile_if_idle_or_requested", AsyncMock())

    browser = MagicMock()
    browser.page_crashed = False

    async def renew_page() -> bool:
        events.append("tab renewed")
        return True

    browser.renew_page = renew_page
    monkeypatch.setattr(driver, "_browser", browser)
    return events, browser


def _context() -> MagicMock:
    context = MagicMock()
    context.message.name = "get_person_profile"
    context.fastmcp_context = None
    return context


async def test_the_tab_is_renewed_before_the_call_lets_go(held):
    events, _ = held

    async def call_next(_context):
        events.append("tool ran")
        return "ok"

    result = await SequentialToolExecutionMiddleware().on_call_tool(
        _context(), cast(Any, call_next)
    )

    assert result == "ok"
    assert events == ["tool ran", "tab renewed", "call ended", "lease released"]


async def test_a_failed_call_still_leaves_a_fresh_tab(held):
    events, _ = held

    async def call_next(_context):
        raise TimeoutError("the page never answered")

    with pytest.raises(TimeoutError):
        await SequentialToolExecutionMiddleware().on_call_tool(
            _context(), cast(Any, call_next)
        )

    assert events == ["tab renewed", "call ended", "lease released"]


@pytest.mark.parametrize("refused", [False, True])
async def test_operator_work_keeps_the_tab_for_this_call_only(held, refused):
    events, _ = held

    async def retain_from_child():
        retain_tool_tab()

    async def occupied(_context):
        await asyncio.create_task(retain_from_child())
        if refused:
            raise ValueError("An editor is open.")
        return "read finished while the editor was in use"

    middleware = SequentialToolExecutionMiddleware()
    if refused:
        with pytest.raises(ValueError, match="An editor is open"):
            await middleware.on_call_tool(_context(), cast(Any, occupied))
    else:
        assert await middleware.on_call_tool(_context(), cast(Any, occupied)) == (
            "read finished while the editor was in use"
        )

    assert events == ["call ended", "lease released"]

    async def ordinary(_context):
        return "ok"

    assert await middleware.on_call_tool(_context(), cast(Any, ordinary)) == "ok"
    assert events[-3:] == ["tab renewed", "call ended", "lease released"]


async def test_a_cancel_during_renewal_waits_for_it_and_for_the_lease(held):
    events, browser = held
    renewing = asyncio.Event()
    finish = asyncio.Event()

    async def slow_renew() -> bool:
        renewing.set()
        await finish.wait()
        events.append("tab renewed")
        return True

    browser.renew_page = slow_renew

    async def call_next(_context):
        return "ok"

    task = asyncio.create_task(
        SequentialToolExecutionMiddleware().on_call_tool(
            _context(), cast(Any, call_next)
        )
    )
    await renewing.wait()
    task.cancel()
    await asyncio.sleep(0)
    finish.set()

    with pytest.raises(asyncio.CancelledError):
        await task
    assert events == ["tab renewed", "call ended", "lease released"]


async def test_a_cancel_during_renewal_stays_the_cancel_scopes_own(held):
    events, browser = held
    renewing = asyncio.Event()
    finish = asyncio.Event()

    async def slow_renew() -> bool:
        renewing.set()
        await finish.wait()
        events.append("tab renewed")
        return True

    browser.renew_page = slow_renew

    async def call_next(_context):
        return "ok"

    with anyio.CancelScope() as scope:
        async with anyio.create_task_group() as group:

            async def cancel_once_renewing() -> None:
                await renewing.wait()
                asyncio.get_running_loop().call_later(0.05, finish.set)
                scope.cancel()

            group.start_soon(cancel_once_renewing)
            await SequentialToolExecutionMiddleware().on_call_tool(
                _context(), cast(Any, call_next)
            )

    assert scope.cancelled_caught
    assert events == ["tab renewed", "call ended", "lease released"]


async def test_a_cancel_survives_the_handoff_after_renewal(held, monkeypatch):
    events, browser = held
    renewing = asyncio.Event()
    finish = asyncio.Event()

    async def slow_renew() -> bool:
        renewing.set()
        await finish.wait()
        events.append("tab renewed")
        return True

    async def handoff_that_defers_the_cancel() -> None:
        events.append("handed off")
        raise asyncio.CancelledError

    browser.renew_page = slow_renew
    monkeypatch.setattr(
        driver, "release_profile_if_idle_or_requested", handoff_that_defers_the_cancel
    )

    async def call_next(_context):
        return "ok"

    with anyio.CancelScope() as scope:
        async with anyio.create_task_group() as group:

            async def cancel_once_renewing() -> None:
                await renewing.wait()
                asyncio.get_running_loop().call_later(0.05, finish.set)
                scope.cancel()

            group.start_soon(cancel_once_renewing)
            await SequentialToolExecutionMiddleware().on_call_tool(
                _context(), cast(Any, call_next)
            )

    assert scope.cancelled_caught
    assert events == ["tab renewed", "call ended", "lease released", "handed off"]


async def test_a_crashed_browser_is_left_for_the_next_call_to_replace(held):
    events, browser = held
    browser.page_crashed = True

    async def call_next(_context):
        return "ok"

    await SequentialToolExecutionMiddleware().on_call_tool(
        _context(), cast(Any, call_next)
    )

    assert "tab renewed" not in events


async def test_a_renewal_that_fails_does_not_fail_the_call(held):
    events, browser = held

    async def broken_renew() -> bool:
        raise RuntimeError("Target closed")

    browser.renew_page = broken_renew

    async def call_next(_context):
        return "ok"

    result = await SequentialToolExecutionMiddleware().on_call_tool(
        _context(), cast(Any, call_next)
    )

    assert result == "ok"
    assert events == ["call ended", "lease released"]


async def test_a_tab_that_will_not_close_is_never_used_again(monkeypatch):
    """The new tab is adopted before the old one's close, which can hang.

    The driver cuts a hanging renewal short with a timeout; if the manager
    still pointed at the old tab then, every later call would land on it.
    """
    from linkedin_mcp_server.core import browser as core

    monkeypatch.setattr(core, "_CLEANUP_TIMEOUT_SECONDS", 30)
    monkeypatch.setattr(core, "watch_responses", lambda _page: None)
    monkeypatch.setattr(core, "unwatch_responses", lambda _page: None)

    async def hang() -> None:
        await asyncio.sleep(3600)

    old = MagicMock()
    old.close = AsyncMock(side_effect=hang)
    old.is_closed.return_value = False
    new = MagicMock()
    context = MagicMock()
    context.new_page = AsyncMock(return_value=new)
    manager = core.BrowserManager.__new__(core.BrowserManager)
    manager._context = context
    manager._page = old
    manager._page_crashed = False
    monkeypatch.setattr(
        core.BrowserManager, "_windowless", property(lambda _self: False)
    )

    with pytest.raises(TimeoutError):
        await asyncio.wait_for(manager.renew_page(), timeout=0.2)

    assert manager.page is new


async def test_a_windowless_browser_keeps_its_tab(monkeypatch):
    from linkedin_mcp_server.core import browser as core

    page = MagicMock()
    context = MagicMock()
    context.new_page = AsyncMock()
    manager = core.BrowserManager.__new__(core.BrowserManager)
    manager._context = context
    manager._page = page
    monkeypatch.setattr(
        core.BrowserManager, "_windowless", property(lambda _self: True)
    )

    assert await manager.renew_page() is False
    assert manager.page is page
    context.new_page.assert_not_awaited()


def test_a_retired_tab_no_longer_counts_toward_the_call():
    from linkedin_mcp_server.core import throttle

    class Page:
        def __init__(self) -> None:
            self.listeners: dict[str, list[Any]] = {}

        def on(self, event: str, handler: Any) -> None:
            self.listeners.setdefault(event, []).append(handler)

        def remove_listener(self, event: str, handler: Any) -> None:
            self.listeners[event].remove(handler)

        def emit(self, event: str, payload: Any) -> None:
            for handler in list(self.listeners.get(event, [])):
                handler(payload)

    def refused(url: str) -> MagicMock:
        response = MagicMock()
        response.status = 429
        response.url = url
        response.request = MagicMock()
        response.headers = {}
        return response

    retired, current = Page(), Page()
    throttle.watch_responses(retired)
    throttle.watch_responses(current)
    throttle.unwatch_responses(retired)

    with throttle.browser_call_record():
        stale = refused("https://www.linkedin.com/feed/poll")
        retired.emit("request", stale.request)
        retired.emit("response", stale)
        assert throttle.throttled_count() == 0

        live = refused("https://www.linkedin.com/in/someone/")
        current.emit("request", live.request)
        current.emit("response", live)
        assert throttle.throttled_count() == 1
