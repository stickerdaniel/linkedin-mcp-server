"""The debug switch that holds the browser's messaging writes.

It exists to reach ``send_unconfirmed`` live, so what matters is that a held
write really is held, that reads are not, and that an unreadable setting never
degrades into no hold at all (which would send the message for real).
"""

from __future__ import annotations

import asyncio
import logging
import time

import pytest
from patchright.async_api import async_playwright

from linkedin_mcp_server.debug_utils import hold_message_send, message_send_hold

ENV = "LINKEDIN_DEBUG_HOLD_MESSAGE_SEND"
ORIGIN = "https://www.linkedin.com"
SEND = (
    f"{ORIGIN}/voyager/api/voyagerMessagingDashMessengerMessages?action=createMessage"
)
logger = logging.getLogger(__name__)


class TestMessageSendHold:
    def test_unset_means_no_hold(self, monkeypatch):
        monkeypatch.delenv(ENV, raising=False)
        assert message_send_hold() is None

    def test_reads_seconds_and_abort(self, monkeypatch):
        monkeypatch.setenv(ENV, " 15 ")
        assert message_send_hold() == 15.0
        monkeypatch.setenv(ENV, "Abort")
        assert message_send_hold() == "abort"

    @pytest.mark.parametrize("raw", ["abrt", "0", "-3", "nan", "inf"])
    def test_an_unreadable_value_is_refused(self, monkeypatch, raw):
        monkeypatch.setenv(ENV, raw)
        with pytest.raises(ValueError, match=ENV):
            message_send_hold()


async def _open_linkedin_page(context):
    page = await context.new_page()
    await page.goto(f"{ORIGIN}/messaging/")
    return page


@pytest.fixture
def delivered() -> list[str]:
    """The URLs of the non-GET requests that reached the LinkedIn origin."""
    return []


@pytest.fixture
async def dom_context(delivered):
    """Real chromium context on a LinkedIn origin that the fixture answers."""
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(channel="chromium", headless=True)
            context = await browser.new_context()
        except Exception as exc:  # browser binary missing
            pytest.skip(f"chromium unavailable: {exc}")
        try:

            async def answer(route):
                if route.request.method != "GET":
                    delivered.append(route.request.url)
                await route.fulfill(content_type="text/html", body="ok")

            # Registered first, so it runs after the hold falls back to it.
            await context.route(f"{ORIGIN}/**", answer)
            yield context
        finally:
            await browser.close()


async def _fetch(page, method: str) -> tuple[str, float]:
    started = time.monotonic()
    outcome = await page.evaluate(
        """([url, method]) => fetch(url, {method}).then(
            r => r.text(), () => 'failed')""",
        [SEND, method],
    )
    return outcome, time.monotonic() - started


async def _logged(caplog, text: str) -> None:
    deadline = time.monotonic() + 5
    while not any(text in record.message for record in caplog.records):
        assert time.monotonic() < deadline, f"never logged: {text!r}"
        await asyncio.sleep(0.05)


@pytest.mark.browser_dom
@pytest.mark.xdist_group("browser_runtime")
class TestHoldOnContext:
    async def test_abort_fails_a_messaging_write(self, dom_context, monkeypatch):
        monkeypatch.setenv(ENV, "abort")
        await hold_message_send(dom_context, logger)
        page = await _open_linkedin_page(dom_context)
        assert (await _fetch(page, "POST"))[0] == "failed"

    async def test_seconds_delay_a_messaging_write(
        self, dom_context, delivered, monkeypatch
    ):
        monkeypatch.setenv(ENV, "1")
        await hold_message_send(dom_context, logger)
        page = await _open_linkedin_page(dom_context)
        outcome, elapsed = await _fetch(page, "POST")
        assert outcome == "ok"
        assert elapsed >= 1.0
        assert delivered == [SEND]

    async def test_reads_pass_untouched(self, dom_context, monkeypatch):
        monkeypatch.setenv(ENV, "abort")
        await hold_message_send(dom_context, logger)
        page = await _open_linkedin_page(dom_context)
        assert (await _fetch(page, "GET"))[0] == "ok"

    async def test_unset_installs_nothing(self, dom_context, monkeypatch):
        monkeypatch.delenv(ENV, raising=False)
        await hold_message_send(dom_context, logger)
        page = await _open_linkedin_page(dom_context)
        assert (await _fetch(page, "POST"))[0] == "ok"

    async def test_every_page_of_the_browser_is_held(self, dom_context, monkeypatch):
        # A page opened before the hold and one opened after it, as when the
        # session replaces a crashed page: neither may send for real.
        before = await _open_linkedin_page(dom_context)
        monkeypatch.setenv(ENV, "abort")
        await hold_message_send(dom_context, logger)
        after = await _open_linkedin_page(dom_context)
        assert (await _fetch(before, "POST"))[0] == "failed"
        assert (await _fetch(after, "POST"))[0] == "failed"

    async def test_a_write_held_past_its_page_is_dropped_and_said(
        self, dom_context, delivered, monkeypatch, caplog
    ):
        # What renew_page does after a send_message that gave up confirming:
        # open the next tab, then close the one whose write is still held.
        monkeypatch.setenv(ENV, "1")
        await hold_message_send(dom_context, logger)
        page = await _open_linkedin_page(dom_context)
        await dom_context.new_page()
        caplog.set_level(logging.WARNING, logger=__name__)
        await page.evaluate(
            "url => { fetch(url, {method: 'POST'}).catch(() => {}) }", SEND
        )
        await _logged(caplog, "Debug hold (")
        await page.close()
        await _logged(caplog, "dropped")
        await asyncio.sleep(0.2)
        assert delivered == []
        # Patchright raises a route handler's exception from the next call on
        # the connection, so an unhandled one fails here.
        await dom_context.close()
