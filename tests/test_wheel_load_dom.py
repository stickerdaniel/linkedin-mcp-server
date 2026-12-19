"""Browser-DOM tests for wheel loading and scrollable main content.

The unit suite (``TestWheelLoad`` in ``tests/linkedin/test_capture.py``) fakes
every page read, so it never runs the ``<main>`` length script and never sends
a real wheel event. These tests use headless Chromium to load individual
batches into synthetic documents. The route handler serves both test pages
and aborts every other request.

The fixture is synthetic, so each case is a claim about the algorithm and never
about LinkedIn's markup. Skipped automatically when chromium is not installed;
run locally after ``uv run patchright install chromium --no-shell``.
"""

from __future__ import annotations

import pytest
from patchright.async_api import async_playwright

from linkedin_mcp_server.core.exceptions import OffLinkedInLandingError
from linkedin_mcp_server.linkedin import capture as capture_module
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

SKILLS_URL = "https://www.linkedin.com/in/testuser/details/skills/"
PORTAL_URL = "https://portal.invalid/interstitial"


@pytest.fixture
async def dom_page(monkeypatch):
    monkeypatch.setenv("LINKEDIN_TRACE_MODE", "off")
    # A batch lands 50 ms after its wheel event, well inside this pause, so
    # every round that should grow does. The production pause is 1.5 s.
    monkeypatch.setattr(capture_module, "_WHEEL_LOAD_PAUSE", 0.3)
    async with async_playwright() as playwright:
        try:
            browser = await playwright.chromium.launch(
                channel="chromium", headless=True
            )
            page = await browser.new_page(viewport={"width": 1280, "height": 720})
        except Exception as exc:  # pragma: no cover - environment dependent
            pytest.skip(f"chromium unavailable: {exc}")
        try:
            yield page
        finally:
            await browser.close()


def wheel_loaded_list(batches: int | None) -> str:
    """A list that appends one batch to ``<main>`` per wheel event.

    *batches* is how many it has to give, ``None`` for a list that never ends.
    The first batch is there on load, like the first skills on the real page.
    """
    limit = "Infinity" if batches is None else str(batches)
    return f"""<!DOCTYPE html>
<html lang="en">
  <head><meta charset="utf-8"><title>Skills | LinkedIn</title></head>
  <body>
    <main><ul id="list"></ul></main>
    <script>
      let loaded = 0;
      const addBatch = () => {{
        loaded += 1;
        const item = document.createElement("li");
        item.textContent = "Skill batch " + loaded;
        document.getElementById("list").append(item);
      }};
      addBatch();
      window.addEventListener("wheel", () => {{
        if (loaded < {limit}) setTimeout(addBatch, 50);
      }});
    </script>
  </body>
</html>
"""


