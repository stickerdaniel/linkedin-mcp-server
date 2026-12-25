"""Browser-DOM tests for the post-boundary read in ``linkedin/feed.py``.

The unit suite mocks ``page.evaluate``, so ``FEED_POST_BOUNDARIES_JS`` never
runs there: boundary selection, nesting and URN ownership are asserted as source
text and nothing else. These cases
execute that program in headless chromium.

Every fixture drives a synthetic container, so each case is a claim about the
algorithm and never about LinkedIn's markup. Skipped automatically when
chromium is not installed; run locally after
``uv run patchright install chromium --no-shell``.
"""

from __future__ import annotations

from typing import Any

import pytest
from patchright.async_api import async_playwright

from linkedin_mcp_server.linkedin.feed import FEED_POST_BOUNDARIES_JS, _FEED_SORT_JS

#: CI uses ``--dist loadgroup``. Keep every test that launches Chromium on one
#: worker so browser startups cannot compete with the DOM cases' wall-clock
#: timers.
pytestmark = [
    pytest.mark.browser_dom,
    pytest.mark.xdist_group("browser_runtime"),
]

BASE_URL = "https://www.linkedin.com/feed/"


@pytest.fixture
async def dom_page():
    """Real chromium page, or skip when no browser is installed."""
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(channel="chromium", headless=True)
            page = await browser.new_page()
        except Exception as exc:  # browser binary missing
            pytest.skip(f"chromium unavailable: {exc}")
        try:
            yield page
        finally:
            await browser.close()


