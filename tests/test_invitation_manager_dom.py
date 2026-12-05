"""The received-invitations manager, read against a real DOM.

The page below is synthetic: made-up members, no captured LinkedIn data. It
keeps only what the reads rely on, as measured on the manager in November
2026: one ``[role="listitem"]`` per invitation keyed by its invitation URN,
inside a row box keyed ``invitation_manager_row_``; the sender's ``/in/`` link
with the name in a ``<strong>``; Ignore before Accept, each labelled; the
count on the "All" filter; and a list that grows by ten rows when its end
scrolls into view inside ``<main>``, the scroller in that layout.
"""

from __future__ import annotations

import json
import time
from typing import Any, cast

import pytest
from patchright.async_api import Page, async_playwright

import linkedin_mcp_server.linkedin.connection_actions as connection_actions
from linkedin_mcp_server.core.exceptions import PageReadError
from linkedin_mcp_server.linkedin.connection_actions import (
    MENU_ACTIONS_JS,
    RECEIVED_INVITATIONS_URL,
    ConnectionActions,
)
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession

pytestmark = [
    pytest.mark.browser_dom,
    pytest.mark.xdist_group("browser_runtime"),
]

#: The newest invitation id in the list; ids fall from there, as on LinkedIn.
_NEWEST_ID = 7_400_000_000_000_000_000

#: The words a manager row shows, per UI language. Nothing under test may
#: read them: every case that clicks runs in all three and must agree.
WORDS: dict[str, dict[str, str]] = {
    "en": {
        "ignore_label": "Ignore an invitation to connect from {name}",
        "ignore": "Ignore",
        "accept_label": "Accept {name}’s invitation",
        "accept": "Accept",
        "connect": "Connect",
        "connect_label": "Invite {name} to connect",
        "pending": "Pending",
        "message": "Message",
        "more": "More",
        "report": "Report",
    },
    "de": {
        "ignore_label": "Einladung von {name} ignorieren",
        "ignore": "Ignorieren",
        "accept_label": "Einladung von {name} annehmen",
        "accept": "Annehmen",
        "connect": "Vernetzen",
        "connect_label": "{name} als Kontakt einladen",
        "pending": "Ausstehend",
        "message": "Nachricht",
        "more": "Mehr",
        "report": "Melden",
    },
    "ja": {
        "ignore_label": "{name}さんからの招待を無視",
        "ignore": "無視",
        "accept_label": "{name}さんの招待を承認",
        "accept": "承認",
        "connect": "つながる",
        "connect_label": "{name}さんをつながり申請に招待",
        "pending": "保留中",
        "message": "メッセージ",
        "more": "その他",
        "report": "報告",
    },
}
LANGS = tuple(WORDS)

#: Button faces as the manager draws them (measured 2026-12-05): Ignore is a
#: bare ghost button, Accept an outlined secondary one; the paint is on the
#: face inside the button. On a profile Accept is filled and Ignore outlined.
STYLE = """
<style>
  button { background: none; border: 0; padding: 0; }
  button > span { display: inline-block; padding: 4px 12px; }
  .ghost > span { color: rgba(0,0,0,.75); background: rgba(255,255,255,0); }
  .secondary > span { color: #0a66c2; box-shadow: inset 0 0 0 1px #0a66c2; }
  .primary > span { color: #fff; background: #0a66c2; }
</style>
"""


def props_script(bindings: dict[str, str | None]) -> str:
    """An inline server payload the way LinkedIn ships one: per button, its
    props with its ``componentkey``, then the triggers its click runs.

    *bindings* maps a componentkey to the ``InviteeActionType`` its click
    sends, or to None for a button whose click does something else.
    """
    lines = []
    for n, (key, kind) in enumerate(bindings.items()):
        if kind is None:
            action = {"$type": "proto.sdui.actions.core.Navigate", "value": {}}
        else:
            action = {
                "$type": "proto.sdui.actions.core.ServerRequest",
                "value": {
                    "requestId": (
                        "com.linkedin.sdui.requests.mynetwork.addaInvitationAction"
                    ),
                    "requestedArguments": {
                        "payload": {
                            "inviteeActionType": f"InviteeActionType_{kind}",
                            "invitationType": "GenericInvitationType_CONNECTION",
                        }
                    },
                },
            }
        node = [
            "$",
            "$L7e",
            None,
            {
                "buttonProps": {"category": "secondary", "componentkey": key},
                "triggers": [{"action": {"actions": [action]}}],
            },
        ]
        lines.append(f"{n:x}:{json.dumps(node, separators=(',', ':'))}")
    # The payload sits in a JS string literal: its line ends are the two
    # characters backslash and n.
    body = "\\n".join(lines) + "\\n"
    return (
        "<script>(window.__como_rehydration__ = window.__como_rehydration__ || [])"
        f".push('{body}');</script>"
    )


