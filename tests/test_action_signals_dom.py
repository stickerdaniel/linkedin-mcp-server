# tests/test_action_signals_dom.py
"""Browser-DOM tests for the locale independence of the action-area reads.

The unit suite mocks ``page.evaluate``, so the programs in
``linkedin/connection_actions.py`` never execute there. These tests run the
real ones against synthetic HTML in headless chromium.

Every fixture is built from one set of templates, three sets of words and
one set whose ARIA values are empty: English, German, opaque tokens carrying
no verb, and present-but-empty attributes. The structure is identical across
all four, and each case
asserts the *same* answer for all of them in one assertion that names the
locales. A decision that differs between two of them is a decision that read
a word, which the AGENTS.md LinkedIn Page Rules forbid; the opaque set is the
control, because a label with no verb in it cannot be matched by one.

Skipped automatically when chromium is not installed; run locally after
``uv run patchright install chromium --no-shell``. CI installs it, so these
run there, but a skip is still the right answer for a missing browser here:
this file checks extraction JS rather than the browser, and
``test_browser_identity.py`` is the one that has to fail instead.

Fixture structure mirrors the live DOM dumps of two incoming-request
profiles (2026-06-11): three buttons sharing one parent, Accept and Ignore
carrying aria-label, More carrying aria-expanded without aria-label, plus
sidebar cards with labeled compose anchors and other-user invite anchors.
Every control row sits in a container of its own inside its section, the way
LinkedIn renders them, so the walk that fingerprints the row actually
reaches the guards: a row that *is* the scope stops the walk before any of
them, which is a pass for the wrong reason.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any, cast
from unittest.mock import AsyncMock, patch

import pytest
from patchright.async_api import Page, async_playwright

from linkedin_mcp_server.core.exceptions import OffLinkedInLandingError
from linkedin_mcp_server.linkedin.connection import (
    ConnectionState,
    detect_connection_state,
)
from linkedin_mcp_server.linkedin.connection_actions import (
    ACTION_SIGNALS_JS,
    CLICK_INCOMING_ACCEPT_JS,
    INVITATION_PENDING_JS,
    OPEN_MORE_BUTTON_JS,
    ConnectionActions,
)
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession

#: CI uses ``--dist loadgroup``. Keep every test that launches Chromium on one
#: worker so browser startups cannot compete with the DOM cases' wall-clock
#: timers.
#: Without that distribution mode the group mark is inert.
pytestmark = [
    pytest.mark.browser_dom,
    pytest.mark.xdist_group("browser_runtime"),
]

USER = "testuser"


@dataclass(frozen=True, slots=True)
class Labels:
    """Every visible string and aria-label value one locale contributes.

    Only these values change between the four fixture sets, so nothing else
    can explain a decision that changes with them.
    """

    locale: str
    accept: str
    ignore: str
    more: str
    message: str
    connect: str
    follow: str
    pending: str
    edit: str
    play: str
    mute: str
    captions: str
    fullscreen: str
    settings: str
    show_all: str
    like: str
    comment: str


ENGLISH = Labels(
    locale="en",
    accept="Accept Eric Langlouis' invitation to connect",
    ignore="Ignore Eric Langlouis' invitation",
    more="More",
    message="Message Julien",
    connect="Invite Rahul to connect",
    follow="Follow Verena",
    pending="Pending, click to withdraw the invitation sent to Florian",
    edit="Edit intro",
    play="Play",
    mute="Mute",
    captions="Captions",
    fullscreen="Full screen",
    settings="Settings",
    show_all="Show all",
    like="Like",
    comment="Comment",
)

GERMAN = Labels(
    locale="de",
    accept="Kontaktanfrage von Eric Langlouis annehmen",
    ignore="Kontaktanfrage von Eric Langlouis ignorieren",
    more="Mehr",
    message="Nachricht an Julien senden",
    connect="Rahul als Kontakt einladen",
    follow="Verena folgen",
    pending="Ausstehend, klicken zum Zurückziehen",
    edit="Intro bearbeiten",
    play="Abspielen",
    mute="Stummschalten",
    captions="Untertitel",
    fullscreen="Vollbild",
    settings="Einstellungen",
    show_all="Mehr anzeigen",
    like="Gefällt mir",
    comment="Kommentieren",
)

# No verb anywhere, in any language: these labels are identifiers. Whatever
# still classifies correctly here is reading structure, and this set is the
# one a locale table could not rescue.
OPAQUE = Labels(
    locale="opaque",
    accept="a7f3c1",
    ignore="b2e9d4",
    more="c8a0b5",
    message="d1f6e2",
    connect="e4b7a9",
    follow="f0c3d8",
    pending="a9e2f7",
    edit="b5d8c0",
    play="c2f4a6",
    mute="d7b1e3",
    captions="e9a5b8",
    fullscreen="f3c7d1",
    settings="a0b4e6",
    show_all="b8f2c9",
    like="c6d0a3",
    comment="d4e8b7",
)

# Attribute presence and attribute truthiness are different contracts. This
# set keeps every aria-label attribute in the markup while making its value
# empty, so `hasAttribute` survives and `getAttribute(...)` truthiness does not.
EMPTY_ARIA = Labels(
    locale="empty-aria",
    accept="",
    ignore="",
    more="",
    message="",
    connect="",
    follow="",
    pending="",
    edit="",
    play="",
    mute="",
    captions="",
    fullscreen="",
    settings="",
    show_all="",
    like="",
    comment="",
)

LOCALES = (ENGLISH, GERMAN, OPAQUE, EMPTY_ARIA)

Build = Callable[[Labels], str]


# Each builder returns one full <section>. The top card is always the first
# section of <main>; the incoming fingerprint is scoped there, so sidebar and
# feed widgets live in later sections and must never match.


def incoming_action_row(labels: Labels) -> str:
    return f"""
  <div class="actions">
    <button type="button" aria-label="{labels.accept}"
      onclick="document.body.setAttribute('data-clicked','first-labeled')"
      >{labels.accept}</button>
    <button type="button" aria-label="{labels.ignore}"
      onclick="document.body.setAttribute('data-clicked','second-labeled')"
      >{labels.ignore}</button>
    <button type="button" aria-expanded="false">{labels.more}</button>
  </div>