async def snapshot(page: Any, main_body: str) -> dict[str, Any]:
    """Run the boundary read against `main_body` served from the feed address."""
    await page.route(
        "https://www.linkedin.com/**",
        lambda route: route.fulfill(
            content_type="text/html",
            body=f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><title>Feed</title></head>
<body><main>{main_body}</main></body></html>""",
        ),
    )
    await page.goto(BASE_URL)
    return await page.evaluate(FEED_POST_BOUNDARIES_JS)


class TestBoundaryIdentityAgainstRealDom:
    async def test_each_post_boundary_pairs_its_urn_and_text(self, dom_page):
        result = await snapshot(
            dom_page,
            """
            <article data-urn="urn:li:activity:7214916299838103554">
              <p>Ada writes about engines</p>
            </article>
            <article data-urn="urn:li:activity:7424761688761069570">
              <p>Grace on compilers</p>
            </article>
            """,
        )

        assert [p["urn"] for p in result["posts"]] == [
            "urn:li:activity:7214916299838103554",
            "urn:li:activity:7424761688761069570",
        ]
        assert [p["text"] for p in result["posts"]] == [
            "Ada writes about engines",
            "Grace on compilers",
        ]

    async def test_a_nested_post_does_not_dilute_the_outer_posts_urn(self, dom_page):
        result = await snapshot(
            dom_page,
            """
            <article data-urn="urn:li:activity:7214916299838103554">
              <p>Outer post</p>
              <article data-urn="urn:li:activity:1111111111111111111">
                <p>Nested card</p>
              </article>
            </article>
            """,
        )

        # One post is emitted for the outer boundary, named by its own URN:
        # the nested card's URN belongs to the embedded post.
        assert len(result["posts"]) == 1
        assert result["posts"][0]["urn"] == "urn:li:activity:7214916299838103554"

    async def test_an_outer_post_never_borrows_a_nested_posts_urn(self, dom_page):
        result = await snapshot(
            dom_page,
            """
            <article>
              <p>Outer commentary about another post</p>
              <article data-urn="urn:li:activity:7000000000000000001">
                <p>Quoted inner content</p>
              </article>
            </article>
            """,
        )

        assert len(result["posts"]) == 1
        assert result["posts"][0]["urn"] is None

    async def test_a_urn_on_a_wrapper_inside_the_article_names_it(self, dom_page):
        result = await snapshot(
            dom_page,
            """
            <article>
              <div data-id="urn:li:activity:7214916299838103554">
                <p>A post keyed one level down</p>
              </div>
            </article>
            """,
        )

        assert result["posts"][0]["urn"] == "urn:li:activity:7214916299838103554"

    async def test_two_post_urns_of_its_own_name_no_post(self, dom_page):
        result = await snapshot(
            dom_page,
            """
            <div data-id="urn:li:activity:7214916299838103554">
              <span data-urn="urn:li:activity:9999999999999999999">x</span>
            </div>
            """,
        )

        assert result["posts"][0]["urn"] is None


class TestBoundaryAnchorsAgainstRealDom:
    async def test_a_lone_post_link_does_not_name_the_post(self, dom_page):
        # The only post link in a card can cite someone else's post, so a
        # link alone never names the boundary.
        result = await snapshot(
            dom_page,
            """
            <article>
              <p>Outer post criticizing a different post</p>
              <a href="https://www.linkedin.com/posts/quoted_topic-ugcPost-7000000000000000001-xyz">
                A link to someone else's post
              </a>
            </article>
            """,
        )

        assert result["posts"][0]["urn"] is None

    async def test_non_post_urns_do_not_dilute_the_identity(self, dom_page):
        # Comment and profile URNs ride inside a card without being the
        # post's identity; only post kinds count.
        result = await snapshot(
            dom_page,
            """
            <article data-urn="urn:li:activity:7214916299838103554">
              <p>Post with reactions</p>
              <span data-urn="urn:li:fsd_profile:ACoAAABCD1234">Ada</span>
              <span data-urn="urn:li:comment:(ugcPost:1,2)">reply</span>
            </article>
            """,
        )

        assert result["posts"][0]["urn"] == ("urn:li:activity:7214916299838103554")

    async def test_data_id_names_a_post_the_same_as_data_urn(self, dom_page):
        result = await snapshot(
            dom_page,
            """
            <div data-id="urn:li:activity:7214916299838103554">
              <p>A card keyed by data-id</p>
            </div>
            """,
        )

        assert result["posts"][0]["urn"] == ("urn:li:activity:7214916299838103554")

    async def test_a_urn_with_a_link_to_another_post_keeps_its_own_urn(self, dom_page):
        result = await snapshot(
            dom_page,
            """
            <article data-urn="urn:li:activity:111">
              <p>A post linking another one</p>
              <a href="https://www.linkedin.com/feed/update/urn:li:activity:222/">
                the other post
              </a>
            </article>
            """,
        )

        assert result["posts"][0]["urn"] == "urn:li:activity:111"


@pytest.mark.parametrize("split", [False, True], ids=["single-button", "split-label"])
async def test_feed_sort_detects_and_clicks_the_visible_control(dom_page, split):
    prefix = "<span>Sort by:</span>" if split else ""
    label = "Top" if split else "Sort by: Top"
    await dom_page.set_content(f"""
        <html lang="en-GB"><body><main>
            <div>{prefix}<button id="sort-trigger">{label}</button>
                <div id="sort-menu" role="menu" hidden>
                    <button role="menuitem">Top</button>
                    <button role="menuitem" id="recent-choice">Recent</button>
                </div>
            </div>
            <button hidden>Sort by: Recent</button>
            <button id="unrelated">Recent</button>
        </main>
        <script>
            const trigger = document.getElementById('sort-trigger');
            const menu = document.getElementById('sort-menu');
            trigger.onclick = () => {{ setTimeout(() => {{ menu.hidden = false; }}, 50); }};
            document.getElementById('recent-choice').onclick = () => {{
                menu.hidden = true;
                trigger.innerText = {('"Recent"' if split else '"Sort by: Recent"')};
            }};
            document.getElementById('unrelated').onclick = () => {{
                trigger.innerText = 'Unrelated button clicked';
            }};
        </script></body></html>
    """)

    assert await dom_page.evaluate(_FEED_SORT_JS, "read") == "top"
    selection = await dom_page.evaluate(_FEED_SORT_JS, "recent")
    assert selection["clickedAt"] > 0
    assert await dom_page.evaluate(_FEED_SORT_JS, "read") == "recent"


async def test_feed_sort_click_timestamp_separates_browser_requests(dom_page):
    await dom_page.route(
        BASE_URL,
        lambda route: route.fulfill(
            content_type="text/html",
            body="""<html lang="en"><body><main>
                <button onclick="fetch('before'); setTimeout(() => menu.hidden = false, 50)">
                    Sort by: Top
                </button>
                <div id="menu" role="menu" hidden>
                    <button onclick="fetch('after')">Recent</button>
                </div>
            </main></body></html>""",
        ),
    )
    await dom_page.route("**/feed/before", lambda route: route.fulfill(body="before"))
    await dom_page.route("**/feed/after", lambda route: route.fulfill(body="after"))
    await dom_page.goto(BASE_URL)

    async with (
        dom_page.expect_response("**/feed/before") as before,
        dom_page.expect_response("**/feed/after") as after,
    ):
        selection = await dom_page.evaluate(_FEED_SORT_JS, "recent")

    assert (
        (await before.value).request.timing["startTime"]
        < selection["clickedAt"]
        < (await after.value).request.timing["startTime"]
    )


async def test_feed_sort_missing_choice_closes_menu_without_clicking_unrelated_recent(
    dom_page,
):
    await dom_page.set_content("""
        <html lang="en"><body><main>
            <button id="sort-trigger" aria-controls="sort-menu">Sort by: Top</button>
            <ul><li><button id="unrelated">Recent</button></li></ul>
        </main>
        <div id="sort-menu" role="menu" hidden><button role="menuitem">Top</button></div>
        <script>
            const trigger = document.getElementById('sort-trigger');
            const menu = document.getElementById('sort-menu');
            trigger.onclick = () => { menu.hidden = !menu.hidden; };
            document.getElementById('unrelated').onclick = event => { event.target.remove(); };
        </script></body></html>
    """)

    assert not await dom_page.evaluate(_FEED_SORT_JS, "recent")
    assert await dom_page.locator("#sort-menu").is_hidden()
    assert await dom_page.locator("#unrelated").is_visible()
    assert await dom_page.evaluate(_FEED_SORT_JS, "read") == "top"


@pytest.mark.parametrize(
    ("lang", "markup"),
    [
        ("fr", "<button>Sort by: Top</button>"),
        ("", "<button>Sort by: Top</button>"),
        ("en", "<p>Sort by: Top</p><button>Top</button><button>Recent</button>"),
        ("en", "<button>Sort by: Top</button><button>Sort by: Recent</button>"),
    ],
    ids=["non-English", "undeclared-language", "missing-control", "ambiguous-control"],
)
async def test_feed_sort_rejects_unidentified_controls(dom_page, lang, markup):
    await dom_page.set_content(
        f'<html lang="{lang}"><body><main>{markup}</main></body></html>'
    )

    assert await dom_page.evaluate(_FEED_SORT_JS, "read") == "unknown"
    assert not await dom_page.evaluate(_FEED_SORT_JS, "recent")