def manager_page(
    total: int,
    *,
    batch: int = 10,
    wedge_on_scroll: bool = False,
    lang: str = "en",
    served_rows: int | None = None,
) -> str:
    """An invitation manager holding *total* invitations, *batch* per load.

    The first *served_rows* rows (the first batch, by default) come with the
    server's props for their buttons, as the page's first render does; rows
    loaded by scrolling have none, as on LinkedIn, where they arrive through a
    client request. *wedge_on_scroll* makes the page's main thread spin
    forever on the first scroll, the way a renderer that has stopped answering
    looks to the driver.
    """
    spin = "while (true) {}" if wedge_on_scroll else ""
    served = batch if served_rows is None else served_rows
    bindings: dict[str, str | None] = {}
    for n in range(min(served, total)):
        bindings[f"ignore-key-{n}"] = "IGNORE"
        bindings[f"accept-key-{n}"] = "ACCEPT"
    words = json.dumps(WORDS[lang])
    return f"""<!DOCTYPE html>
<html lang="{lang}"><head><title>LinkedIn</title>{STYLE}{props_script(bindings)}</head>
<body style="margin:0">
<main style="height:100vh;overflow:auto" id="main">
  <nav><a href="/mynetwork/invitation-manager/received/ALL/">All ({total})</a></nav>
  <div id="list" style="padding-bottom:40px"></div>
</main>
<script>
  const total = {total};
  const words = {words};
  let loaded = 0;
  function act(button, what) {{
    document.body.setAttribute('data-clicked', what);
    button.closest('[componentkey^=invitation_manager_row_]').remove();
  }}
  function row(n) {{
    const id = ({_NEWEST_ID}n - BigInt(n) * 4194304n).toString();
    const name = 'Member ' + n;
    const box = document.createElement('div');
    box.setAttribute('componentkey', 'invitation_manager_row_' + n);
    box.style.height = '120px';
    box.innerHTML = `
      <div role="listitem" componentkey="urn:li:invitation:${{id}}">
        <div>
          <p><a href="https://www.linkedin.com/in/member-${{n}}/"><strong>${{name}}</strong></a></p>
          <div>Synthetic headline ${{n}}</div>
          <div><ul><li></li></ul>2</div>
        </div>
      </div>
      <div>
        <button type="button" class="ghost" componentkey="ignore-key-${{n}}"
          aria-label="${{words.ignore_label.replace('{{name}}', name)}}"
          onclick="act(this, 'ignore-${{n}}')"><span>${{words.ignore}}</span></button>
        <button type="button" class="secondary" componentkey="accept-key-${{n}}"
          aria-label="${{words.accept_label.replace('{{name}}', name)}}"
          onclick="act(this, 'accept-${{n}}')"><span>${{words.accept}}</span></button>
      </div>`;
    return box;
  }}
  function more() {{
    const list = document.getElementById('list');
    for (let i = 0; i < {batch} && loaded < total; i++) list.appendChild(row(loaded++));
  }}
  more();
  document.getElementById('main').addEventListener('scroll', () => {{
    {spin}
    setTimeout(more, 50);
  }});
</script>
</body></html>"""


@pytest.fixture
async def manager():
    """A page whose LinkedIn addresses all answer with the page under test."""
    async with async_playwright() as p:
        try:
            browser = await p.chromium.launch(channel="chromium", headless=True)
            page = await browser.new_page()
        except Exception as exc:  # browser binary missing
            pytest.skip(f"chromium unavailable: {exc}")
        served: dict[str, str] = {"html": manager_page(0)}
        try:
            await page.route(
                "https://www.linkedin.com/**",
                lambda route: route.fulfill(
                    content_type="text/html", body=served["html"]
                ),
            )
            yield page, served
        finally:
            await browser.close()


def _actions(page: Any) -> ConnectionActions:
    async def unreachable(_username: str) -> dict[str, Any]:
        raise AssertionError("the manager cases never read a profile")

    session = PageSession(cast(Page, page))
    return ConnectionActions(session, PageNavigator(session), unreachable)