"""


def incoming_top_card(labels: Labels) -> str:
    return f"""
<section class="topcard">
  <h1>Eric Langlouis</h1>
  {incoming_action_row(labels)}
</section>
"""


def video_player_bar(labels: Labels) -> str:
    """Every control carries aria-label here, the settings one included."""
    return f"""
  <div class="player">
    <button type="button" aria-label="{labels.play}">&#9654;</button>
    <button type="button" aria-label="{labels.mute}">&#128264;</button>
    <button type="button" aria-label="{labels.captions}">CC</button>
    <button type="button" aria-label="{labels.fullscreen}">&#9727;</button>
    <button type="button" aria-expanded="false"
      aria-label="{labels.settings}">&#9881;</button>
  </div>
"""


def incoming_top_card_with_cover(labels: Labels) -> str:
    """Cover-video profile: the player's expander precedes the action row."""
    return f"""
<section class="topcard">
  <h1>Eric Langlouis</h1>
  {video_player_bar(labels)}
  {incoming_action_row(labels)}
</section>
"""


def sidebar_section(labels: Labels) -> str:
    """Mutual-connection cards: labeled compose and *other-user* invite anchors."""
    return f"""
<section class="sidebar">
  <div class="card">
    <a href="https://www.linkedin.com/in/julien-f/">Julien</a>
    <a href="/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3AAAA"
      aria-label="{labels.message}">{labels.message}</a>
  </div>
  <div class="card">
    <a href="https://www.linkedin.com/in/rahul-g/">Rahul</a>
    <a href="/preload/custom-invite/?vanityName=rahul-g"
      aria-label="{labels.connect}">{labels.connect}</a>
  </div>
  <button type="button">{labels.show_all}</button>
</section>
"""


def unrelated_matching_widget(labels: Labels) -> str:
    """A later-section widget with the exact incoming-row shape."""
    return f"""
<section class="feed">
  <div class="actions">
    <button type="button" aria-label="{labels.like}">A</button>
    <button type="button" aria-label="{labels.comment}">B</button>
    <button type="button" aria-expanded="false">{labels.more}</button>
  </div>
</section>
"""


def connected_top_card(labels: Labels) -> str:
    """1st degree: a compose anchor carrying only aria-disabled, and More."""
    return f"""
<section class="topcard">
  <h1>Fadi Al Eliwi</h1>
  <div class="actions">
    <a href="/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3ABBB"
      aria-disabled="false">{labels.message}</a>
    <button type="button" aria-expanded="false">{labels.more}</button>
  </div>
</section>
"""


def follow_only_top_card(labels: Labels) -> str:
    """Creator-mode profile: a labeled primary button, no invite anchor."""
    return f"""
<section class="topcard">
  <h1>Verena</h1>
  <div class="actions">
    <button type="button" aria-label="{labels.follow}"
      onclick="document.body.setAttribute('data-clicked','primary-labeled')"
      >{labels.follow}</button>
    <a href="/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3ACCC"
      >{labels.message}</a>
    <button type="button" aria-expanded="false"
      onclick="document.body.setAttribute('data-clicked','expander')"
      >{labels.more}</button>
  </div>
</section>
"""


def pending_top_card(labels: Labels) -> str:
    """Awaiting response: the Pending control is a labeled <a>, not a button."""
    return f"""
<section class="topcard">
  <h1>Florian</h1>
  <div class="actions">
    <a href="/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3ADDD"
      >{labels.message}</a>
    <a href="https://www.linkedin.com/in/{USER}/"
      aria-label="{labels.pending}">{labels.pending}</a>
    <button type="button" aria-expanded="false">{labels.more}</button>
  </div>
</section>
"""


def connectable_top_card(labels: Labels) -> str:
    """The vanityName invite anchor for *this* user, which is the write gate."""
    return f"""
<section class="topcard">
  <h1>Jane</h1>
  <div class="actions">
    <a href="/preload/custom-invite/?vanityName={USER}"
      aria-label="{labels.connect}">{labels.connect}</a>
    <a href="/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3AEEE"
      >{labels.message}</a>
    <button type="button" aria-expanded="false">{labels.more}</button>
  </div>
</section>
"""


def self_top_card(labels: Labels) -> str:
    """Own profile: the edit-intro URL, and no compose action at all."""
    return f"""
<section class="topcard">
  <h1>Daniel</h1>
  <div class="actions">
    <a href="/in/{USER}/edit/intro/" aria-label="{labels.edit}">{labels.edit}</a>
    <button type="button" aria-expanded="false">{labels.more}</button>
  </div>
</section>
"""


def restricted_top_card(labels: Labels) -> str:
    """Out-of-network profile: nothing but the More menu to act on."""
    return f"""
<section class="topcard">
  <h1>Unknown</h1>
  <div class="actions">
    <button type="button" aria-expanded="false">{labels.more}</button>
  </div>
</section>
"""


def expander_first_bar(labels: Labels) -> str:
    """DOM-order guard: the expander leads, so this is not an action row."""
    return f"""
<section class="hostile">
  <div class="bar">
    <button type="button" aria-expanded="false">{labels.settings}</button>
    <button type="button" aria-label="{labels.like}">A</button>
    <button type="button" aria-label="{labels.comment}">B</button>
  </div>
</section>
"""


