"""Browser-DOM tests for saving a job from its LinkedIn posting.

The unit suite mocks ``page.evaluate``, so the programs behind
``JobPageReader.read_save_control`` and ``click_save_control`` never execute
there. These run them against a synthetic posting in headless chromium, with
the navigation stubbed. The markup carries the structure measured on a
redesigned posting on 2026-12-01: one `<button>` above the "About the job"
heading, its text "Save" in nested spans and its aria-label a sentence, which
reads "Saved" once the job is saved. The "More jobs" cards below the heading
are given Save buttons of their own here, which the real ones lack, to show
that nothing below the heading is read. None of LinkedIn's classes, so it is a
claim about which signals are read, not about LinkedIn's layout.

Skipped automatically when chromium is not installed; run locally after
``uv run patchright install chromium --no-shell``.
"""

from __future__ import annotations

import asyncio

from unittest.mock import AsyncMock, patch

import pytest
from patchright.async_api import async_playwright

from linkedin_mcp_server.core.exceptions import LinkedInOperationError
from linkedin_mcp_server.linkedin import job_pages
from linkedin_mcp_server.linkedin.content import PageContentReader
from linkedin_mcp_server.linkedin.job_pages import JobPageReader
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession
from linkedin_mcp_server.linkedin.text import JOB_SAVE_EN_US

pytestmark = [
    pytest.mark.browser_dom,
    pytest.mark.xdist_group("browser_runtime"),
]

POSTING_URL = "https://www.linkedin.com/jobs/view/111/"

# A click on a Save button counts it in the DOM and turns its text to Saved,
# unless the page says the click is ignored. An attribute rather than a
# `window` global, because patchright evaluates in an isolated world.
SAVE_SCRIPT = """
for (const button of document.querySelectorAll('button[aria-label]')) {
    button.addEventListener('click', () => {
        const clicks = Number(document.body.dataset.clicks || '0') + 1;
        document.body.dataset.clicks = String(clicks);
        if (document.body.hasAttribute('data-ignore')) return;
        button.querySelector('span span').textContent = 'Saved';
    });
}
"""


def control(label: str = "Save") -> str:
    return (
        '<button type="button" aria-label="Save the job">'
        f"<span><span>{label}</span></span></button>"
    )


def posting(
    *top: str, below: str = control(), script: str = SAVE_SCRIPT, lang: str = "en"
) -> str:
    """A posting with ``top`` above its description and a "More jobs" card below.

    In the language ``lang`` names, "en" as measured on LinkedIn by default.
    """
    return (
        f'<html lang="{lang}"><body>'
        "<main><h1>Engineer</h1><p>Acme · Paris</p>"
        f"<div>{''.join(top)}</div>"
        "<h2>About the job</h2><p>Build things.</p>"
        '<section><h2>More jobs</h2><a href="https://www.linkedin.com/jobs/view/222/">'
        f"Other job</a>{below}</section></main><script>{script}</script>"
        "</body></html>"
    )


@pytest.fixture
async def dom_page():
    async def answer(route):
        await route.fulfill(status=200, content_type="text/html", body="<p>ok</p>")

    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(
                channel="chromium", headless=True
            )
            context = await browser.new_context()
            page = await context.new_page()
        except Exception as exc:  # pragma: no cover - environment dependent
            pytest.skip(f"chromium unavailable: {exc}")
        await context.route("**/*", answer)
        try:
            yield page
        finally:
            await browser.close()


@pytest.fixture(autouse=True)
def _short_waits(monkeypatch):
    monkeypatch.setattr(job_pages, "_SAVE_READY_TIMEOUT", 1.0)
    monkeypatch.setattr(job_pages, "_SAVE_TIMEOUT", 1.0)


def _reader(page) -> JobPageReader:
    session = PageSession(page)
    return JobPageReader(session, PageNavigator(session), PageContentReader(session))


async def serve(page, html: str) -> JobPageReader:
    await page.goto(POSTING_URL)
    await page.set_content(html)
    return _reader(page)


def stubbed_navigation(reader: JobPageReader):
    return patch.object(reader._navigator, "_navigate_to_page", new_callable=AsyncMock)


async def read(page, html: str) -> str:
    """Serve ``html`` as the posting and read its Save control."""
    reader = await serve(page, html)
    with stubbed_navigation(reader):
        return await reader.read_save_control("111", JOB_SAVE_EN_US)


async def clicks(page) -> int:
    return await page.evaluate("() => Number(document.body.dataset.clicks || '0')")