def scrollable_results(
    *,
    batches: int = 6,
    container_height: int = 400,
    batch_height: int = 500,
    show_more: bool = False,
    intercept_wheel: bool = False,
) -> str:
    style = (
        f'style="overflow-y: auto; height: {container_height}px; '
        'width: 440px; margin-left: 40px"'
    )
    button = (
        '<button style="position: fixed; left: 560px; top: 460px">'
        "Show more results</button>"
        if show_more
        else ""
    )
    wheel_trap = (
        '<div id="wheel-trap" style="position: fixed; left: 260px; '
        f"top: {container_height / 2}px; transform: translate(-50%, -50%); "
        'width: 100px; height: 100px; overflow-y: auto">'
        '<div style="height: 300px">Nested panel</div></div>'
        if intercept_wheel
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="en">
  <body style="overflow: hidden; height: 720px; margin: 0">
    <main {style}>{button}{wheel_trap}</main>
    <script>
      const main = document.querySelector('main');
      const button = main.querySelector('button');
      const wheelTrap = document.getElementById('wheel-trap');
      let loaded = 0;
      let pending = false;
      const addBatch = () => {{
        pending = false;
        const item = document.createElement('article');
        item.style.height = '{batch_height}px';
        item.textContent = 'Result batch ' + ++loaded;
        main.append(item);
      }};
      const scheduleBatch = () => {{
        pending = true;
        setTimeout(addBatch, 50);
      }};
      if (button) {{
        button.addEventListener('click', () => {{
          button.remove();
          scheduleBatch();
        }});
        main.dataset.wheelBatches = '';
        main.addEventListener('wheel', () => {{
          if (loaded >= 2 && loaded < {batches}) main.dataset.wheelBatches += loaded;
        }});
      }}
      wheelTrap?.addEventListener('wheel', (event) => {{
        event.preventDefault();
        event.stopPropagation();
        wheelTrap.dataset.intercepted = 'true';
      }}, {{ passive: false }});
      addBatch();
      main.addEventListener('scroll', () => {{
        const atBottom =
          main.scrollTop + main.clientHeight >= main.scrollHeight - 40;
        if (atBottom && loaded < {batches} && !pending && !button?.isConnected) {{
          scheduleBatch();
        }}
      }});
    </script>
  </body>
</html>
"""


async def serve(page, linkedin_html: str) -> None:
    async def handle(route) -> None:
        url = route.request.url
        if url == SKILLS_URL:
            await route.fulfill(content_type="text/html", body=linkedin_html)
        elif url.startswith("https://portal.invalid/"):
            await route.fulfill(
                content_type="text/html",
                body="<!DOCTYPE html><main>Not LinkedIn</main>",
            )
        else:
            await route.abort()

    await page.route("**/*", handle)


def capture(page) -> SectionCapture:
    session = PageSession(page)
    return SectionCapture(session, PageNavigator(session), PageContentReader(session))


async def main_text(page) -> str:
    return await page.evaluate("() => document.querySelector('main').innerText")


def batches_on_scroll(scroller_selector: str, label: str) -> str:
    return f"""<script>
      const scroller = document.querySelector('{scroller_selector}');
      const feed = document.getElementById('feed');
      let loaded = 0;
      let pending = false;
      const addBatch = () => {{
        const item = document.createElement('article');
        item.style.height = '7000px';
        item.textContent = '{label} batch ' + ++loaded;
        feed.append(item);
        pending = false;
      }};
      addBatch();
      scroller.addEventListener('scroll', () => {{
        const atBottom =
          scroller.scrollTop + scroller.clientHeight >= scroller.scrollHeight - 40;
        if (atBottom && loaded < 4 && !pending) {{
          pending = true;
          setTimeout(addBatch, 50);
        }}
      }});
    </script>"""


class TestWheelLoadInABrowser:
    async def test_loads_every_batch_then_reports_the_list_complete(self, dom_page):
        await serve(dom_page, wheel_loaded_list(batches=6))
        await dom_page.goto(SKILLS_URL)

        error = await capture(dom_page)._wheel_load(None)

        assert error is None
        text = await main_text(dom_page)
        assert "Skill batch 6" in text
        assert text.count("Skill batch") == 6

    async def test_a_list_that_keeps_growing_is_reported_cut_off(self, dom_page):
        await serve(dom_page, wheel_loaded_list(batches=None))
        await dom_page.goto(SKILLS_URL)

        error = await capture(dom_page)._wheel_load(4)

        assert error is not None
        assert error["error_type"] == "list_incomplete"
        assert (await main_text(dom_page)).count("Skill batch") == 5

    async def test_another_sites_document_is_not_read(self, dom_page):
        await serve(dom_page, wheel_loaded_list(batches=6))
        await dom_page.goto(PORTAL_URL)

        with pytest.raises(OffLinkedInLandingError, match="https://portal.invalid"):
            await capture(dom_page)._wheel_load(None)


async def test_deep_scroll_loads_tall_batches_in_main(dom_page):
    await serve(
        dom_page, scrollable_results(batches=5, container_height=500, batch_height=7000)
    )
    await dom_page.goto(SKILLS_URL)

    metadata, error = await capture(dom_page)._deep_scroll(
        CapturePlan(CaptureMode.DEEP_SCROLL), None
    )

    assert error is None
    assert metadata["reason"] == "complete"
    assert (await main_text(dom_page)).count("Result batch") == 5
    assert metadata["scrolls_done"] <= 8


async def test_deep_scroll_wheels_main_after_clicking_show_more(dom_page):
    await serve(dom_page, scrollable_results(batches=4, show_more=True))
    await dom_page.goto(SKILLS_URL)

    _, error = await capture(dom_page)._deep_scroll(
        CapturePlan(CaptureMode.DEEP_SCROLL), None
    )

    assert error is None
    assert (await main_text(dom_page)).count("Result batch") == 4
    # The scrollTop fallback could still load batches after the click.
    # Check that both batches also received a wheel over main.
    assert await dom_page.locator("main").get_attribute("data-wheel-batches") == "23"


async def test_main_loads_batches_when_a_nested_panel_intercepts_wheel(dom_page):
    await serve(dom_page, scrollable_results(batches=4, intercept_wheel=True))
    await dom_page.goto(SKILLS_URL)

    _, error = await capture(dom_page)._deep_scroll(
        CapturePlan(CaptureMode.DEEP_SCROLL), None
    )

    assert error is None

    intercepted = await dom_page.locator("#wheel-trap").get_attribute(
        "data-intercepted"
    )
    assert intercepted == "true"
    assert (await main_text(dom_page)).count("Result batch") == 4


@pytest.mark.parametrize("visibility", ["hidden", "collapse"])
async def test_scroll_loads_visible_feed_beside_larger_invisible_descendant(
    dom_page, visibility
):
    html = f"""<!DOCTYPE html>
<style>
  html, body {{ height: 100vh; margin: 0; overflow: hidden; }}
  main {{ height: 100vh; overflow: hidden; }}
  #decoy {{
    position: absolute;
    top: 0;
    left: 350px;
    width: 900px;
    height: 600px;
    overflow-y: auto;
    visibility: {visibility};
  }}
  #feed {{ width: 500px; height: 400px; overflow-y: auto; visibility: visible; }}