async def test_the_whole_list_is_read_to_its_end(manager):
    page, served = manager
    served["html"] = manager_page(47)

    result = await _actions(page).list_incoming_invitations(
        max_invitations=None, budget_seconds=60
    )

    assert result["complete"] is True
    assert result["next_offset"] is None
    assert result["count"] == 47
    assert result["total_shown_by_linkedin"] == 47
    first = result["invitations"][0]
    assert first["username"] == "member-0"
    assert first["name"] == "Member 0"
    assert first["sent_at"] is not None
    assert page.url.startswith(RECEIVED_INVITATIONS_URL)


async def test_a_capped_read_stops_and_says_so(manager):
    page, served = manager
    served["html"] = manager_page(47)

    result = await _actions(page).list_incoming_invitations(
        max_invitations=15, budget_seconds=60
    )

    assert result["count"] == 15
    assert result["complete"] is False
    assert result["next_offset"] == 15
    assert "offset=15" in result["message"]


async def test_a_read_that_runs_out_of_time_returns_what_it_has(manager):
    page, served = manager
    served["html"] = manager_page(500)

    started = time.monotonic()
    result = await _actions(page).list_incoming_invitations(
        max_invitations=None, budget_seconds=3
    )

    assert time.monotonic() - started < 15
    assert result["complete"] is False
    assert 0 < result["count"] < 500
    assert result["next_offset"] == result["count"]
    assert "time limit" in result["message"]


async def test_a_page_that_stops_answering_fails_the_call_instead_of_hanging(
    manager, monkeypatch
):
    page, served = manager
    served["html"] = manager_page(47, wedge_on_scroll=True)
    monkeypatch.setattr(connection_actions, "_MANAGER_SCRIPT_SECONDS", 2.0)

    started = time.monotonic()
    with pytest.raises(PageReadError, match="stopped responding"):
        await _actions(page).list_incoming_invitations(
            max_invitations=None, budget_seconds=60
        )

    assert time.monotonic() - started < 15


async def test_a_row_deep_in_the_list_is_found_and_ignored(manager):
    page, served = manager
    served["html"] = manager_page(63)
    actions = _actions(page)

    row = await actions._incoming_in_manager(
        "member-58", click="ignore", deadline=time.monotonic() + 60
    )

    assert (row.found, row.usable, row.clicked) == (True, True, True)
    assert row.ignore == "Ignore an invitation to connect from Member 58"
    assert await page.locator('a[href*="/in/member-58/"]').count() == 0


async def test_a_list_that_never_loads_is_not_read_as_no_invitation(manager):
    page, served = manager
    # The manager's frame with no rows and no count: the list did not load,
    # which is not the same as an empty one.
    served["html"] = (
        "<!DOCTYPE html><html><body><main><div id='list'></div></main></body></html>"
    )

    row = await _actions(page)._incoming_in_manager(
        "member-3", click="ignore", deadline=time.monotonic() + 3
    )

    assert row.found is False
    assert row.complete is False


async def test_an_empty_list_is_read_as_no_invitation(manager):
    page, served = manager
    served["html"] = manager_page(0)

    row = await _actions(page)._incoming_in_manager(
        "member-3", click="ignore", deadline=time.monotonic() + 3
    )

    assert row.found is False
    assert row.complete is True


async def test_the_first_page_of_a_long_list_answers_in_seconds(manager):
    # The reported hang: a call with no page size read all ~300 invitations,
    # which took about a minute and returned a quarter of a megabyte, and the
    # client gave up before it answered. The default page loads only the
    # rows it returns.
    page, served = manager
    served["html"] = manager_page(300)

    started = time.monotonic()
    result = await _actions(page).list_incoming_invitations(budget_seconds=120)
    elapsed = time.monotonic() - started

    assert result["count"] == 25
    assert result["next_offset"] == 25
    assert result["complete"] is False
    assert result["total_shown_by_linkedin"] == 300
    assert [i["username"] for i in result["invitations"]][:2] == [
        "member-0",
        "member-1",
    ]
    assert elapsed < 12, f"the first page took {elapsed:.1f}s"
    assert await page.locator('[role="listitem"]').count() < 60


