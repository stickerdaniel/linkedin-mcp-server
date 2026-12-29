"""Browser-DOM tests for resolving the signed-in member from a loaded page.

The unit suite mocks the evaluation, so the selectors that find the member's
slug never run there. These run the production resolver against synthetic
markup in headless chromium: a claim about the algorithm, not about LinkedIn.

Skipped automatically when chromium is not installed; run locally after
``uv run patchright install chromium --no-shell``.
"""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from patchright.async_api import async_playwright

from linkedin_mcp_server.linkedin.profile_page import ProfilePageReader
from linkedin_mcp_server.linkedin.session import PageSession

pytestmark = [
    pytest.mark.browser_dom,
    pytest.mark.xdist_group("browser_runtime"),
]


@pytest.fixture
async def dom_page():
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(
                channel="chromium", headless=True
            )
            page = await browser.new_page()
        except Exception as exc:  # pragma: no cover - environment dependent
            pytest.skip(f"chromium unavailable: {exc}")
        try:
            # On a LinkedIn address, because the reads refuse any other
            # page, and `set_content` keeps the address it replaces.
            await page.route(
                "https://www.linkedin.com/**",
                lambda route: route.fulfill(content_type="text/html", body=""),
            )
            await page.goto("https://www.linkedin.com/in/me/")
            yield page
        finally:
            await browser.close()


@pytest.mark.parametrize(
    ("head", "body", "expected"),
    [
        pytest.param(
            '<link rel="canonical" href="https://www.linkedin.com/in/ada-lovelace/">',
            '<main><a href="/in/grace-hopper/edit/intro/">Edit</a></main>',
            "ada-lovelace",
            id="canonical-link-wins",
        ),
        pytest.param(
            '<link rel="canonical" href="https://www.linkedin.com/in/me/">',
            '<main><a href="/in/ada-lovelace/edit/intro/">Edit</a></main>',
            "ada-lovelace",
            id="edit-link-when-canonical-is-the-alias",
        ),
        pytest.param(
            "",
            '<main><a href="/in/ada-lovelace/overlay/contact-info/">Contact</a></main>',
            "ada-lovelace",
            id="contact-link",
        ),
        pytest.param(
            "",
            '<main><a href="/in/ada-lovelace/details/skills/">Skills</a></main>',
            "ada-lovelace",
            id="detail-link",
        ),
        pytest.param(
            "",
            '<nav><a href="/in/grace-hopper/edit/intro/">Edit</a></nav>'
            "<main><p>Ada Lovelace</p></main>"
            '<aside><a href="/in/alan-turing/details/skills/">Skills</a></aside>',
            None,
            id="links-outside-main-are-ignored",
        ),
        pytest.param(
            "",
            '<main><a href="/in/grace-hopper/">Grace</a></main>',
            None,
            id="plain-profile-link-is-not-the-member",
        ),
    ],
)
async def test_resolves_the_member_from_the_page(dom_page, head, body, expected):
    await dom_page.set_content(f"<html><head>{head}</head><body>{body}</body></html>")
    reader = ProfilePageReader(PageSession(dom_page), AsyncMock())

    assert await reader._resolve_self_profile_username() == expected