async def test_an_unsaved_posting_is_saved_by_its_own_control(dom_page):
    reader = await serve(dom_page, posting(control()))
    with stubbed_navigation(reader):
        assert await reader.read_save_control("111", JOB_SAVE_EN_US) == "unsaved"
        assert await reader.click_save_control(JOB_SAVE_EN_US) is True

    assert await clicks(dom_page) == 1
    assert await dom_page.locator("main > div button").inner_text() == "Saved"
    assert await dom_page.locator("section button").inner_text() == "Save"


async def test_a_saved_posting_reads_as_saved(dom_page):
    assert await read(dom_page, posting(control("Saved"))) == "saved"
    assert await clicks(dom_page) == 0


async def test_the_text_and_not_the_aria_label_tells_the_state(dom_page):
    html = posting(control("Saved")).replace("Save the job", "Unsave the job")

    assert await read(dom_page, html) == "saved"


async def test_a_save_control_below_the_description_is_not_the_postings(dom_page):
    assert await read(dom_page, posting()) == "absent"
    assert await clicks(dom_page) == 0


async def test_an_applied_posting_says_so(dom_page):
    assert await read(dom_page, posting("<p>Application submitted</p>")) == "applied"


async def test_a_closed_posting_says_so(dom_page):
    html = posting("<p>No longer accepting applications</p>")

    assert await read(dom_page, html) == "closed"


async def test_the_saved_control_answers_before_a_state_line(dom_page):
    html = posting("<p>No longer accepting applications</p>", control("Saved"))

    assert await read(dom_page, html) == "saved"


@pytest.mark.parametrize("top", [(control(), control()), (control(), control("Saved"))])
async def test_two_controls_are_not_guessed_at(dom_page, top):
    reader = await serve(dom_page, posting(*top))
    with stubbed_navigation(reader):
        assert await reader.read_save_control("111", JOB_SAVE_EN_US) == "ambiguous"

    assert await dom_page.locator("button[data-mcp-save]").count() == 0


async def test_a_control_rendered_late_is_waited_for(dom_page):
    script = (
        "setTimeout(() => {"
        "document.querySelector('main > div').innerHTML = "
        f"{control()!r};"
        "}, 300);"
    )
    assert await read(dom_page, posting(script=script)) == "unsaved"


async def test_a_click_that_changes_nothing_is_not_a_save(dom_page):
    html = posting(
        control(),
        script="document.body.setAttribute('data-ignore', '');" + SAVE_SCRIPT,
    )
    reader = await serve(dom_page, html)
    with stubbed_navigation(reader):
        assert await reader.read_save_control("111", JOB_SAVE_EN_US) == "unsaved"
        assert await reader.click_save_control(JOB_SAVE_EN_US) is False

    assert await clicks(dom_page) == 1


async def test_a_control_replaced_after_the_read_is_not_clicked(dom_page):
    reader = await serve(dom_page, posting(control()))
    with stubbed_navigation(reader):
        assert await reader.read_save_control("111", JOB_SAVE_EN_US) == "unsaved"
        await dom_page.evaluate(
            "() => { document.querySelector('main > div').innerHTML = "
            f"{control()!r}; }}"
        )
        with pytest.raises(Exception, match="Timeout"):
            await reader.click_save_control(JOB_SAVE_EN_US)

    assert await clicks(dom_page) == 0


async def test_a_page_in_another_language_is_not_read(dom_page):
    reader = await serve(dom_page, posting(control(), lang="de"))
    with stubbed_navigation(reader):
        state = await reader.read_save_control("111", JOB_SAVE_EN_US)

    assert state == "unreadable_language"
    assert await dom_page.locator("button[data-mcp-save]").count() == 0


async def test_a_page_in_another_language_is_refused_without_waiting(
    dom_page, monkeypatch
):
    monkeypatch.setattr(job_pages, "_SAVE_READY_TIMEOUT", 30.0)
    html = posting(control(), lang="de").replace("About the job", "Info zum Job")
    reader = await serve(dom_page, html)
    with stubbed_navigation(reader):
        state = await asyncio.wait_for(
            reader.read_save_control("111", JOB_SAVE_EN_US), timeout=5
        )

    assert state == "unreadable_language"


@pytest.mark.parametrize("lang", ["en", "en-US"])
async def test_an_english_page_is_read(dom_page, lang):
    assert await read(dom_page, posting(control(), lang=lang)) == "unsaved"


async def test_a_navigation_off_the_posting_is_an_error(dom_page):
    await dom_page.goto("https://www.linkedin.com/jobs/view/222/")
    await dom_page.set_content(posting(control()))
    reader = _reader(dom_page)
    with stubbed_navigation(reader):
        with pytest.raises(LinkedInOperationError, match="ended on"):
            await reader.read_save_control("111", JOB_SAVE_EN_US)