async def test_pages_follow_one_another_to_the_end(manager):
    page, served = manager
    served["html"] = manager_page(47)
    actions = _actions(page)

    seen: list[str] = []
    offset: int | None = 0
    while offset is not None:
        result = await actions.list_incoming_invitations(
            max_invitations=20, offset=offset, budget_seconds=60
        )
        assert result["offset"] == offset
        seen += [i["username"] for i in result["invitations"]]
        offset = result["next_offset"]

    assert seen == [f"member-{n}" for n in range(47)]
    assert result["complete"] is True


async def test_the_call_deadline_bounds_a_wedged_page_too(manager):
    # Each page script waits at most for what is left of the call, not its
    # own 20 seconds, so a short tool timeout still gets an answer.
    page, served = manager
    served["html"] = manager_page(47, wedge_on_scroll=True)

    started = time.monotonic()
    with pytest.raises(PageReadError, match="stopped responding"):
        await _actions(page).list_incoming_invitations(
            max_invitations=None, budget_seconds=3
        )

    assert time.monotonic() - started < 10


async def _clicked(page: Any) -> str | None:
    return await page.evaluate("document.body.getAttribute('data-clicked')")


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("click", ["accept", "ignore"])
async def test_a_served_row_is_told_apart_by_its_props_in_every_language(
    manager, lang, click
):
    page, served = manager
    served["html"] = manager_page(5, lang=lang)

    row = await _actions(page)._incoming_in_manager(
        "member-2", click=click, deadline=time.monotonic() + 30
    )

    assert (row.found, row.usable, row.clicked, row.by) == (
        True,
        True,
        True,
        "page_data",
    )
    assert await _clicked(page) == f"{click}-2"


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("click", ["accept", "ignore"])
async def test_a_row_loaded_by_scrolling_is_told_apart_by_its_layout(
    manager, lang, click
):
    # Rows past the first batch carry no props, as on LinkedIn: emphasis and
    # position have to agree, and do.
    page, served = manager
    served["html"] = manager_page(25, lang=lang)

    row = await _actions(page)._incoming_in_manager(
        "member-17", click=click, deadline=time.monotonic() + 30
    )

    assert (row.found, row.usable, row.clicked, row.by) == (True, True, True, "layout")
    assert await _clicked(page) == f"{click}-17"


def one_row(buttons: str, bindings: dict[str, str | None] | None = None) -> str:
    """A manager with one invitation from member-1 whose buttons are *buttons*."""
    return f"""<!DOCTYPE html>
<html lang="de"><head>{STYLE}{props_script(bindings or {})}</head><body><main>
<div componentkey="invitation_manager_row_1">
  <div role="listitem" componentkey="urn:li:invitation:7400000000000000000">
    <p><a href="https://www.linkedin.com/in/member-1/"><strong>Member 1</strong></a></p>
  </div>
  <div>{buttons}</div>
</div></main></body></html>"""


def button(key: str, face: str, word: str) -> str:
    return (
        f'<button type="button" class="{face}" componentkey="{key}" aria-label="{word}"'
        f" onclick=\"document.body.setAttribute('data-clicked', '{key}')\">"
        f"<span>{word}</span></button>"
    )


ROW_CASES = {
    # The props win over the layout: Accept here sits first and is bare.
    "props-say-accept-is-first": (
        button("k-a", "ghost", "Annehmen") + button("k-i", "secondary", "Ignorieren"),
        {"k-a": "ACCEPT", "k-i": "IGNORE"},
        "k-a",
    ),
    # No props, equal emphasis: position alone is not enough.
    "same-emphasis": (
        button("k-i", "secondary", "Ignorieren")
        + button("k-a", "secondary", "Annehmen"),
        None,
        None,
    ),
    # No props, the emphasized one is first: layout disagrees with itself.
    "emphasis-against-position": (
        button("k-a", "secondary", "Annehmen") + button("k-i", "ghost", "Ignorieren"),
        None,
        None,
    ),
    # Props for one button that contradict the layout.
    "props-against-layout": (
        button("k-i", "ghost", "Ignorieren") + button("k-a", "secondary", "Annehmen"),
        {"k-a": "IGNORE"},
        None,
    ),
    # Props that bind the would-be Accept to something other than an
    # invitation action; the layout alone would have clicked it.
    "props-for-another-action": (
        button("k-i", "ghost", "Ignorieren") + button("k-a", "secondary", "Annehmen"),
        {"k-a": None},
        None,
    ),
    # A third action button: not the pair this program knows.
    "three-buttons": (
        button("k-i", "ghost", "Ignorieren")
        + button("k-m", "ghost", "Nachricht")
        + button("k-a", "secondary", "Annehmen"),
        None,
        None,
    ),
}