def extra_button_row(labels: Labels) -> str:
    """Count guard: a fourth button, unlabeled, after the expander."""
    return f"""
<section class="hostile">
  <div class="bar">
    <button type="button" aria-label="{labels.like}">A</button>
    <button type="button" aria-label="{labels.comment}">B</button>
    <button type="button" aria-expanded="false">{labels.more}</button>
    <button type="button">{labels.show_all}</button>
  </div>
</section>
"""


def _page_html(*sections: str) -> str:
    return f"<html><body><main>{''.join(sections)}</main></body></html>"


def _both(first: Build, second: Build) -> Build:
    """One page carrying two of the sections above, in that order."""
    return lambda labels: first(labels) + second(labels)


@pytest.fixture
async def dom_page():
    """Real chromium page, or skip when no browser is installed.

    Only launch/setup is guarded by the skip — the ``yield`` is outside it
    so an assertion failure or JS error in a test body is never swallowed
    into a skip.

    ``channel="chromium"`` names the browser this project installs. Without
    it Playwright picks the *binary* from the ``headless`` flag alone and
    asks for ``chromium-headless-shell``, which nothing here installs since
    the setup moved to ``--no-shell``: the launch would fail and every case
    in this file would skip itself, silently, wherever the real browser is.
    """
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(channel="chromium", headless=True)
            page = await browser.new_page()
        except Exception as exc:  # browser binary missing
            pytest.skip(f"chromium unavailable: {exc}")
        try:
            # On a LinkedIn address, because the reads refuse any other
            # page, and `set_content` keeps the address it replaces.
            await page.route(
                "https://www.linkedin.com/**",
                lambda route: route.fulfill(content_type="text/html", body=""),
            )
            await page.goto("https://www.linkedin.com/in/testuser/")
            yield page
        finally:
            await browser.close()


def _actions(page) -> ConnectionActions:
    """The owner wired the way the facade does, over a real browser page.

    The main-profile read is never reached: every case here stops at the
    signal read, so the borrow is a callable that refuses to be called.
    """

    async def unreachable(_username: str) -> dict[str, Any]:
        raise AssertionError("the DOM cases never read a profile")

    session = PageSession(cast(Page, page))
    return ConnectionActions(session, PageNavigator(session), unreachable)


async def _signals(page, html: str) -> dict:
    await page.set_content(_page_html(html))
    return await page.evaluate(ACTION_SIGNALS_JS, USER)


async def _fingerprint(page, html: str) -> bool:
    return bool((await _signals(page, html))["hasIncomingActionRow"])


async def _state(page, html: str) -> ConnectionState:
    """Drive the production probe and classifier over one rendered page."""
    await page.set_content(_page_html(html))
    signals = await _actions(page)._read_action_signals(USER)
    return detect_connection_state(signals)


async def _click(page, html: str, program: str) -> tuple[bool, str | None]:
    """Run one click program: what it reported, and what it actually hit.

    Patchright evaluates in an isolated world, so page-world variables are
    invisible there, but the DOM is shared — the inline onclick records the
    click as a body attribute.
    """
    await page.set_content(_page_html(html))
    clicked = bool(await page.evaluate(program))
    recorded = await page.evaluate("document.body.getAttribute('data-clicked')")
    return (clicked, recorded)


async def _in_every_locale(
    page,
    build: Build,
    expected: Any,
    read: Callable[[Any, str], Awaitable[Any]],
) -> None:
    """Assert one answer for the same structure in all four label sets.

    The assertion carries the whole mapping rather than one locale at a
    time, so a divergence names the locale that diverged instead of failing
    on whichever case ran first.
    """
    answers = {labels.locale: await read(page, build(labels)) for labels in LOCALES}
    assert answers == {labels.locale: expected for labels in LOCALES}


STATE_CASES: tuple[tuple[str, Build, ConnectionState], ...] = (
    ("self_profile", self_top_card, "self_profile"),
    ("connectable", connectable_top_card, "connectable"),
    (
        "incoming_request",
        _both(incoming_top_card, sidebar_section),
        "incoming_request",
    ),
    ("pending", pending_top_card, "pending"),
    ("already_connected", connected_top_card, "already_connected"),
    ("follow_only", follow_only_top_card, "follow_only"),
    ("unavailable", restricted_top_card, "unavailable"),
)

FINGERPRINT_CASES: tuple[tuple[str, Build, bool], ...] = (
    ("incoming-next-to-sidebar-cards", _both(incoming_top_card, sidebar_section), True),
    ("cover-video-expander-first-in-card", incoming_top_card_with_cover, True),
    ("video-player-bar", _both(connected_top_card, video_player_bar), False),
    ("expander-first-order-guard", expander_first_bar, False),
    (
        "matching-widget-outside-top-card",
        _both(connected_top_card, unrelated_matching_widget),
        False,
    ),
    ("extra-unlabeled-button", extra_button_row, False),
    ("follow-only-row", follow_only_top_card, False),
    ("pending-row", pending_top_card, False),
    ("connected-row", _both(connected_top_card, sidebar_section), False),
)