</style>
<main>
  <section id="decoy"><div style="height: 8000px">Dummy content</div></section>
  <section id="feed"></section>
</main>
{batches_on_scroll("#feed", "Visible")}
"""
    await serve(dom_page, html)
    await dom_page.goto(SKILLS_URL)

    decoy_area, decoy_height, feed_area, feed_height = await dom_page.evaluate(
        """() => ['decoy', 'feed'].flatMap(id => {
            const element = document.getElementById(id);
            const {width, height} = element.getBoundingClientRect();
            return [width * height, element.scrollHeight];
        })"""
    )
    assert decoy_area > feed_area
    assert decoy_height > feed_height

    _, error = await capture(dom_page)._deep_scroll(
        CapturePlan(CaptureMode.DEEP_SCROLL), None
    )

    assert error is None

    assert (await main_text(dom_page)).count("Visible batch") == 4
    assert (
        await dom_page.locator("#decoy").evaluate("(element) => element.scrollTop") == 0
    )


async def test_scroll_loads_batches_in_constrained_body(dom_page):
    html = f"""<!DOCTYPE html>
<style>
  html {{ height: 100%; overflow-y: hidden; }}
  body {{ margin: 0; height: 100vh; overflow-y: auto; }}
</style>
<main id="feed"></main>
{batches_on_scroll("body", "Body")}
"""
    await serve(dom_page, html)
    await dom_page.goto(SKILLS_URL)

    assert await dom_page.evaluate(
        "document.body.scrollHeight > document.body.clientHeight"
    )

    _, error = await capture(dom_page)._deep_scroll(
        CapturePlan(CaptureMode.DEEP_SCROLL), None
    )

    assert error is None

    assert (await main_text(dom_page)).count("Body batch") == 4
    assert await dom_page.evaluate("document.documentElement.scrollTop") == 0
    assert await dom_page.evaluate("document.body.scrollTop") > 0


async def test_deep_scroll_advances_document_when_scrollable_main_is_offscreen(
    dom_page,
):
    html = """<!DOCTYPE html>