@pytest.mark.parametrize(
    ("buttons", "bindings", "accepted"),
    list(ROW_CASES.values()),
    ids=list(ROW_CASES),
)
async def test_accept_is_clicked_only_when_nothing_is_in_doubt(
    manager, buttons, bindings, accepted
):
    page, served = manager
    served["html"] = one_row(buttons, bindings)

    row = await _actions(page)._incoming_in_manager(
        "member-1", click="accept", deadline=time.monotonic() + 10
    )

    assert row.found is True
    assert (row.usable, row.clicked) == (accepted is not None, accepted is not None)
    assert await _clicked(page) == accepted


def top_card_page(
    lang: str,
    *,
    props: bool = True,
    reversed_props: bool = False,
    follow: bool = False,
) -> str:
    """An incoming-request profile of member-1 (measured 2026-12-05): the top
    card holds the contact-info link and a row of Accept (filled), Ignore
    (outlined) and More (aria-expanded, labelled), repeated in a hidden sticky
    header. *reversed_props* binds the first button to Ignore and the second
    to Accept; *follow* makes the row's two buttons a Follow and a Message."""
    w = WORDS[lang]
    first, second = ("IGNORE", "ACCEPT") if reversed_props else ("ACCEPT", "IGNORE")
    if follow:
        first = second = None

    def row(prefix: str) -> str:
        return (
            f'<div><button type="button" class="primary" componentkey="{prefix}-1"'
            f' aria-label="{w["accept_label"].format(name="Member 1")}"'
            f" onclick=\"document.body.setAttribute('data-clicked', '{prefix}-1')\">"
            f"<span>{w['accept']}</span></button>"
            f'<button type="button" class="secondary" componentkey="{prefix}-2"'
            f' aria-label="{w["ignore_label"].format(name="Member 1")}"'
            f" onclick=\"document.body.setAttribute('data-clicked', '{prefix}-2')\">"
            f"<span>{w['ignore']}</span></button>"
            '<button type="button" aria-expanded="false" aria-label="...">'
            "<span>...</span></button></div>"
        )

    bindings: dict[str, str | None] = {}
    if props:
        for prefix in ("card", "sticky"):
            bindings[f"{prefix}-1"] = first
            bindings[f"{prefix}-2"] = second
    return f"""<!DOCTYPE html>
<html lang="{lang}"><head>{STYLE}{props_script(bindings)}</head><body><main>
<section>
  <h2>Member 1</h2>
  <p><a href="https://www.linkedin.com/in/member-1/overlay/contact-info/">i</a></p>
  <div><div>{row("card")}</div></div>
  <div style="display:none"><div>{row("sticky")}</div></div>
</section>
<section><button type="button" aria-label="x">x</button></section>
</main></body></html>"""


async def _top_card(page: Any, served: dict[str, str], html: str, click: str | None):
    served["html"] = html
    await page.goto("https://www.linkedin.com/in/member-1/")
    return await _actions(page)._incoming_on_top_card("member-1", click=click)


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize("props", [True, False], ids=["props", "layout"])
async def test_accept_on_a_profile_in_every_language(manager, lang, props):
    page, served = manager

    probe = await _top_card(page, served, top_card_page(lang, props=props), "accept")

    assert (probe.found, probe.usable, probe.clicked) == (True, True, True)
    assert probe.by == ("page_data" if props else "layout")
    assert await _clicked(page) == "card-1"


@pytest.mark.parametrize("lang", LANGS)
async def test_ignore_on_a_profile_in_every_language(manager, lang):
    page, served = manager

    probe = await _top_card(page, served, top_card_page(lang), "ignore")

    assert (probe.usable, probe.clicked) == (True, True)
    assert await _clicked(page) == "card-2"


async def test_a_profile_follows_its_props_over_the_layout(manager):
    page, served = manager

    probe = await _top_card(
        page, served, top_card_page("ja", reversed_props=True), "accept"
    )

    assert (probe.usable, probe.clicked, probe.by) == (True, True, "page_data")
    assert await _clicked(page) == "card-2"