class TestConnectionStateIsStructural:
    """Every state the classifier can reach, decided in all four label sets.

    Each case runs the real probe and the real classifier, so it covers the
    whole path from rendered markup to the decision the write gate reads.
    """

    @pytest.mark.parametrize(
        ("build", "expected"),
        [case[1:] for case in STATE_CASES],
        ids=[case[0] for case in STATE_CASES],
    )
    async def test_state_is_the_same_in_every_locale(self, dom_page, build, expected):
        await _in_every_locale(dom_page, build, expected, _state)

    async def test_labeled_message_link_is_not_a_pending_invitation(self, dom_page):
        def labeled_message(labels: Labels) -> str:
            return follow_only_top_card(labels).replace(
                f">{labels.message}</a>",
                f'aria-label="{labels.message}">{labels.message}</a>',
            )

        await _in_every_locale(dom_page, labeled_message, "follow_only", _state)

    @pytest.mark.parametrize(
        ("target", "disabled", "expected"),
        [
            (USER, "false", "connectable"),
            (USER, "true", "follow_only"),
            ("someone-else", "false", "already_connected"),
        ],
    )
    async def test_profile_connect_link(self, dom_page, target, disabled, expected):
        def modern_connect(labels: Labels) -> str:
            return f"""
<section>
  <div>
    <a href="/in/{target}/" aria-label="{labels.connect}" aria-disabled="{disabled}"
       componentkey="ConnectButtonstate:invitation:urn:li:member:123_connect">
      {labels.connect}
    </a>
    <a href="/messaging/compose/" aria-disabled="false">{labels.message}</a>
    <button aria-expanded="false" aria-label="{labels.more}">{labels.more}</button>
  </div>
</section>
"""

        await _in_every_locale(dom_page, modern_connect, expected, _state)

    async def test_connected_top_card_with_labeled_more_button(self, dom_page):
        # Live 2026-12-20: 1st-degree top cards render Message plus a More
        # button carrying both aria-expanded and aria-label. More is not a
        # primary action button, so the profile must stay already_connected.
        def labeled_more_connected(labels: Labels) -> str:
            return connected_top_card(labels).replace(
                '<button type="button" aria-expanded="false">',
                f'<button type="button" aria-expanded="false" aria-label="{labels.more}">',
            )

        await _in_every_locale(
            dom_page, labeled_more_connected, "already_connected", _state
        )

    @pytest.mark.parametrize(
        ("href", "componentkey", "expected"),
        [
            (
                f"/in/{USER}/",
                "ConnectButtonstate:invitation:urn:li:member:123_pending",
                "pending",
            ),
            # Live 2026-12-20: top-card Pending links use the bare origin too.
            (
                "/",
                "ConnectButtonstate:invitation:urn:li:member:123_pending",
                "pending",
            ),
            # Non-pending bare-origin links (for example Manage notifications)
            # must not classify as pending.
            ("/", "7281a867-ac31-49e3-9831-058e9565d4a7", "already_connected"),
            (
                "/in/someone-else/",
                "ConnectButtonstate:invitation:urn:li:member:123_pending",
                "already_connected",
            ),
            (
                "/feed/",
                "ConnectButtonstate:invitation:urn:li:member:123_pending",
                "already_connected",
            ),
        ],
    )
    async def test_bare_origin_pending_link(
        self, dom_page, href, componentkey, expected
    ):
        def modern_pending(labels: Labels) -> str:
            return f"""
<section class="topcard">
  <div>
    <a href="/messaging/compose/" aria-disabled="false">{labels.message}</a>
    <a href="{href}" aria-label="{labels.pending}" aria-disabled="false"
       componentkey="{componentkey}">
      {labels.pending}
    </a>
    <button aria-expanded="false" aria-label="{labels.more}">{labels.more}</button>
  </div>
</section>
"""

        await _in_every_locale(dom_page, modern_pending, expected, _state)

    async def test_hidden_action_root_controls_are_ignored(self, dom_page):
        def hidden_connect_top_card(labels: Labels) -> str:
            return f"""
<section class="topcard">
  <div>
    <a href="/in/{USER}/" aria-label="{labels.connect}" aria-disabled="false"
       style="display: none"
       componentkey="ConnectButtonstate:invitation:urn:li:member:123_connect">
      {labels.connect}
    </a>
    <a href="/messaging/compose/" aria-disabled="false">{labels.message}</a>
    <button aria-expanded="false" aria-label="{labels.more}">{labels.more}</button>
  </div>
</section>
"""

        def hidden_profile_pending_top_card(labels: Labels) -> str:
            return f"""
<section class="topcard">
  <div>
    <a href="/in/{USER}/" aria-label="{labels.pending}" style="opacity: 0">
      {labels.pending}
    </a>
    <a href="/messaging/compose/" aria-disabled="false">{labels.message}</a>
    <button aria-expanded="false" aria-label="{labels.more}">{labels.more}</button>
  </div>
</section>
"""

        await _in_every_locale(
            dom_page, hidden_connect_top_card, "already_connected", _state
        )
        await _in_every_locale(
            dom_page, hidden_profile_pending_top_card, "already_connected", _state
        )

    async def test_legacy_custom_invite_requires_exact_visible_target(self, dom_page):
        for bad_anchor in (
            f'<a href="/preload/custom-invite/?vanityName={USER}-other">Connect</a>',
            f'<a href="/preload/custom-invite/?vanityName={USER}" style="display: none">Connect</a>',
            f'<a href="/preload/custom-invite/?vanityName={USER}" aria-disabled="true">Connect</a>',
        ):
            html = (
                f'<section class="topcard"><div>{bad_anchor}'
                '<a href="/messaging/compose/">Message</a>'
                '<button aria-expanded="false" aria-label="More">More</button>'
                "</div></section>"
            )
            assert await _state(dom_page, html) != "connectable", bad_anchor

    async def test_pending_top_card_without_a_message_link(self, dom_page):
        def pending_follow_top_card(labels: Labels) -> str:
            return f"""
<section class="topcard">
  <p>Mutual: <a href="/in/unrelated-mutual/">Someone</a></p>
  <div>
    <a href="/" aria-label="{labels.pending}" aria-disabled="false"
       componentkey="ConnectButtonstate:invitation:urn:li:member:123_pending">
      {labels.pending}
    </a>
    <button type="button" aria-label="{labels.follow}">{labels.follow}</button>
    <button type="button" aria-expanded="false" aria-label="{labels.more}">{labels.more}</button>
  </div>
</section>
{sidebar_section(labels)}
"""

        await _in_every_locale(dom_page, pending_follow_top_card, "pending", _state)

    async def test_pending_fallback_skips_hidden_or_invalid_first_link(self, dom_page):
        def duplicate_pending_top_card(labels: Labels) -> str:
            return f"""
<section class="topcard">
  <div style="display: none">
    <a href="/" aria-label="{labels.pending}" aria-disabled="false"
       componentkey="ConnectButtonstate:invitation:urn:li:member:123_pending">
      {labels.pending}
    </a>
    <button type="button" aria-expanded="false" aria-label="{labels.more}">{labels.more}</button>
  </div>
  <div>
    <a href="/feed/" aria-label="{labels.pending}" aria-disabled="false"
       componentkey="ConnectButtonstate:invitation:urn:li:member:999_pending">
      {labels.pending}
    </a>
    <a href="/" aria-label="{labels.pending}" aria-disabled="false"
       componentkey="ConnectButtonstate:invitation:urn:li:member:123_pending">
      {labels.pending}
    </a>
    <button type="button" aria-label="{labels.follow}">{labels.follow}</button>
    <button type="button" aria-expanded="false" aria-label="{labels.more}">{labels.more}</button>
  </div>
</section>
"""

        await _in_every_locale(dom_page, duplicate_pending_top_card, "pending", _state)

    async def test_hidden_pending_link_is_not_pending(self, dom_page):
        def hidden_pending_top_card(labels: Labels) -> str:
            return f"""
<section class="topcard">
  <div>
    <a href="/" aria-label="{labels.pending}" aria-disabled="false"
       style="display: none"
       componentkey="ConnectButtonstate:invitation:urn:li:member:123_pending">
      {labels.pending}
    </a>
    <button type="button" aria-label="{labels.follow}">{labels.follow}</button>
    <button type="button" aria-expanded="false" aria-label="{labels.more}">{labels.more}</button>
  </div>
</section>
"""

        await _in_every_locale(dom_page, hidden_pending_top_card, "unavailable", _state)

    @pytest.mark.parametrize(
        ("row_open", "row_close"),
        [("", ""), ("<div>", "</div>")],
        ids=["flat", "nested-row"],
    )
    async def test_a_bare_origin_pending_for_another_user_is_not_pending(
        self, dom_page, row_open, row_close
    ):
        def other_member_pending_card(labels: Labels) -> str:
            return f"""
<section class="highlights">
  <div class="card">
    <a href="https://www.linkedin.com/in/rahul-g/">Rahul</a>
    {row_open}
    <a href="/" aria-label="{labels.pending}" aria-disabled="false"
       componentkey="ConnectButtonstate:invitation:urn:li:member:456_pending">
      {labels.pending}
    </a>
    <a href="/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3ABBB">{labels.message}</a>
    <button type="button">{labels.show_all}</button>
    {row_close}
  </div>
</section>
"""

        for top_card in (restricted_top_card, follow_only_top_card):
            answers = {
                labels.locale: await _state(
                    dom_page, _both(top_card, other_member_pending_card)(labels)
                )
                for labels in LOCALES
            }
            assert all(state != "pending" for state in answers.values()), answers

        # Also reject a nested other-member card whether or not <main> has <section>.
        nested_in_section = (
            '<section class="topcard">'
            '<div class="card"><a href="https://www.linkedin.com/in/rahul-g/">Rahul</a>'
            '<div><a href="/" aria-label="Pending" componentkey="ConnectButtonstate:invitation:urn:li:member:456_pending">Pending</a>'
            '<button type="button">More</button></div></div></section>'
        )
        nested_without_section = (
            '<div class="wrapper">'
            '<div class="topcard"><button type="button" aria-expanded="false">More</button></div>'
            '<div class="card"><a href="https://www.linkedin.com/in/rahul-g/">Rahul</a>'
            '<div><a href="/" aria-label="Pending" componentkey="ConnectButtonstate:invitation:urn:li:member:456_pending">Pending</a>'
            '<button type="button">More</button></div></div></div>'
        )
        assert await _state(dom_page, nested_in_section) != "pending"
        assert await _state(dom_page, nested_without_section) != "pending"

    @pytest.mark.parametrize(
        (
            "menu_href",
            "other_link",
            "disabled",
            "wrapper_attr",
            "item_attr",
            "expected",
        ),
        [
            # Live 2026-12-20: creator-mode More menu mounts outside <main>
            # with a Connect-keyed anchor instead of /preload/custom-invite/.
            (
                f"https://www.linkedin.com/in/{USER}/",
                f"/in/{USER}/",
                None,
                "",
                "",
                "connectable",
            ),
            ("https://www.linkedin.com/", f"/in/{USER}/", None, "", "", "connectable"),
            # Bare-origin menu item with no target profile link in the menu
            # has no positive association with this member.
            ("https://www.linkedin.com/", "/help/", None, "", "", "follow_only"),
            (
                f"https://www.linkedin.com/in/{USER}/",
                f"/in/{USER}/",
                "true",
                "",
                "",
                "follow_only",
            ),
            (
                "https://www.linkedin.com/in/someone-else/",
                "/in/someone-else/",
                None,
                "",
                "",
                "follow_only",
            ),
            (
                "https://www.linkedin.com/",
                "/in/someone-else/",
                None,
                "",
                "",
                "follow_only",
            ),
            (
                f"https://www.linkedin.com/in/{USER}/",
                f"/in/{USER}/",
                None,
                ' style="display: none"',
                "",
                "follow_only",
            ),
            (
                f"https://www.linkedin.com/in/{USER}/",
                f"/in/{USER}/",
                None,
                ' aria-hidden="true"',
                "",
                "follow_only",
            ),
            # Hidden Connect anchor inside an otherwise visible menu.
            (
                f"https://www.linkedin.com/in/{USER}/",
                f"/in/{USER}/",
                None,
                "",
                ' style="display: none"',
                "follow_only",
            ),
            (
                f"https://www.linkedin.com/in/{USER}/",
                f"/in/{USER}/",
                None,
                "",
                ' style="opacity: 0"',
                "follow_only",
            ),
            (
                f"https://www.linkedin.com/in/{USER}/",
                f"/in/{USER}/",
                None,
                "",
                ' aria-hidden="true"',
                "follow_only",
            ),
        ],
    )
    async def test_portal_more_menu_connect_link(
        self,
        dom_page,
        menu_href,
        other_link,
        disabled,
        wrapper_attr,
        item_attr,
        expected,
    ):
        disabled_attr = f' aria-disabled="{disabled}"' if disabled is not None else ""

        async def _state_with_portal(page, labels: Labels) -> ConnectionState:
            html = f"""<html><body>
<main>{follow_only_top_card(labels)}</main>
<div{wrapper_attr}>
  <div role="menu">
    <a href="{other_link}" role="menuitem">Report</a>
    <a href="{menu_href}" aria-label="{labels.connect}"{disabled_attr}{item_attr}
       role="menuitem"
       componentkey="ConnectButtonstate:invitation:urn:li:member:28374233_connect">
      {labels.connect}
    </a>
  </div>
</div>
</body></html>"""
            await page.set_content(html)
            signals = await _actions(page)._read_action_signals(USER)
            return detect_connection_state(signals)

        answers = {
            labels.locale: await _state_with_portal(dom_page, labels)
            for labels in LOCALES
        }
        assert answers == {labels.locale: expected for labels in LOCALES}

    async def test_more_menu_opener_flow_and_sidebar_write_gate(self, dom_page):
        # 1. Creator-mode profile whose top-card More button mounts a portal
        #    [role="menu"] containing the modern Connect-keyed anchor.
        for labels in LOCALES:
            html = f"""<html><body>
<main>
  <section class="topcard">
    <h1>Creator</h1>
    <div class="actions">
      <button type="button" aria-label="{labels.follow}">{labels.follow}</button>
      <a href="/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3ACCC">{labels.message}</a>
      <button type="button" aria-expanded="false" aria-label="{labels.more}"
        onclick="const m=document.createElement('div');m.setAttribute('role','menu');m.innerHTML='<a href=\\'/in/{USER}/\\' role=\\'menuitem\\'>Report</a><a href=\\'https://www.linkedin.com/in/{USER}/\\' aria-label=\\'{labels.connect}\\' role=\\'menuitem\\' componentkey=\\'ConnectButtonstate:invitation:urn:li:member:28374233_connect\\'>{labels.connect}</a>';document.body.appendChild(m);"
        >{labels.more}</button>
    </div>
  </section>
</main>
</body></html>"""
            await dom_page.set_content(html)
            session = PageSession(cast(Page, dom_page))
            read_profile = AsyncMock(
                return_value={
                    "url": f"https://www.linkedin.com/in/{USER}/",
                    "sections": {"main_profile": "Creator"},
                }
            )
            actions = ConnectionActions(session, PageNavigator(session), read_profile)
            with (
                patch.object(
                    PageNavigator, "_navigate_to_page", new_callable=AsyncMock
                ) as mock_nav,
                patch.object(
                    actions,
                    "_submit_invite_dialog",
                    new_callable=AsyncMock,
                    return_value=(False, False, None),
                ) as mock_submit,
            ):
                await actions.connect_with_person(USER)
            mock_nav.assert_awaited_once()
            mock_submit.assert_awaited_once()

        # 2. Restricted top card + sidebar member card (Follow+Message+More,
        #    Message+More, and sectionless wrapper): opener must never click
        #    outside the target top card, and submission must stay blocked.
        for html in (
            f"""<html><body>
<main>
  {restricted_top_card(ENGLISH)}
  <section class="sidebar">
    <div class="card">
      <a href="/in/other-member/">Other</a>
      <button type="button" aria-label="{ENGLISH.follow}">{ENGLISH.follow}</button>
      <a href="/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3AOTHER">{ENGLISH.message}</a>
      <button type="button" aria-expanded="false" aria-label="{ENGLISH.more}"
        onclick="document.body.setAttribute('data-sidebar-clicked','1')"
        >{ENGLISH.more}</button>
    </div>
  </section>
</main>
</body></html>""",
            f"""<html><body>
<main>
  {restricted_top_card(ENGLISH)}
  <section class="sidebar">
    <div class="card">
      <a href="/in/other-member/">Other</a>
      <a href="/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3AOTHER">{ENGLISH.message}</a>
      <button type="button" aria-expanded="false" aria-label="{ENGLISH.more}"
        onclick="document.body.setAttribute('data-sidebar-clicked','1')"
        >{ENGLISH.more}</button>
    </div>
  </section>
</main>
</body></html>""",
            f"""<html><body>
<main>
  <div class="wrapper">
    <div class="topcard"><button type="button" aria-expanded="false">{ENGLISH.more}</button></div>
    <div class="card">
      <a href="/in/other-member/">Other</a>
      <a href="/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3AOTHER">{ENGLISH.message}</a>
      <button type="button" aria-expanded="false" aria-label="{ENGLISH.more}"
        onclick="document.body.setAttribute('data-sidebar-clicked','1')"
        >{ENGLISH.more}</button>
    </div>
  </div>
</main>
</body></html>""",
        ):
            await dom_page.set_content(html)
            session = PageSession(cast(Page, dom_page))
            read_profile = AsyncMock(
                return_value={
                    "url": f"https://www.linkedin.com/in/{USER}/",
                    "sections": {"main_profile": "Restricted"},
                }
            )
            actions = ConnectionActions(session, PageNavigator(session), read_profile)
            with (
                patch.object(
                    actions,
                    "_invitation_is_pending",
                    new_callable=AsyncMock,
                    return_value=False,
                ),
                patch.object(
                    PageNavigator, "_navigate_to_page", new_callable=AsyncMock
                ) as mock_nav,
                patch.object(
                    actions,
                    "_submit_invite_dialog",
                    new_callable=AsyncMock,
                    return_value=(True, False, None),
                ) as mock_submit,
            ):
                await actions.connect_with_person(USER)
            assert (
                await dom_page.evaluate(
                    "document.body.getAttribute('data-sidebar-clicked')"
                )
                is None
            )
            mock_nav.assert_not_awaited()
            mock_submit.assert_not_awaited()

    @pytest.mark.parametrize(
        ("menu_connect_html", "expect_invite"),
        [
            (
                f'<a href="https://www.linkedin.com/in/{USER}/" aria-label="Connect" '
                'role="menuitem" '
                'componentkey="ConnectButtonstate:invitation:urn:li:member:28374233_connect">'
                "Connect</a>",
                True,
            ),
            (
                f'<a href="/preload/custom-invite/?vanityName={USER}" '
                'role="menuitem">Connect</a>',
                True,
            ),
            ("", False),
        ],
        ids=[
            "modern-connect-in-more",
            "legacy-connect-in-more",
            "first-degree-no-connect",
        ],
    )
    async def test_message_and_labeled_more_row_checks_more_menu(
        self, dom_page, menu_connect_html, expect_invite
    ):
        # A closed top card with only Message and labeled More looks identical
        # for a 1st-degree connection and a 2nd-degree profile whose Connect
        # sits under More. Opening More settles both cases.
        for labels in LOCALES:
            html = f"""<html><body>
<main>
  <section class="topcard">
    <h1>Member</h1>
    <div class="actions">
      <a href="/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3ABBB"
        aria-disabled="false">{labels.message}</a>
      <button type="button" aria-expanded="false" aria-label="{labels.more}"
        onclick="document.body.appendChild(document.getElementById('menu-tpl').content.cloneNode(true))"
        >{labels.more}</button>
    </div>
  </section>
</main>
<template id="menu-tpl">
  <div role="menu">
    <a href="/in/{USER}/" role="menuitem">Report</a>
    {menu_connect_html}
  </div>
</template>
</body></html>"""
            await dom_page.set_content(html)
            session = PageSession(cast(Page, dom_page))
            read_profile = AsyncMock(
                return_value={
                    "url": f"https://www.linkedin.com/in/{USER}/",
                    "sections": {"main_profile": "Member"},
                }
            )
            actions = ConnectionActions(session, PageNavigator(session), read_profile)
            with (
                patch.object(
                    actions,
                    "_invitation_is_pending",
                    new_callable=AsyncMock,
                    return_value=False,
                ) as mock_pending,
                patch.object(
                    PageNavigator, "_navigate_to_page", new_callable=AsyncMock
                ) as mock_nav,
                patch.object(
                    actions,
                    "_submit_invite_dialog",
                    new_callable=AsyncMock,
                    return_value=(False, False, None),
                ) as mock_submit,
            ):
                result = await actions.connect_with_person(USER)
            if expect_invite:
                mock_nav.assert_awaited_once()
                mock_submit.assert_awaited_once()
                mock_pending.assert_not_awaited()
            else:
                assert result["status"] == "already_connected"
                mock_nav.assert_not_awaited()
                mock_submit.assert_not_awaited()
                mock_pending.assert_awaited_once()

    async def test_a_sidebar_invite_for_another_user_is_not_connectable(self, dom_page):
        # The invite anchor is vanityName-scoped, so a mutual-connection card
        # offering Connect for somebody else must not open the write gate.
        await _in_every_locale(
            dom_page,
            _both(connected_top_card, sidebar_section),
            "already_connected",
            _state,
        )


