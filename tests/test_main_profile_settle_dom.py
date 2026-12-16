"""Browser-DOM tests for the main page settle wait (CaptureMode.SETTLE, #1563).

The unit suite (``tests/linkedin/test_settle.py``) fakes the page, its request
events and every read, so it never runs the ``<main>`` length script and never
sees a real request. These run the real capture in headless chromium against a
synthetic profile that paints its top card, holds still, then fetches a lazy
card through ``/flagship-web/rsc-action/actions/`` the way the profile page
does. Every request is intercepted: the LinkedIn documents and the component
fetch are answered by the route handler, and anything else is aborted, so
nothing leaves the machine.

The fixture is synthetic, so each case is a claim about the algorithm and never
about LinkedIn's markup. Skipped automatically when chromium is not installed;
run locally after ``uv run patchright install chromium --no-shell``.
"""

from __future__ import annotations

import asyncio

import pytest
from patchright.async_api import async_playwright

from linkedin_mcp_server.core.exceptions import OffLinkedInLandingError
from linkedin_mcp_server.linkedin.capture import (
    CaptureMode,
    CapturePlan,
    SectionCapture,
)
from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession

#: CI uses ``--dist loadgroup``. Keep every test that launches Chromium on one
#: worker so browser startups cannot compete with the DOM cases' wall-clock
#: timers.
pytestmark = [
    pytest.mark.browser_dom,
    pytest.mark.xdist_group("browser_runtime"),
]

PROFILE_URL = "https://www.linkedin.com/in/testuser/"
PORTAL_URL = "https://portal.invalid/interstitial"
COMPONENT_URL = "https://www.linkedin.com/flagship-web/rsc-action/actions/component"
STREAM_URL = (
    "https://www.linkedin.com/flagship-web/rsc-action/actions/server-stream-request"
)
LAZY_CARD = "About: synthetic lazy card"


@pytest.fixture
async def dom_page(monkeypatch):
    monkeypatch.setenv("LINKEDIN_TRACE_MODE", "off")
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(
                channel="chromium", headless=True
            )
            page = await browser.new_page()
        except Exception as exc:  # pragma: no cover - environment dependent
            pytest.skip(f"chromium unavailable: {exc}")
        try:
            yield page
        finally:
            await browser.close()


def staged_profile(*, fetch_after_ms: int | None, open_stream: bool = False) -> str:
    """A top card at load, then, after *fetch_after_ms*, one lazy card fetch.

    The card is appended only when the fetch answers. ``None`` makes a page
    that never fetches anything.
    """
    fetch = (
        ""
        if fetch_after_ms is None
        else f"""
      setTimeout(async () => {{
        const response = await fetch({COMPONENT_URL!r}, {{ method: "POST" }});
        const card = document.createElement("section");
        card.textContent = await response.text();
        document.querySelector("main").append(card);
      }}, {fetch_after_ms});"""
    )
    if open_stream:
        fetch += f"""
      fetch({STREAM_URL!r}, {{ method: "POST" }});"""
    return f"""<!DOCTYPE html>
<html lang="en">
  <head><meta charset="utf-8"><title>Test User | LinkedIn</title></head>
  <body>
    <main><h1>Test User</h1><p>Synthetic headline</p></main>
    <script>{fetch}
    </script>
  </body>
</html>
"""


async def serve(page, html: str, *, component_delay: float = 1.5) -> None:
    async def handle(route) -> None:
        url = route.request.url
        if url == PROFILE_URL:
            await route.fulfill(content_type="text/html", body=html)
        elif url.startswith("https://portal.invalid/"):
            await route.fulfill(
                content_type="text/html",
                body="<!DOCTYPE html><main>Not LinkedIn</main>",
            )
        elif url == STREAM_URL:
            await asyncio.Event().wait()  # stays open, like the real stream
        elif url == COMPONENT_URL:
            await asyncio.sleep(component_delay)
            await route.fulfill(content_type="text/plain", body=LAZY_CARD)
        else:
            await route.abort()

    await page.route("**/*", handle)


async def capture_main(page):
    session = PageSession(page)
    capture = SectionCapture(
        session, PageNavigator(session), PageContentReader(session)
    )
    return await capture.capture(
        PROFILE_URL, section_name="main_profile", plan=CapturePlan(CaptureMode.SETTLE)
    )


class TestMainProfileSettleInABrowser:
    async def test_waits_through_the_silent_gap_for_the_lazy_card(self, dom_page):
        """Silent for 1.7 s after load, as measured, then a fetch that takes 4 s.

        The card lands at about 5.7 s: after the 4 s wait for a first fetch and
        its one quiet second, so only the in-flight count can wait for it.
        """
        await serve(dom_page, staged_profile(fetch_after_ms=1700), component_delay=4.0)

        result = await capture_main(dom_page)

        assert "Test User" in result.text
        assert LAZY_CARD in result.text
        assert result.error is None

    async def test_a_page_without_lazy_cards_settles_without_an_error(self, dom_page):
        await serve(dom_page, staged_profile(fetch_after_ms=None))

        result = await capture_main(dom_page)

        assert "Test User" in result.text
        assert result.error is None

    async def test_another_sites_document_is_not_read(self, dom_page):
        await serve(dom_page, staged_profile(fetch_after_ms=None))
        await dom_page.goto(PORTAL_URL)
        session = PageSession(dom_page)
        capture = SectionCapture(
            session, PageNavigator(session), PageContentReader(session)
        )

        with pytest.raises(OffLinkedInLandingError, match="https://portal.invalid"):
            await capture._settle(PORTAL_URL, None)

    async def test_an_open_stream_does_not_hold_the_read_to_the_cap(self, dom_page):
        """The page keeps one stream open; the read ends once the card is in."""
        await serve(dom_page, staged_profile(fetch_after_ms=200, open_stream=True))

        started = asyncio.get_running_loop().time()
        result = await capture_main(dom_page)
        elapsed = asyncio.get_running_loop().time() - started

        assert LAZY_CARD in result.text
        assert result.error is None
        assert elapsed < 10