async def test_a_row_the_props_bind_to_other_actions_is_no_invitation(manager):
    # Follow, Message and More have the fingerprint's shape; their props say
    # they are not an invitation, so nothing is found and nothing clicked.
    page, served = manager

    probe = await _top_card(page, served, top_card_page("de", follow=True), "accept")

    assert (probe.found, probe.usable, probe.clicked) == (False, False, False)
    assert await _clicked(page) is None


async def test_accept_is_confirmed_by_the_connections_list(manager):
    # The language-independent confirmation after an Accept: the connections
    # list links to the member.
    page, served = manager
    served["html"] = (
        "<!DOCTYPE html><html lang='ja'><body><main><section>"
        "<div componentkey='ConnectionCard_0-member-1'>"
        "<a href='https://www.linkedin.com/in/member-1/'>x</a></div>"
        "</section></main></body></html>"
    )
    actions = _actions(page)

    assert await actions._listed_as_connection("member-1") is True
    assert await actions._listed_as_connection("member-10") is False


def action_props(actions: dict[str, list[str]], distances: tuple[int, ...] = ()) -> str:
    """An inline server payload binding each componentkey to the
    ``actionType`` values its click runs, plus one profile-view event per
    entry of *distances*, each saying the viewer's network distance."""
    lines = []
    for n, (key, kinds) in enumerate(actions.items()):
        node = {
            "componentkey": key,
            "triggers": [
                {"actionType": kind, "viewName": "relationship-building-button"}
                for kind in kinds
            ],
        }
        lines.append(f"{n:x}:{json.dumps(node, separators=(',', ':'))}")
    for n, distance in enumerate(distances):
        event = {
            "breadcrumbType": "PROFILE_VIEW",
            "content": {
                "entityView": {"viewType": "profile-view", "targetId": 1},
                "vieweeMemberUrn": "urn:li:member:1",
                "viewerPrivacySetting": "F",
                "networkDistance": distance,
            },
        }
        lines.append(f"e{n:x}:{json.dumps(event, separators=(',', ':'))}")
    body = "\\n".join(lines) + "\\n"
    return (
        "<script>(window.__como_rehydration__ = window.__como_rehydration__ || [])"
        f".push('{body}');</script>"
    )


def profile_page(
    lang: str,
    controls: str,
    actions: dict[str, list[str]] | None = None,
    distances: tuple[int, ...] = (),
    menu: str = "",
) -> str:
    """A redesigned profile of member-1: the top card with its contact-info
    link, the bell (a labelled anchor on every profile), *controls*, and More;
    a sidebar offering Connect to another member; optionally an open menu."""
    w = WORDS[lang]
    return f"""<!DOCTYPE html>
<html lang="{lang}"><head>{action_props(actions or {}, distances)}</head><body><main>
<section>
  <h2>Member 1</h2>
  <a href="https://www.linkedin.com/in/member-1/" aria-label="bell" componentkey="bell">b</a>
  <p><a href="https://www.linkedin.com/in/member-1/overlay/contact-info/">i</a></p>
  <div>{controls}<button type="button" aria-expanded="false" componentkey="more-1"
    aria-label="{w["more"]}">{w["more"]}</button></div>
</section>
<section>
  <a href="https://www.linkedin.com/in/member-2/" componentkey="side-connect"
    aria-label="{w["connect_label"].format(name="Member 2")}">{w["connect"]}</a>
</section>
</main>{menu}</body></html>"""


def connect_anchor(lang: str, key: str = "c-1", member: str = "member-1") -> str:
    w = WORDS[lang]
    return (
        f'<a href="https://www.linkedin.com/in/{member}/" componentkey="{key}"'
        f' aria-label="{w["connect_label"].format(name="Member 1")}">{w["connect"]}</a>'
    )


def message_anchor(lang: str) -> str:
    return (
        '<a href="/messaging/compose/?profileUrn=urn%3Ali%3Afsd_profile%3AX"'
        f' componentkey="m-1">{WORDS[lang]["message"]}</a>'
    )


def pending_anchor(lang: str) -> str:
    return (
        '<a href="https://www.linkedin.com/in/member-1/" componentkey="p-1"'
        f' aria-label="{WORDS[lang]["pending"]}">{WORDS[lang]["pending"]}</a>'
    )


#: The controls every card has: the sidebar's Connect for another member,
#: Message, and More, whose props open the menu.
SIDEBAR = {
    "side-connect": ["connectActor"],
    "m-1": ["messageActor"],
    "more-1": ["dismissMenu"],
}