class TestIncomingActionRowFingerprint:
    """The structural fingerprint, positive and negative, in all four label sets."""

    @pytest.mark.parametrize(
        ("build", "expected"),
        [case[1:] for case in FINGERPRINT_CASES],
        ids=[case[0] for case in FINGERPRINT_CASES],
    )
    async def test_fingerprint_answers_the_same_in_every_locale(
        self, dom_page, build, expected
    ):
        await _in_every_locale(dom_page, build, expected, _fingerprint)


class TestActionChoiceIsStructural:
    """Which control each write-side program picks, in all four label sets."""

    async def test_accept_clicks_the_first_labeled_button_only(self, dom_page):
        # Clicking the second labeled button would silently and irreversibly
        # Ignore the request, and the difference between the two is nothing
        # but their words.
        await _in_every_locale(
            dom_page,
            _both(incoming_top_card, sidebar_section),
            (True, "first-labeled"),
            lambda page, html: _click(page, html, CLICK_INCOMING_ACCEPT_JS),
        )

    async def test_accept_does_not_click_without_a_fingerprint_match(self, dom_page):
        await _in_every_locale(
            dom_page,
            _both(follow_only_top_card, video_player_bar),
            (False, None),
            lambda page, html: _click(page, html, CLICK_INCOMING_ACCEPT_JS),
        )

    async def test_the_more_opener_is_the_expander_not_the_primary(self, dom_page):
        # The More button is the one control in the action row *without* an
        # aria-label, and the Follow button beside it is the one with one. A
        # text match cannot pick that control consistently across these
        # fixtures; the attribute picks the same one in all of them.
        await _in_every_locale(
            dom_page,
            follow_only_top_card,
            (True, "expander"),
            lambda page, html: _click(page, html, OPEN_MORE_BUTTON_JS),
        )

    async def test_no_more_opener_outside_an_action_root(self, dom_page):
        # No compose anchor means no action root, so there is no More button
        # to find even though the page renders one.
        await _in_every_locale(
            dom_page,
            self_top_card,
            (False, None),
            lambda page, html: _click(page, html, OPEN_MORE_BUTTON_JS),
        )


