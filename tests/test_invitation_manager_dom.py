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

import time
from typing import Any, cast

import pytest
from patchright.async_api import Page, async_playwright

import linkedin_mcp_server.linkedin.connection_actions as connection_actions
from linkedin_mcp_server.core.exceptions import PageReadError
from linkedin_mcp_server.linkedin.connection_actions import (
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


def manager_page(total: int, *, batch: int = 10, wedge_on_scroll: bool = False) -> str:
    """An invitation manager holding *total* invitations, *batch* per load.

    *wedge_on_scroll* makes the page's main thread spin forever on the first
    scroll, the way a renderer that has stopped answering looks to the driver.
    """
    spin = "while (true) {}" if wedge_on_scroll else ""
    return f"""<!DOCTYPE html>
<html lang="en"><head><title>Invitations | LinkedIn</title></head>
<body style="margin:0">
<main style="height:100vh;overflow:auto" id="main">
  <nav><a href="/mynetwork/invitation-manager/received/ALL/">All ({total})</a></nav>
  <div id="list" style="padding-bottom:40px"></div>
</main>
<script>
  const total = {total};
  let loaded = 0;
  function row(n) {{
    const id = ({_NEWEST_ID}n - BigInt(n) * 4194304n).toString();
    const box = document.createElement('div');
    box.setAttribute('componentkey', 'invitation_manager_row_' + n);
    box.style.height = '120px';
    box.innerHTML = `
      <div role="listitem" componentkey="urn:li:invitation:${{id}}">
        <div>
          <p><a href="https://www.linkedin.com/in/member-${{n}}/"><strong>Member ${{n}}</strong></a></p>
          <div>Synthetic headline ${{n}}</div>
          <div><ul><li></li></ul>2 mutual connections</div>
        </div>
      </div>
      <button aria-label="Ignore an invitation to connect from Member ${{n}}"
        onclick="this.closest('[componentkey^=invitation_manager_row_]').remove()">Ignore</button>
      <button aria-label="Accept Member ${{n}}'s invitation">Accept</button>`;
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


@pytest.mark.parametrize(("lang", "understood"), [("en", True), ("de", False)])
async def test_top_card_labels_count_as_read_only_on_an_english_page(
    manager, lang, understood
):
    page, served = manager
    served["html"] = (
        f'<!DOCTYPE html><html lang="{lang}"><body><main><section>'
        '<a href="/in/member-1/">Member 1</a></section></main></body></html>'
    )
    await page.goto("https://www.linkedin.com/in/member-1/")

    labels = await _actions(page)._read_top_card_labels("member-1")

    assert labels == {"connect": False, "pending": False, "read": understood}


async def test_a_page_in_a_language_without_words_is_never_clicked(manager):
    # The Accept and Ignore words come from a table keyed by the page's
    # language. On a page whose language has no entry the row is found, but
    # neither button is identified, so nothing is clicked.
    page, served = manager
    served["html"] = manager_page(5).replace('<html lang="en">', '<html lang="de">')

    row = await _actions(page)._incoming_in_manager(
        "member-2", click="ignore", deadline=time.monotonic() + 30
    )

    assert (row.found, row.usable, row.clicked) == (True, False, False)
    assert await page.locator('a[href*="/in/member-2/"]').count() == 1
