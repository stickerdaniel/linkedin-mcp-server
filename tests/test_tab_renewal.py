"""Every browser call hands the next one a fresh tab, however it ends.

The soak in ``test_tab_renewal_soak.py`` measures what the renewal is for;
these cases pin when it runs: inside the call's hold on the browser, after a
failed or cancelled call as well, and never in the way of the lease.
"""

from __future__ import annotations

import asyncio
from typing import Any, cast
from unittest.mock import AsyncMock, MagicMock

import pytest

import linkedin_mcp_server.drivers.browser as driver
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