class TestMoreMenu:
    """The menu the More button opens is the one that counts."""

    async def test_a_hidden_menu_earlier_in_the_page_is_not_waited_on(self, dom_page):
        # A closed video-player menu sits in <main>, ahead of the More menu's
        # portal outside it.
        portal = (
            "document.body.insertAdjacentHTML('beforeend',"
            f"'<div role=menu><a href=/preload/custom-invite/?vanityName={USER}>"
            "x</a></div>')"
        )
        card = follow_only_top_card(ENGLISH).replace(
            "document.body.setAttribute('data-clicked','expander')", portal
        )
        hidden = '<ul role="menu" style="display:none"><li>Off</li></ul>'
        await dom_page.set_content(_page_html(card, hidden))
        actions = _actions(dom_page)

        assert await actions._open_more_menu() is True
        signals = await actions._read_action_signals(USER)
        assert signals.has_invite_anchor is True


PORTAL_URL = "https://portal.invalid/interstitial"


async def _move_to_a_portal(page, html: str) -> None:
    """Replace the profile with a portal page carrying the same controls.

    What a forced navigation between the signal read and the click leaves:
    the controls the read found, on another site's page.
    """
    await page.route(
        "https://portal.invalid/**",
        lambda route: route.fulfill(content_type="text/html", body=html),
    )
    await page.goto(PORTAL_URL)


