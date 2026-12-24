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

from linkedin_mcp_server.linkedin.feed import FEED_POST_BOUNDARIES_JS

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


async def test_structured_card_owns_author_urn_links_and_reshare(dom_page):
    from linkedin_mcp_server.linkedin.post_cards import (
        POST_CARDS_JS,
        PostCardAccumulator,
    )

    await snapshot(
        dom_page,
        """
        <article componentkey="update-card-focus7Tt7_KXF9-05j2P_CAbFJ9CI2qxl0cRQkaFeedType_MAIN">
          <p><a href="/in/grace/">Grace Hopper</a> likes this</p>
          <header>
            <a href="/in/ada/">Ada Lovelace</a>
            <p>Mathematician</p>
            <time datetime="2024-07-05T09:01:32Z">3d</time>
          </header>
          <div data-id="urn:li:activity:7214916299838103554">
            Engines never tire.
            <a href="https://example.org/notes">Notes</a>
          </div>
          <button>See more</button>
          <article data-urn="urn:li:ugcPost:7424761688761069570">
            <a href="/in/compiler/">Compiler author</a>
            <p>A note on compilers</p>
          </article>
        </article>
        """,
    )
    raw = await dom_page.evaluate(POST_CARDS_JS)
    assert raw[0]["card_keys"] == ["7Tt7_KXF9-05j2P_CAbFJ9CI2qxl0cRQka"]
    cards = PostCardAccumulator()
    cards.add_snapshot(raw)
    (post,) = cards.finalize()
    assert (post["author_name"], post["author_headline"]) == (
        "Ada Lovelace",
        "Mathematician",
    )
    assert post["author_url"] == "/in/ada/"
    assert post["relative_time"] == "3d"
    assert post["is_truncated"] is True
    assert post["canonical_urn"] == "urn:li:activity:7214916299838103554"
    reshared = post["reshared_post"]
    assert reshared is not None
    assert reshared["canonical_urn"] == "urn:li:ugcPost:7424761688761069570"
    assert "A note on compilers" not in post["text"]


async def test_composer_and_reactor_do_not_become_posts_or_authors(dom_page):
    from linkedin_mcp_server.linkedin.post_cards import POST_CARDS_JS

    await snapshot(
        dom_page,
        """
        <div role="listitem">
          <a href="/in/grace/">Grace Hopper</a>
          <button>Start a post</button>
          <div role="textbox" contenteditable="true"></div>
        </div>
        <article>
          <div><a href="/in/grace/">Grace Hopper</a> reposted this</div>
          <div><a href="/in/ada/">Ada Lovelace</a></div>
          <time>3d</time>
          <p>Engines never tire.</p>
        </article>
        """,
    )
    (post,) = await dom_page.evaluate(POST_CARDS_JS)
    assert post["author_url"] == "/in/ada/"
    assert post["text"] == "Engines never tire."


async def test_foreign_locale_uses_structured_time_and_actor(dom_page):
    from linkedin_mcp_server.linkedin.post_cards import POST_CARDS_JS

    await snapshot(
        dom_page,
        """
        <article data-urn="urn:li:activity:7214916299838103554">
          <header>
            <a href="/in/ada/">Ada Lovelace</a>
            <time datetime="2024-07-05T09:01:32Z">3 j</time>
          </header>
          <p>Un article sur les moteurs.</p>
          <button>See more</button>
        </article>
        """,
    )
    await dom_page.evaluate("document.documentElement.lang = 'fr-FR'")
    (post,) = await dom_page.evaluate(POST_CARDS_JS)
    assert post["author_url"] == "/in/ada/"
    assert post["dom_time"] == "2024-07-05T09:01:32Z"
    assert post["relative_time"] is None
    assert post["is_truncated"] is False


async def test_structured_snapshots_keep_cards_removed_from_the_dom(dom_page):
    from linkedin_mcp_server.linkedin.post_cards import (
        POST_CARDS_JS,
        PostCardAccumulator,
    )

    await snapshot(
        dom_page,
        '<article data-id="urn:li:activity:7214916299838103554">First post</article>',
    )
    cards = PostCardAccumulator()
    cards.add_snapshot(await dom_page.evaluate(POST_CARDS_JS))
    await dom_page.locator("main").evaluate(
        """root => {
            root.firstElementChild.remove();
            const next = document.createElement('article');
            next.dataset.id = 'urn:li:ugcPost:7424761688761069570';
            next.textContent = 'Second post';
            root.append(next);
        }"""
    )
    cards.add_snapshot(await dom_page.evaluate(POST_CARDS_JS))
    assert [post["text"] for post in cards.finalize()] == ["First post", "Second post"]


async def test_comment_tools_prefix_resolves_card_and_isolates_nested_reshare(dom_page):
    from linkedin_mcp_server.linkedin.post_cards import (
        POST_CARDS_JS,
        PostCardAccumulator,
    )

    await snapshot(
        dom_page,
        """
        <div role="listitem" componentkey="update-card-focusHKBcIKA-6cvFPjkoQKokJv3q0hxRLm69lX7wfAS6RhMFeedType_MAIN">
          <header>
            <a href="/in/grinich/">Michael Grinich</a>
            <p>Founder, WorkOS</p>
          </header>
          <p>WorkOS is expanding!</p>
          <div componentkey="EgsIgMDGnMeNpKnRAQ-replaceableCommentToolsHKBcIKA-6cvFPjkoQKokJv3q0hxRLm69lX7wfAS6RhMFeedType_MAIN"></div>
        </div>
        <article>
          <header>
            <a href="/in/ada/">Ada Lovelace</a>
          </header>
          <p>Sharing this note.</p>
          <div componentkey="CgsIgMDFoMmkianRAQ-replaceableCommentToolsOuterKeyFeedType_MAIN"></div>
          <article>
            <p>Original company update</p>
            <div componentkey="CgsIgMDU0LH4u6fRAQ-replaceableCommentToolsOtherKeyFeedType_MAIN"></div>
          </article>
        </article>
        """,
    )
    cards = PostCardAccumulator()
    cards.add_snapshot(await dom_page.evaluate(POST_CARDS_JS))
    sdui_card, reshare_card = cards.finalize()
    assert sdui_card["identity_status"] == "verified"
    assert sdui_card["canonical_urn"] == "urn:li:ugcPost:7541638448743501824"
    assert sdui_card["permalink"] == "/feed/update/urn:li:ugcPost:7541638448743501824/"
    assert reshare_card["identity_status"] == "verified"
    assert reshare_card["canonical_urn"] == "urn:li:activity:7541579470525214720"
    assert reshare_card["reshared_post"] is not None
    assert (
        reshare_card["reshared_post"]["canonical_urn"]
        == "urn:li:activity:7541127911672811520"
    )