CARD_CASES = {
    "connectable": (
        lambda lang: connect_anchor(lang) + message_anchor(lang),
        {"c-1": ["connectActor"], **SIDEBAR},
        (2, 2),
        {"connect": True, "pending": False, "connected": False, "read": True},
    ),
    "pending": (
        lambda lang: message_anchor(lang) + pending_anchor(lang),
        {"p-1": ["withdrawInvitation"], **SIDEBAR},
        (2,),
        {"connect": False, "pending": True, "connected": False, "read": True},
    ),
    "connected": (
        message_anchor,
        SIDEBAR,
        (1, 1),
        {"connect": False, "pending": False, "connected": True, "read": True},
    ),
    # No props for the card's controls: silence says nothing.
    "no-props": (
        lambda lang: connect_anchor(lang) + message_anchor(lang),
        {},
        (),
        {"connect": False, "pending": False, "connected": False, "read": False},
    ),
    # A control whose props say both connect and withdraw counts as neither.
    "contradictory-props": (
        lambda lang: connect_anchor(lang),
        {"c-1": ["connectActor", "withdrawInvitation"]},
        (2,),
        {"connect": False, "pending": False, "connected": False, "read": True},
    ),
    # A Connect that points at another member is not this member's.
    "connect-for-someone-else": (
        lambda lang: connect_anchor(lang, member="member-9"),
        {"c-1": ["connectActor"]},
        (2,),
        {"connect": False, "pending": False, "connected": False, "read": False},
    ),
    # Profile-view events that disagree say no distance.
    "distances-disagree": (
        message_anchor,
        SIDEBAR,
        (1, 2),
        {"connect": False, "pending": False, "connected": False, "read": True},
    ),
}


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize(
    ("controls", "actions", "distances", "expected"),
    list(CARD_CASES.values()),
    ids=list(CARD_CASES),
)
async def test_the_top_card_relationship_is_read_from_props_in_every_language(
    manager, lang, controls, actions, distances, expected
):
    page, served = manager
    served["html"] = profile_page(lang, controls(lang), actions, distances)
    await page.goto("https://www.linkedin.com/in/member-1/")

    assert await _actions(page)._read_top_card_actions("member-1") == expected


def more_menu(lang: str, item: str, member: str = "member-1") -> str:
    w = WORDS[lang]
    return f"""
<div role="menu">
  <div role="menuitem">{item}</div>
  <a role="menuitem" href="https://www.linkedin.com/in/{member}/" componentkey="r-1">{w["report"]}</a>
</div>"""


MENU_CASES = {
    "connect": (
        lambda lang: f'<div componentkey="mc-1">{WORDS[lang]["connect"]}</div>',
        {"mc-1": ["connectActor", "dismissMenu"]},
        "member-1",
        {"connect": True, "pending": False, "connected": False, "menus": 1},
    ),
    "connect-by-deeplink": (
        lambda lang: (
            '<a href="/preload/custom-invite/?vanityName=member-1">'
            f"{WORDS[lang]['connect']}</a>"
        ),
        {},
        "member-1",
        {"connect": True, "pending": False, "connected": False, "menus": 1},
    ),
    "pending": (
        lambda lang: f'<div componentkey="mp-1">{WORDS[lang]["pending"]}</div>',
        {"mp-1": ["withdrawInvitation"]},
        "member-1",
        {"connect": False, "pending": True, "connected": False, "menus": 1},
    ),
    "another-members-menu": (
        lambda lang: f'<div componentkey="mc-1">{WORDS[lang]["connect"]}</div>',
        {"mc-1": ["connectActor"]},
        "member-9",
        {"connect": False, "pending": False, "connected": False, "menus": 0},
    ),
}


@pytest.mark.parametrize("lang", LANGS)
@pytest.mark.parametrize(
    ("item", "actions", "member", "expected"),
    list(MENU_CASES.values()),
    ids=list(MENU_CASES),
)
async def test_the_more_menu_is_read_from_props_in_every_language(
    manager, lang, item, actions, member, expected
):
    page, served = manager
    served["html"] = profile_page(
        lang,
        message_anchor(lang),
        actions,
        (2,),
        menu=more_menu(lang, item(lang), member),
    )
    await page.goto("https://www.linkedin.com/in/member-1/")

    assert await page.evaluate(MENU_ACTIONS_JS, "member-1") == expected