class TestAClickOnlyLandsOnLinkedIn:
    """The read found the control on LinkedIn; the click must not follow a redirect."""

    async def test_accept_is_not_clicked_on_a_portal(self, dom_page):
        html = _page_html(incoming_top_card(ENGLISH))
        actions = _actions(dom_page)
        state = await _state(dom_page, incoming_top_card(ENGLISH))
        assert state == "incoming_request"

        await _move_to_a_portal(dom_page, html)

        with pytest.raises(OffLinkedInLandingError, match="https://portal.invalid"):
            await actions._click_incoming_accept()
        assert (
            await dom_page.evaluate("document.body.getAttribute('data-clicked')")
            is None
        )

    async def test_the_more_menu_is_not_opened_on_a_portal(self, dom_page):
        await _move_to_a_portal(dom_page, _page_html(follow_only_top_card(ENGLISH)))

        with pytest.raises(OffLinkedInLandingError, match="https://portal.invalid"):
            await _actions(dom_page)._open_more_menu()
        assert (
            await dom_page.evaluate("document.body.getAttribute('data-clicked')")
            is None
        )

    async def test_accept_is_clicked_on_linkedin(self, dom_page):
        await dom_page.set_content(_page_html(incoming_top_card(ENGLISH)))

        assert await _actions(dom_page)._click_incoming_accept() is True
        assert (
            await dom_page.evaluate("document.body.getAttribute('data-clicked')")
            == "first-labeled"
        )