<html lang="en">
  <body style="margin: 0">
    <main style="position: fixed; left: -2000px; top: 0; width: 400px; height: 300px; overflow-y: auto">
      <div style="height: 2000px">Offscreen batch 1</div>
    </main>
    <div id="feed"></div>
    <div id="wheel-trap" style="position: fixed; inset: 0; overflow-y: auto">
      <div style="height: 2000px"></div>
    </div>
    <script>
      const main = document.querySelector('main');
      const feed = document.getElementById('feed');
      document.getElementById('wheel-trap').addEventListener('wheel', (event) => {
        event.preventDefault();
        event.stopPropagation();
      }, {passive: false});
      let loaded = 1;
      const addDocBatch = () => {
        const block = document.createElement('section');
        block.style.height = '1400px';
        block.textContent = 'Doc batch ' + loaded;
        feed.append(block);
      };
      addDocBatch();
      window.addEventListener('scroll', () => {
        if (window.scrollY + window.innerHeight >= document.documentElement.scrollHeight - 40 && loaded < 3) {
          loaded += 1;
          addDocBatch();
          const note = document.createElement('p');
          note.textContent = 'Offscreen batch ' + loaded;
          main.append(note);
        }
      });
    </script>
  </body>
</html>
"""
    await serve(dom_page, html)
    await dom_page.goto(SKILLS_URL)

    _, error = await capture(dom_page)._deep_scroll(
        CapturePlan(CaptureMode.DEEP_SCROLL), None
    )

    assert error is None
    assert await dom_page.evaluate("() => window.scrollY") > 0
    assert (await main_text(dom_page)).count("Offscreen batch") == 3


def deep_scroll_expansion_page(*, include_list_button: bool, lang: str = "en") -> str:
    list_button = (
        '<button id="list-more" onclick="this.dataset.clicks = '
        'String(Number(this.dataset.clicks || 0) + 1)">Show more</button>'
        if include_list_button
        else ""
    )
    return f"""<!DOCTYPE html>
<html lang="{lang}">
  <head><meta charset="utf-8"><title>Activity | LinkedIn</title></head>
  <body>
    <main>
      <article>
        <p>First post</p>
        <button id="in-article" onclick="this.dataset.clicks = String(Number(this.dataset.clicks || 0) + 1)">Show more</button>
      </article>
      <div role="listitem">
        <p>Second post</p>
        <button id="in-listitem" onclick="this.dataset.clicks = String(Number(this.dataset.clicks || 0) + 1)">Show all comments</button>
      </div>
      {list_button}
    </main>
  </body>
</html>
"""


class TestDeepScrollMoreInABrowser:
    async def test_clicks_only_list_expansion_button_and_skips_in_card_buttons(
        self, dom_page
    ):
        await serve(dom_page, deep_scroll_expansion_page(include_list_button=True))
        await dom_page.goto(SKILLS_URL)

        clicked = await capture(dom_page)._click_deep_scroll_more()

        assert clicked is True
        clicks = await dom_page.evaluate(
            """() => ({
                article: Number(document.getElementById('in-article').dataset.clicks || 0),
                listitem: Number(document.getElementById('in-listitem').dataset.clicks || 0),
                list: Number(document.getElementById('list-more').dataset.clicks || 0),
            })"""
        )
        assert clicks == {"article": 0, "listitem": 0, "list": 1}

    async def test_skips_when_only_in_card_expansion_buttons_exist(self, dom_page):
        await serve(dom_page, deep_scroll_expansion_page(include_list_button=False))
        await dom_page.goto(SKILLS_URL)

        clicked = await capture(dom_page)._click_deep_scroll_more()

        assert clicked is False
        clicks = await dom_page.evaluate(
            """() => ({
                article: Number(document.getElementById('in-article').dataset.clicks || 0),
                listitem: Number(document.getElementById('in-listitem').dataset.clicks || 0),
            })"""
        )
        assert clicks == {"article": 0, "listitem": 0}

    async def test_skips_expansion_button_when_page_language_is_unsupported(
        self, dom_page
    ):
        await serve(
            dom_page, deep_scroll_expansion_page(include_list_button=True, lang="de")
        )
        await dom_page.goto(SKILLS_URL)

        clicked = await capture(dom_page)._click_deep_scroll_more()

        assert clicked is False
        clicks = await dom_page.evaluate(
            "() => Number(document.getElementById('list-more').dataset.clicks || 0)"
        )
        assert clicks == 0