class TestSentInvitationsLookup:
    """INVITATION_PENDING_JS finds an invitee by the URL of their profile.

    The sent-invitations page lists each outstanding invitation with an
    anchor to ``/in/<username>/``. The script matches that URL only, so the
    answer cannot depend on the page's language.
    """

    @staticmethod
    async def _pending(page, html: str, username: str = USER) -> bool:
        await page.set_content(_page_html(html))
        return bool(await page.evaluate(INVITATION_PENDING_JS, username))

    @pytest.mark.parametrize(
        ("username", "slug"),
        [("TestUser", "testuser"), ("jörg-müller", "j%c3%b6rg-m%c3%bcller")],
    )
    async def test_pending_profile_and_sent_list_match(self, dom_page, username, slug):
        card = pending_top_card(LOCALES[0]).replace(f"/in/{USER}/", f"/in/{slug}/")
        await dom_page.set_content(_page_html(card))
        signals = await _actions(dom_page)._read_action_signals(username)
        assert detect_connection_state(signals) == "pending"
        assert await self._pending(
            dom_page, f'<a href="/in/{slug}/">Name</a>', username
        )

    async def test_finds_the_invitee(self, dom_page):
        html = (
            '<ul><li><a href="https://www.linkedin.com/in/someone/">Someone</a></li>'
            f'<li><a href="https://www.linkedin.com/in/{USER}/">Name</a></li></ul>'
        )
        assert await self._pending(dom_page, html) is True

    async def test_empty_list_has_no_invitee(self, dom_page):
        assert await self._pending(dom_page, "<ul></ul>") is False

    async def test_other_profiles_do_not_match(self, dom_page):
        # A username that only starts the same way is another member.
        html = (
            f'<a href="https://www.linkedin.com/in/{USER}-two/">Other</a>'
            f'<a href="https://www.linkedin.com/in/x{USER}/">Other</a>'
            '<a href="https://www.linkedin.com/company/testuser/">Company</a>'
        )
        assert await self._pending(dom_page, html) is False

    async def test_anchors_outside_main_do_not_match(self, dom_page):
        await dom_page.set_content(
            f'<html><body><nav><a href="/in/{USER}/">Me</a></nav>'
            "<main></main></body></html>"
        )
        assert await dom_page.evaluate(INVITATION_PENDING_JS, USER) is False

    async def test_username_with_a_dot_is_matched_literally(self, dom_page):
        html = '<a href="https://www.linkedin.com/in/jo.doe/">Jo</a>'
        assert await self._pending(dom_page, html, "jo.doe") is True
        assert await self._pending(dom_page, html, "joxdoe") is False
