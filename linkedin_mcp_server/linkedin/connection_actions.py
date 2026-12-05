"""Invitation actions taken on a loaded person page.

``connection.py`` answers what a profile's action area *says* about the
relationship and stays browser-free; this module is everything that reads
or touches that area: the structural signal probe, the More menu, the
incoming-request Accept click, the invite dialog, the non-submitting
note-quota probe and the verification re-read after a write.

Per the AGENTS.md LinkedIn Page Rules every decision here rests on a URL pattern
(``/preload/custom-invite/?vanityName=USER``, ``/in/USER/edit/intro/``,
``/messaging/compose/``), on the *presence* of an ARIA attribute
(``aria-label`` on a button versus an anchor, ``aria-expanded`` on the menu
opener), on a structural count, or on the protocol values the page's own
server payload attaches to a control (an action type, an invitation action
enum, the member's network distance). No label value and no page language is
read anywhere, so a German, Japanese or opaquely labelled page classifies
exactly as an English one; ``tests/test_action_signals_dom.py`` and
``tests/test_invitation_manager_dom.py`` hold that line against a real DOM.

The write gate is the reason the order of the checks below matters: the
invite deeplink fires only after ``has_invite_anchor`` is true, and the only
other thing that may open it is the note-quota probe, which never clicks a
primary button.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote_plus

import asyncio
import logging
import time
from datetime import datetime, timezone

from patchright.async_api import TimeoutError as PlaywrightTimeoutError

from linkedin_mcp_server.core.destination import (
    linkedin_element,
    linkedin_handle,
    raise_if_off_linkedin,
)
from linkedin_mcp_server.config import get_config
from linkedin_mcp_server.core.exceptions import OffLinkedInLandingError, PageReadError
import linkedin_mcp_server.linkedin.connection as connection
from linkedin_mcp_server.linkedin.connection import ActionSignals
from linkedin_mcp_server.linkedin.identifiers import (
    normalize_person_identifier,
    person_profile_url,
)
from linkedin_mcp_server.linkedin.navigation import PageNavigator
from linkedin_mcp_server.linkedin.session import PageSession

logger = logging.getLogger(__name__)

# A messaging overlay (a minimised chat bubble LinkedIn keeps open across
# pages) is also a dialog. Its composer never belongs to an invite, and its
# buttons would otherwise join the positional picks below: measured live in
# September 2026, the last one was the chat's "Open send options" toggle.
_NOT_MESSAGING = ':not(:has([contenteditable="true"]))'
_DIALOG_SELECTOR = f'dialog[open]{_NOT_MESSAGING}, [role="dialog"]{_NOT_MESSAGING}'
_DIALOG_PREMIUM_LINK_SELECTOR = (
    'dialog[open] a[href*="/premium/"], [role="dialog"] a[href*="/premium/"]'
)
_DIALOG_TEXTAREA_SELECTOR = '[role="dialog"] textarea, dialog textarea'

# Shared JS function that walks up from any /messaging/compose/ anchor
# inside <main> to find the smallest ancestor that satisfies the
# action-root predicate (>=2 interactive children, >=1 button). This is
# the top-card action row regardless of LinkedIn's class names.
#
# Inlined into both ACTION_SIGNALS_JS and OPEN_MORE_BUTTON_JS so a
# single change to the heuristic propagates to both call sites.
_FIND_ACTION_ROOT_FN_JS = r"""
function findActionRoot(main) {
  const composeAnchors = main.querySelectorAll('a[href*="/messaging/compose/"]');
  for (const a of composeAnchors) {
    let el = a.parentElement;
    while (el && el !== main) {
      const interactive = el.querySelectorAll('button, a').length;
      const buttons = el.querySelectorAll('button').length;
      if (interactive >= 2 && buttons >= 1) {
        return el;
      }
      el = el.parentElement;
    }
  }
  return null;
}
"""

# Shared JS function that fingerprints the incoming-request action row.
# Incoming-request profiles render no Message button in the top card, so
# findActionRoot (compose-anchor walk) cannot locate their action row and
# would mis-anchor on sidebar mutual-connection cards instead. This walk
# anchors on button[aria-expanded] (the More button) and validates the
# smallest multi-button ancestor against the fingerprint verified live
# 2026-06-11 on two German-locale incoming-request profiles:
#
#   [button aria-label (Accept)] [button aria-label (Ignore)]
#   [button aria-expanded, no aria-label (More)]
#
# All checks are attribute presence and structural counts per the
# AGENTS.md LinkedIn Page Rules — no label values are read. Every guard kills
# a known false positive: total-button-count === 3 and labeled === 2
# exclude video-player control bars (play/mute/captions all carry
# aria-label); the unlabeled-expander check excludes player settings
# expanders (the profile More button never carries aria-label); the
# DOM-order guard excludes bars with trailing labeled buttons; the
# compose/invite/labeled-anchor exclusions kill follow_only, pending,
# connected top cards and sidebar cards. The scan continues over ALL
# expander candidates because cover-video profiles render the player's
# expander before the top-card row in DOM order.
#
# The search is scoped to the top card — the first <section> of <main>
# (falling back to main's first child, then main), or the section a caller
# has already identified as the top card. Profile pages render
# the action row in the top card; feed, "people also viewed", and other
# widgets live in later sections. Without the scope an unrelated widget
# elsewhere in main with the same button shape could be misclassified and
# its first labeled button clicked.
#
# Inlined into ACTION_SIGNALS_JS and CLICK_INCOMING_ACCEPT_JS so a
# single change to the fingerprint propagates to both call sites.
_FIND_INCOMING_ACTION_ROW_FN_JS = r"""
function findIncomingActionRow(main, within) {
  // Visible buttons only: the November 2026 profile repeats the top card's
  // buttons in a hidden sticky header, which would make every row ambiguous
  // (measured live 2026-11-26). The same redesign gave the More button an
  // aria-label; it is still the only one with aria-expanded, and still last.
  const shown = (el) =>
    !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const scope = within || main.querySelector('section') || main.firstElementChild || main;
  const matches = [];
  for (const expander of scope.querySelectorAll('button[aria-expanded]')) {
    if (!shown(expander)) continue;
    let el = expander.parentElement;
    while (el && el !== scope && el !== main) {
      const buttons = [...el.querySelectorAll('button')].filter(shown);
      if (buttons.length >= 2) {
        const expanders = buttons.filter((b) => b.hasAttribute('aria-expanded'));
        const actions = buttons.filter((b) => !b.hasAttribute('aria-expanded'));
        if (
          buttons.length === 3 &&
          expanders.length === 1 &&
          buttons[2] === expanders[0] &&
          actions.every((b) => b.hasAttribute('aria-label')) &&
          !el.querySelector('a[href*="/messaging/compose/"]') &&
          !el.querySelector('a[href*="/preload/custom-invite/"]') &&
          !el.querySelector('a[aria-label]')
        ) {
          matches.push(el);
        }
        break;
      }
      el = el.parentElement;
    }
  }
  // Require a unique match: a profile's top card has exactly one action
  // row. Ambiguity (two rows matching the shape) is treated as no match so
  // the irreversible Accept click never fires on a guessed control.
  return matches.length === 1 ? matches[0] : null;
}
"""

# Locale-independent connection-state probe. Returns four booleans;
# per AGENTS.md LinkedIn Page Rules, every signal is based on URL patterns
# or ARIA-attribute *presence* — never on label text values.
#
# - hasInvite: vanityName-scoped invite anchor anywhere in document.
#   Searches document (not main) so a post-More-menu reread sees
#   portal-rendered menu items. The vanityName parameter is unique to
#   the target user, so document-wide search has no false-positive risk.
# - hasComposeInActionRoot: any /messaging/compose/ anchor exists inside
#   the action root. Scoped to main (not document) to avoid the More
#   menu's "Send profile in a message" anchor, which is a compose URL
#   but lives outside the action area.
# - hasEditIntro: edit-intro URL exists, only rendered on own profile.
# - hasLabeledActionButton: at least one <button[aria-label]> inside the
#   action root. Primary action buttons (Follow / Connect /
#   Save in Sales Navigator) carry aria-label for screen readers; the
#   profile More button uses aria-expanded instead and is not counted.
# - hasLabeledActionAnchor: at least one <a[aria-label]> inside the
#   action root. LinkedIn renders the Pending state as an anchor (linking
#   back to the profile URL) carrying aria-label like "Pending, click to
#   withdraw…". The Message anchor has only aria-disabled, so a labeled
#   anchor is the locale-independent Pending signal.
# - hasIncomingActionRow: the incoming-request fingerprint matched (see
#   _FIND_INCOMING_ACTION_ROW_FN_JS). Computed independently of
#   findActionRoot, which cannot locate the top-card row on incoming
#   profiles (no compose anchor there) and would mis-anchor on sidebar
#   cards.
#
# The username is CSS-escaped before interpolation into attribute
# selectors to defend against malformed inputs containing characters
# that would otherwise break the selector syntax (quotes, brackets).
ACTION_SIGNALS_JS = (
    r"""
((username) => {
"""
    + _FIND_ACTION_ROOT_FN_JS
    + _FIND_INCOMING_ACTION_ROW_FN_JS
    + r"""
  const main = document.querySelector('main');
  if (!main) return null;

  const safe = CSS.escape(username);
  const inviteSel = `a[href*="/preload/custom-invite/?vanityName=${safe}"]`;
  const editSel = `a[href*="/in/${safe}/edit/intro/"]`;

  const hasInvite = !!document.querySelector(inviteSel);
  const hasEditIntro = !!main.querySelector(editSel);

  const actionRoot = findActionRoot(main);

  let hasComposeInActionRoot = false;
  let hasLabeledActionButton = false;
  let hasLabeledActionAnchor = false;
  if (actionRoot) {
    hasComposeInActionRoot =
      !!actionRoot.querySelector('a[href*="/messaging/compose/"]');
    for (const b of actionRoot.querySelectorAll('button')) {
      if (b.hasAttribute('aria-label')) {
        hasLabeledActionButton = true;
        break;
      }
    }
    for (const a of actionRoot.querySelectorAll('a')) {
      if (a.hasAttribute('aria-label')) {
        hasLabeledActionAnchor = true;
        break;
      }
    }
  }

  return {
    hasInvite,
    hasComposeInActionRoot,
    hasEditIntro,
    hasLabeledActionButton,
    hasLabeledActionAnchor,
    hasIncomingActionRow: !!findIncomingActionRow(main),
  };
})
"""
)

# Open the profile's More button, located inside the action root via the
# aria-expanded attribute. The aria-expanded attribute uniquely identifies
# the menu opener without text labels (the More button has no aria-label,
# while Follow/Connect/Pending buttons do — the inverse pattern). Returns
# true iff the click landed; the caller waits for [role='menu'] visibility
# before re-scanning signals.
OPEN_MORE_BUTTON_JS = (
    r"""
(() => {
"""
    + _FIND_ACTION_ROOT_FN_JS
    + r"""
  const main = document.querySelector('main');
  if (!main) return false;
  const actionRoot = findActionRoot(main);
  if (!actionRoot) return false;
  const moreBtn = actionRoot.querySelector('button[aria-expanded]');
  if (!moreBtn) return false;
  moreBtn.click();
  return true;
})
"""
)

# Shared by every program that reads or touches a control.
_DOM_HELPERS_JS = r"""
  const isVisible = (el) =>
    !!(el.offsetWidth || el.offsetHeight || el.getClientRects().length);
  const label = (el) => (el.getAttribute('aria-label') || '').trim();
  const text = (el) => (el.innerText || el.textContent || '').trim().replace(/\s+/g, ' ');
"""

# The page's own props for its controls (measured live 2026-12-05). LinkedIn
# renders profiles and the invitation manager on the server and ships, in
# inline ``__como_rehydration__`` scripts, the props of every control: the
# control's ``componentkey`` attribute sits in its props, followed by what its
# click does. Those are protocol values, the same in every UI language:
#
# - Accept / Ignore send ``addaInvitationAction`` with ``inviteeActionType``
#   ``InviteeActionType_ACCEPT`` / ``InviteeActionType_IGNORE``;
# - the top card's Connect carries ``"actionType":"connectActor"``, its
#   Pending (which withdraws) ``"actionType":"withdrawInvitation"``;
# - the profile-view event of the page carries the viewer's
#   ``networkDistance`` to the member, 1 for a connection.
#
# ``propsTokens`` collects, over every place the page names an element's key,
# the matches of a pattern up to where the next control's props or the
# payload line begin; null when the page carries no props for it.
_PAGE_PROPS_JS = r"""
  let pageData = null;
  const scriptsOfPage = () => {
    if (pageData === null) {
      pageData = [...document.querySelectorAll('script:not([src])')]
        .map((s) => s.textContent || '');
    }
    return pageData;
  };
  const propsTokens = (el, pattern, stops) => {
    const key = el && el.getAttribute && el.getAttribute('componentkey');
    if (!key) return null;
    const needle = `"componentkey":"${key}"`;
    const found = new Set();
    let seen = false;
    for (const t of scriptsOfPage()) {
      for (let i = t.indexOf(needle); i >= 0; i = t.indexOf(needle, i + needle.length)) {
        seen = true;
        // A payload line ends at an escaped newline inside the pushed string.
        let end = t.length;
        for (const stop of [...stops, '\\n']) {
          const j = t.indexOf(stop, i + needle.length);
          if (j >= 0 && j < end) end = j;
        }
        for (const m of t.slice(i, end).matchAll(pattern)) found.add(m[1]);
      }
    }
    return seen ? found : null;
  };
  // 'connect' / 'withdraw': the control's props say it connects to the
  // member, or withdraws the invitation already sent (the Pending control).
  // 'other': props that say neither, or both. null: no props for it.
  const profileAction = (el) => {
    const kinds = propsTokens(
      el,
      /"actionType":"(connectActor|withdrawInvitation)"/g,
      ['"componentkey":"', '"buttonProps"']
    );
    if (kinds === null) return null;
    if (kinds.size !== 1) return 'other';
    return kinds.has('connectActor') ? 'connect' : 'withdraw';
  };
  // The viewer's network distance to the member this page shows, from the
  // page's profile-view event; null unless every such event agrees.
  const memberDistance = () => {
    const seen = new Set();
    for (const t of scriptsOfPage()) {
      for (const m of t.matchAll(/"vieweeMemberUrn":"[^"]*"[^{}]*?"networkDistance":(\d+)/g)) {
        seen.add(Number(m[1]));
      }
    }
    return seen.size === 1 ? [...seen][0] : null;
  };
"""

# Accept and Ignore, told apart without reading a word (measured live
# 2026-12-05 on the invitation manager and an incoming-request profile).
#
# The page's props say which is which (``inviteeAction``, see above).
#
# Rows the manager loads while scrolling arrive through a client request and
# leave no props in the page. Those are told apart by layout, and only when
# two independent layout facts agree: Accept is drawn with more emphasis than
# Ignore (profile: filled primary next to an outlined secondary; manager:
# outlined secondary next to a bare ghost button), and Accept sits where its
# surface puts it (first on a profile, last in a manager row). Props that
# bind a button to anything but one invitation action, or that contradict the
# layout, refuse the pair: clicking Ignore when Accept is meant cannot be
# undone, so any doubt clicks nothing. Every click is verified afterwards by
# the caller.
_INVITE_HELPERS_JS = (
    _PAGE_PROPS_JS
    + r"""
  // 'accept' / 'ignore': the page's props bind this button to that invitation
  // action. 'other': the page has the button's props, and they bind it to no
  // single invitation action. null: the page carries no props for it.
  const inviteeAction = (button) => {
    const kinds = propsTokens(button, /InviteeActionType_([A-Z]+)/g, ['"buttonProps"']);
    if (kinds === null) return null;
    if (kinds.size !== 1) return 'other';
    const kind = [...kinds][0];
    return kind === 'ACCEPT' ? 'accept' : kind === 'IGNORE' ? 'ignore' : 'other';
  };
  // How strongly a button is drawn: 2 filled, 1 outlined, 0 bare. LinkedIn
  // paints either the button or the face inside it (its first child).
  const alpha = (color) => {
    const m = (color || '').match(/rgba?\(([^)]*)\)/);
    if (!m) return 0;
    const parts = m[1].split(/[\s,/]+/).filter(Boolean);
    return parts.length > 3 ? parseFloat(parts[3]) : 1;
  };
  // The colour a button sits on: its nearest painted ancestor's, or white.
  const backdrop = (el) => {
    for (let up = el.parentElement; up; up = up.parentElement) {
      const color = getComputedStyle(up).backgroundColor;
      if (alpha(color) >= 0.5) return color;
    }
    return 'rgb(255, 255, 255)';
  };
  const emphasis = (button) => {
    let weight = 0;
    const behind = backdrop(button);
    for (const el of [button, button.firstElementChild]) {
      if (!el) continue;
      const style = getComputedStyle(el);
      if (alpha(style.backgroundColor) >= 0.5 && style.backgroundColor !== behind) {
        weight = Math.max(weight, 2);
      } else if (
        (parseFloat(style.borderTopWidth) > 0 && style.borderTopStyle !== 'none' &&
          alpha(style.borderTopColor) > 0) ||
        (style.boxShadow && style.boxShadow !== 'none')
      ) {
        weight = Math.max(weight, 1);
      }
    }
    return weight;
  };
  // The shown buttons of a row that act on the invitation: not a menu opener,
  // not the "see more" of the invitation's note.
  const actionButtons = (container) =>
    [...container.querySelectorAll('button')].filter((b) =>
      isVisible(b) &&
      !b.hasAttribute('aria-expanded') &&
      !b.closest('[data-testid="expandable-text-box"]')
    );
  // A row's two invitation buttons as { accept, ignore, by }, or null.
  // ``acceptAt`` is where the surface's layout puts Accept: 0 or 1.
  const tellApart = (buttons, acceptAt) => {
    if (buttons.length !== 2) return null;
    const kinds = buttons.map(inviteeAction);
    if (kinds.includes('other')) return null;
    if (kinds[0] && kinds[1]) {
      const a = kinds.indexOf('accept');
      const i = kinds.indexOf('ignore');
      return a >= 0 && i >= 0
        ? { accept: buttons[a], ignore: buttons[i], by: 'page_data' }
        : null;
    }
    const ignoreAt = 1 - acceptAt;
    if (emphasis(buttons[acceptAt]) <= emphasis(buttons[ignoreAt])) return null;
    if (kinds[acceptAt] === 'ignore' || kinds[ignoreAt] === 'accept') return null;
    return { accept: buttons[acceptAt], ignore: buttons[ignoreAt], by: 'layout' };
  };
  // The /in/ identifier a link points at, percent-decoded, or null.
  const slugOf = (href) => {
    if (!href) return null;
    let path = href;
    try { path = new URL(href, location.href).pathname; } catch (e) {}
    const m = path.match(/^\/in\/([^/?#]+)/);
    if (!m) return null;
    try { return decodeURIComponent(m[1]); } catch (e) { return m[1]; }
  };
  const isUser = (href, username) =>
    (slugOf(href) || '').toLowerCase() === username.toLowerCase();
  const named = (el) => label(el) || text(el);
"""
)

# Click Accept on an incoming-request profile whose top card matches the
# structural fingerprint (``findIncomingActionRow``): Accept, Ignore and More.
# The row's two action buttons are told apart by ``tellApart``, never by their
# position alone: clicking the other one would silently and irreversibly
# Ignore the request. Returns true iff Accept was clicked; the caller verifies.
CLICK_INCOMING_ACCEPT_JS = (
    r"""
(() => {
"""
    + _FIND_INCOMING_ACTION_ROW_FN_JS
    + _DOM_HELPERS_JS
    + _INVITE_HELPERS_JS
    + r"""
  const main = document.querySelector('main');
  if (!main) return false;
  const row = findIncomingActionRow(main);
  if (!row) return false;
  const pair = tellApart(actionButtons(row), 0);
  if (!pair) return false;
  pair.accept.click();
  return true;
})
"""
)


# LinkedIn's profile redesign (measured live 2026-11-24) no longer links
# Connect to ``/preload/custom-invite/``: the top-card Connect is an
# ``<a href="/in/USER/">`` and, on Follow-first profiles, the same control sits
# as a ``[role="menuitem"]`` in the More menu (a portal outside ``<main>``).
# The structural signals above therefore never see an invite anchor, read the
# Connect anchor as Pending, and read every redesigned card as Pending (its
# notification bell is a labelled anchor). These two probes settle those cases
# from the page's props (``profileAction``, ``memberDistance``), never from a
# label: Connect is the control whose props carry ``connectActor``, Pending
# the one carrying ``withdrawInvitation``, and a connection is a page whose
# profile-view event says ``networkDistance`` 1 (measured live 2026-12-05 on
# connected, pending, 2nd- and 3rd-degree profiles). A page without props for
# its controls answers ``read: false``, and the structural answer stands.
_RELATIONSHIP_HELPERS_JS = (
    _DOM_HELPERS_JS
    + _PAGE_PROPS_JS
    + r"""
  const pointsAtUser = (el, username) => {
    const href = el.getAttribute && el.getAttribute('href');
    if (!href) return false;
    let decoded = href;
    try { decoded = decodeURIComponent(href); } catch (e) {}
    return decoded.toLowerCase().includes(`/in/${username.toLowerCase()}`);
  };
  // A menu item's props sit on the item or on the control inside it.
  const controlOf = (item) =>
    item.hasAttribute('componentkey') ? item : item.querySelector('[componentkey]');
"""
)

# Top card only: the section holding this member's contact-info link, or the
# first <section> of <main> (the same scope the incoming-request fingerprint
# uses); shown controls only, so the hidden sticky-header duplicate and the
# sidebar's Connect for other members never count. An anchor must point back
# at this member. ``read`` says the page carries props for the card's
# controls, so that no Connect and no Pending mean none is offered.
TOP_CARD_ACTIONS_JS = (
    r"""
((username) => {
"""
    + _RELATIONSHIP_HELPERS_JS
    + r"""
  const main = document.querySelector('main');
  if (!main) return null;
  const contact = [...main.querySelectorAll('a[href*="/overlay/contact-info"]')]
    .find((a) => pointsAtUser(a, username));
  const scope = (contact && contact.closest('section')) ||
    main.querySelector('section') || main.firstElementChild || main;
  let connect = false;
  let pending = false;
  let read = false;
  for (const el of scope.querySelectorAll('a, button, [role="button"]')) {
    if (!isVisible(el)) continue;
    if (el.tagName === 'A' && !pointsAtUser(el, username)) continue;
    const action = profileAction(el);
    if (action !== null) read = true;
    if (action === 'withdraw') pending = true;
    else if (action === 'connect') connect = true;
  }
  const connected = memberDistance() === 1;
  return { connect, pending, connected, read, by: 'page_data' };
})
"""
)

# The More menu that is open right now, provided it belongs to this member:
# every item of the profile's More menu links back to /in/USER/ (Report,
# Block, "Send profile in a message"), which a menu opened anywhere else does
# not. Connect is an item whose props carry ``connectActor`` or that links to
# this member's custom-invite deeplink, Pending one carrying
# ``withdrawInvitation``; ``connected`` is the page's network distance, since
# the menu's Remove connection carries no action of its own until clicked.
MENU_ACTIONS_JS = (
    r"""
((username) => {
"""
    + _RELATIONSHIP_HELPERS_JS
    + r"""
  const safe = CSS.escape(username);
  const inviteSel = `a[href*="/preload/custom-invite/?vanityName=${safe}"]`;
  let connect = false;
  let pending = false;
  let menus = 0;
  for (const menu of document.querySelectorAll('[role="menu"]')) {
    if (!isVisible(menu)) continue;
    const anchors = [...menu.querySelectorAll('a[href]')];
    if (!anchors.some((a) => pointsAtUser(a, username))) continue;
    menus += 1;
    for (const item of menu.querySelectorAll('[role="menuitem"]')) {
      const action = profileAction(controlOf(item));
      if (action === 'withdraw') pending = true;
      else if (action === 'connect' || item.matches(inviteSel) ||
        !!item.querySelector(inviteSel)) connect = true;
    }
  }
  const connected = memberDistance() === 1;
  return { connect, pending, connected, menus };
})
"""
)


# Incoming invitations (measured live 2026-11-26). A profile with an incoming
# invitation shows Accept and Ignore in its top card, next to a More button.
# The received-invitations manager lists one row per invitation
# (``[role="listitem"][componentkey^="urn:li:invitation:"]``) with the
# sender's /in/ link, Ignore first and Accept second. Which button is which is
# decided by ``tellApart`` above, never by a label.
#
# The Accept / Ignore pair in a profile's top card, and optionally a click on
# one of them. The top card is the section holding this member's contact-info
# link (a URL pattern); without one, main's first section as before. The pair
# is a shown button the page's props bind to Accept and one bound to Ignore.
# The top card repeats both in a sticky header; every copy acts on the same
# invitation, so in a card placed by its contact-info link the first shown
# copy of each is used (a hidden one only when none is shown), and elsewhere
# exactly one shown pair must exist.
# A top card without such props falls back to the structural fingerprint.
# ``found`` says the card offers an invitation at all, usable or not.
INCOMING_TOP_CARD_JS = (
    r"""
((args) => {
"""
    + _FIND_INCOMING_ACTION_ROW_FN_JS
    + _DOM_HELPERS_JS
    + _INVITE_HELPERS_JS
    + r"""
  const main = document.querySelector('main');
  if (!main) return null;
  const contact = [...main.querySelectorAll('a[href*="/overlay/contact-info"]')]
    .find((a) => isUser(a.getAttribute('href'), args.username));
  const scope = (contact && contact.closest('section')) ||
    main.querySelector('section') || main.firstElementChild || main;
  const bound = [...scope.querySelectorAll('button')]
    .map((b) => ({ b, kind: inviteeAction(b) }))
    .filter((x) => x.kind === 'accept' || x.kind === 'ignore');
  const shown = bound.filter((x) => isVisible(x.b));
  const pool = shown.length || !contact ? shown : bound;
  const accepts = pool.filter((x) => x.kind === 'accept');
  const ignores = pool.filter((x) => x.kind === 'ignore');
  let chosen = null;
  let row = null;
  // Every copy in this member's own top card acts on the same invitation, so
  // the first of each will do there; elsewhere only a single pair counts.
  const single = accepts.length === 1 && ignores.length === 1;
  if (accepts.length && ignores.length && (single || contact)) {
    chosen = { accept: accepts[0].b, ignore: ignores[0].b, by: 'page_data' };
  } else if (!bound.length) {
    row = findIncomingActionRow(main, scope);
    if (row) chosen = tellApart(actionButtons(row), 0);
  }
  let clicked = false;
  if (chosen && (args.click === 'accept' || args.click === 'ignore')) {
    (args.click === 'accept' ? chosen.accept : chosen.ignore).click();
    clicked = true;
  }
  // A fingerprint row whose buttons the page's props bind to something else
  // (Follow, Message) is not an invitation.
  const offered = !!row && !actionButtons(row).some((b) => inviteeAction(b) === 'other');
  return {
    found: bound.length > 0 || offered,
    usable: !!chosen,
    clicked,
    by: chosen ? chosen.by : '',
    accept: chosen ? named(chosen.accept) : '',
    ignore: chosen ? named(chosen.ignore) : '',
  };
})
"""
)

#: One page script on the invitation manager. A list read runs dozens of
#: them, and a renderer busy with a long list can leave one unanswered, which
#: the driver would wait on until the tool timeout cut the whole call off with
#: nothing to say. Long enough for a row scan of a few hundred rows.
_MANAGER_SCRIPT_SECONDS = 20.0
#: Kept back from the tool timeout for the profile reads and checks after the
#: manager: 40 seconds, or a quarter of a timeout too short to spare that.
_MANAGER_RESERVE_SECONDS = 40.0


def invitation_manager_budget() -> float:
    """Seconds from the start of a call until its manager work must stop.

    Always inside the tool timeout, so a long list returns its partial page
    instead of being cancelled with nothing.
    """
    timeout = get_config().server.tool_timeout_seconds
    return max(timeout * 0.75, timeout - _MANAGER_RESERVE_SECONDS)


#: Invitations one list call returns unless asked for more. The manager loads
#: ten rows per scroll and a long list costs about a second per scroll, so a
#: page of this size answers in seconds where the whole list of a few hundred
#: took a minute and a quarter of a megabyte, long enough for a client to give
#: up on it.
DEFAULT_INVITATION_PAGE = 25


RECEIVED_INVITATIONS_URL = (
    "https://www.linkedin.com/mynetwork/invitation-manager/received/"
)
_RECEIVED_ROW_SELECTOR = 'main [role="listitem"][componentkey^="urn:li:invitation:"]'

# Every invitation row loaded so far, read structurally: the row's invitation
# URN, the sender's /in/ link, the name in that link's <strong>, the blocks
# after the name line (headline; the mutual-connections line is the one with
# the avatar stack), and the note in the row's expandable text box. Plus the
# count LinkedIn prints on the "All" filter, from its URL.
RECEIVED_ROWS_JS = (
    r"""
(() => {
"""
    + _DOM_HELPERS_JS
    + _INVITE_HELPERS_JS
    + r"""
  const rows = [...document.querySelectorAll('"""
    + _RECEIVED_ROW_SELECTOR
    + r"""')];
  const out = rows.map((row) => {
    const box = row.closest('[componentkey^="invitation_manager_row_"]') || row;
    const anchors = [...row.querySelectorAll('a[href]')];
    const profile = anchors.find((a) => slugOf(a.getAttribute('href')));
    const nameLink = anchors.find((a) => a.querySelector('strong')) ||
      anchors.find((a) => text(a));
    const strong = nameLink && nameLink.querySelector('strong');
    const name = strong ? text(strong) : nameLink ? text(nameLink) : '';
    const line = nameLink && nameLink.closest('p');
    const blocks = line ? [...line.parentElement.children].filter((e) => e !== line) : [];
    const headline = blocks.find((b) => !b.querySelector('ul'));
    const mutual = blocks.find((b) => b.querySelector('ul'));
    let message = '';
    const note = box.querySelector('[data-testid="expandable-text-box"]');
    if (note) {
      const copy = note.cloneNode(true);
      copy.querySelectorAll('button').forEach((b) => b.remove());
      copy.querySelectorAll('br').forEach((br) => br.replaceWith('\n'));
      message = (copy.textContent || '')
        .replace(/[ \t ]+/g, ' ')
        .replace(/ *\n */g, '\n')
        .trim();
    }
    return {
      urn: row.getAttribute('componentkey') || '',
      href: profile ? profile.href : anchors[0] ? anchors[0].href : '',
      username: profile ? slugOf(profile.getAttribute('href')) : null,
      name,
      headline: headline ? text(headline) : '',
      mutual: mutual ? text(mutual) : '',
      message,
    };
  });
  const all = document.querySelector('main a[href*="/invitation-manager/received/ALL"]');
  const digits = all ? (text(all).match(/\d[\d,.  ]*/) || [''])[0] : '';
  const total = digits.replace(/\D/g, '');
  return { rows: out, total: total ? Number(total) : null };
})
"""
)

# One member's row in the invitation manager, and optionally a click on its
# Accept or Ignore. The row is matched by the exact /in/ identifier of its
# link, and its two action buttons must be told apart (``tellApart``; the
# manager puts Accept last).
RECEIVED_ROW_ACTION_JS = (
    r"""
((args) => {
"""
    + _DOM_HELPERS_JS
    + _INVITE_HELPERS_JS
    + r"""
  const rows = [...document.querySelectorAll('"""
    + _RECEIVED_ROW_SELECTOR
    + r"""')];
  const row = rows.find((r) =>
    [...r.querySelectorAll('a[href]')].some((a) => isUser(a.getAttribute('href'), args.username))
  );
  if (!row) return { found: false, usable: false, clicked: false, rows: rows.length };
  const box = row.closest('[componentkey^="invitation_manager_row_"]') || row;
  const pair = tellApart(actionButtons(box), 1);
  const usable = !!pair;
  let clicked = false;
  if (usable && (args.click === 'accept' || args.click === 'ignore')) {
    const target = args.click === 'accept' ? pair.accept : pair.ignore;
    target.scrollIntoView({ block: 'center' });
    target.click();
    clicked = true;
  }
  return {
    found: true,
    usable,
    clicked,
    by: usable ? pair.by : '',
    accept: usable ? named(pair.accept) : '',
    ignore: usable ? named(pair.ignore) : '',
    rows: rows.length,
  };
})
"""
)

# Bring the next page of invitations: the list grows when its end scrolls
# into view. <main> is the scroller in this layout; the window is scrolled
# too in case a later one moves it back. Returns how many rows are loaded.
SCROLL_RECEIVED_JS = (
    r"""
(() => {
  const rows = document.querySelectorAll('"""
    + _RECEIVED_ROW_SELECTOR
    + r"""');
  if (rows.length) rows[rows.length - 1].scrollIntoView({ block: 'end' });
  const main = document.querySelector('main');
  if (main) main.scrollTop = main.scrollHeight;
  window.scrollTo(0, document.scrollingElement.scrollHeight);
  return rows.length;
})
"""
)

COUNT_RECEIVED_JS = (
    r"""
(() => document.querySelectorAll('"""
    + _RECEIVED_ROW_SELECTOR
    + r"""').length)
"""
)


@dataclass(frozen=True)
class InvitationButtons:
    """One incoming invitation's Accept / Ignore pair as a page shows it.

    ``found``: the pair is there. ``usable``: which is which is known.
    ``by``: what told them apart, ``"page_data"`` (the page's own props) or
    ``"layout"`` (emphasis and position agreeing). ``clicked``: the requested
    one was clicked. ``accept`` / ``ignore``: their labels, for display only.
    ``complete``: False when
    a search of the invitation manager ran out of time before its end.
    ``read``: the page answered at all; an unread page is not one without
    an invitation.
    """

    found: bool = False
    usable: bool = False
    clicked: bool = False
    by: str = ""
    accept: str = ""
    ignore: str = ""
    complete: bool = True
    read: bool = True

    @classmethod
    def from_page(cls, data: Any) -> InvitationButtons:
        if not isinstance(data, dict):
            return cls(read=False)
        return cls(
            found=bool(data.get("found")),
            usable=bool(data.get("usable")),
            clicked=bool(data.get("clicked")),
            by=str(data.get("by") or ""),
            accept=str(data.get("accept") or ""),
            ignore=str(data.get("ignore") or ""),
        )


def invitation_sent_at(urn: str) -> str | None:
    """When an invitation was created, from its URN, as ISO 8601 UTC.

    LinkedIn's ids are time-ordered: the bits above the low 22 are the
    creation time in milliseconds since the Unix epoch (the received list is
    in descending id order, and the newest id read live on 2026-11-26 decoded
    to half an hour before the read). The list itself prints no date. None
    when the id is missing or decodes to an implausible time.
    """
    tail = urn.rsplit(":", 1)[-1]
    if not tail.isdigit():
        return None
    ms = int(tail) >> 22
    when = datetime.fromtimestamp(ms / 1000, tz=timezone.utc)
    if not 2003 <= when.year <= datetime.now(timezone.utc).year + 1:
        return None
    return when.isoformat(timespec="seconds").replace("+00:00", "Z")


def _connection_result(
    url: str,
    status: str,
    message: str,
    *,
    note_sent: bool = False,
    profile: str = "",
) -> dict[str, Any]:
    """Build a structured response for a profile connection attempt."""
    result: dict[str, Any] = {
        "url": url,
        "status": status,
        "message": message,
        "note_sent": note_sent,
    }
    if profile:
        result["profile"] = profile
    return result


# One main-profile read of one member, by username. The person workflow owns
# that read and this one only ever needs its ``main_profile`` text, so the
# borrow is a callable rather than the reader: this module never learns what
# the facade is, and the day the read moves again only the wiring does.
ReadMainProfile = Callable[[str], Awaitable[dict[str, Any]]]


# LinkedIn can hide the Pending control inside the profile's More menu: when
# the top card carries Message plus a recruiter action, there is no labeled
# Pending anchor in the action root, and the structural signals read as
# ``already_connected`` for a 2nd-degree profile with an invitation
# outstanding. The sent-invitations page lists every outstanding invitation
# with an anchor to the invitee's ``/in/{username}/`` profile, which is a URL
# pattern and so locale-independent. It shows the most recent invitations, so
# an older outstanding one can be missed; a miss keeps the prior state.
SENT_INVITATIONS_URL = "https://www.linkedin.com/mynetwork/invitation-manager/sent/"
# The connections list, newest first, links every connection card to the
# member's ``/in/{username}/`` profile (measured live 2026-12-05): the same
# URL-pattern lookup confirms an accepted invitation in any UI language, where
# the More menu's "Remove connection" can only be read in English.
CONNECTIONS_URL = "https://www.linkedin.com/mynetwork/invite-connect/connections/"
_SENT_INVITATION_ANCHOR_SELECTOR = 'main a[href*="/in/"]'
INVITATION_PENDING_JS = r"""
((username) => {
  const safe = CSS.escape(username);
  return !!document.querySelector(`main a[href*="/in/${safe}/"]`);
})
"""


class ConnectionActions:
    """Send, accept and probe invitations for one LinkedIn member."""

    def __init__(
        self,
        session: PageSession,
        navigator: PageNavigator,
        read_main_profile: ReadMainProfile,
    ):
        self._session = session
        #: When the current call's manager work must stop; set on opening it.
        self._manager_deadline: float | None = None
        self._navigator = navigator
        self._read_main_profile = read_main_profile

    async def _dialog_is_open(self, *, timeout: int = 1000) -> bool:
        """Return whether a dialog is currently open (structural check)."""
        locator = self._session.page.locator(_DIALOG_SELECTOR)
        try:
            if await locator.count() == 0:
                return False
            await locator.first.wait_for(state="visible", timeout=timeout)
            return True
        except Exception:
            return False

    async def _click_dialog_primary_button(self, *, timeout: int = 5000) -> bool:
        """Click the last (primary/Send) button in the open dialog.

        LinkedIn consistently places the primary action as the last button.
        Returns False (rather than raising) when the click is intercepted or
        times out, so callers can fall back to a keyboard submit.
        """
        buttons = self._session.page.locator(
            f"{_DIALOG_SELECTOR} button, {_DIALOG_SELECTOR} [role='button']"
        )
        count = await buttons.count()
        if count == 0:
            return False
        try:
            async with linkedin_element(
                buttons.nth(count - 1), timeout=timeout
            ) as button:
                await button.click(timeout=timeout)
            return True
        except OffLinkedInLandingError:
            raise
        except Exception:
            logger.debug("Primary dialog button click failed", exc_info=True)
            return False

    async def _fill_dialog_textarea(self, value: str, *, timeout: int = 5000) -> bool:
        """Fill the first textarea inside the open dialog (structural)."""
        locator = self._session.page.locator(_DIALOG_TEXTAREA_SELECTOR).first
        try:
            if await self._session.page.locator(_DIALOG_TEXTAREA_SELECTOR).count() == 0:
                return False
            async with linkedin_element(locator, timeout=timeout) as textarea:
                await textarea.fill(value, timeout=timeout)
            return True
        except OffLinkedInLandingError:
            raise
        except Exception:
            logger.debug("Invite note fill failed", exc_info=True)
            return False

    async def _press_escape(self) -> None:
        """Press Escape in the current document, and only if it is LinkedIn's.

        Never through `page.keyboard`, which delivers to whatever document is
        current: a portal that replaced the page runs its own key handlers on
        it. Pressed on the handle of the element that has focus, or the body
        when nothing does: a handle press focuses its element first, so
        pressing on the body would take focus from a dialog whose own handler
        listens for Escape whenever the body can be focused. A document
        replaced after the check detaches the handle and fails the press
        instead of receiving it.

        Raises:
            OffLinkedInLandingError: When the current document is not LinkedIn's.
        """
        focused = await self._session.page.evaluate_handle(
            "() => document.activeElement || document.body"
        )
        element = focused.as_element()
        if element is None:
            await focused.dispose()
            async with linkedin_element(self._session.page.locator("body")) as body:
                await body.press("Escape")
            return
        async with linkedin_handle(element) as target:
            await target.press("Escape")

    async def _dismiss_dialog(self) -> None:
        """Dismiss any open dialog via Escape key (structural)."""
        await self._press_escape()
        try:
            await self._session.page.wait_for_selector(
                _DIALOG_SELECTOR, state="hidden", timeout=3000
            )
        except PlaywrightTimeoutError:
            pass

    async def _get_premium_upsell_message(self, *, timeout: int = 2500) -> str | None:
        """Return the raw LinkedIn Premium upsell dialog text when visible.

        LinkedIn intercepts invite-with-note flows with an upsell modal when
        the free personalized-note quota is exhausted. The detector itself is
        locale-independent: the modal links to ``/premium/...``. The returned
        message is the dialog text as rendered by LinkedIn, not a synthesized
        explanation.
        """
        locator = self._session.page.locator(_DIALOG_PREMIUM_LINK_SELECTOR).first
        try:
            await locator.wait_for(state="visible", timeout=timeout)
        except PlaywrightTimeoutError:
            return None
        except Exception:
            try:
                if not await locator.is_visible():
                    return None
            except Exception:
                return None

        try:
            message = await self._session.run_on_linkedin(
                """() => {
                    const link = document.querySelector(
                        'dialog[open] a[href*="/premium/"], [role="dialog"] a[href*="/premium/"]'
                    );
                    const dialog = link?.closest('dialog,[role="dialog"]');
                    return dialog?.innerText || dialog?.textContent || link?.innerText || '';
                }"""
            )
            if isinstance(message, str) and message.strip():
                return message.strip()
        except OffLinkedInLandingError:
            raise
        except Exception:
            logger.debug("Could not read Premium upsell dialog text", exc_info=True)

        # The snapshot above can fail because the page left mid-read, and then
        # neither the link nor the bare fact of a dialog is LinkedIn's. Both
        # are taken only from a page that still is.
        try:
            async with linkedin_element(locator, timeout=timeout) as link:
                link_text = await link.inner_text()
            if link_text.strip():
                return link_text.strip()
        except OffLinkedInLandingError:
            raise
        except Exception:
            pass
        raise_if_off_linkedin(self._session.page.url)
        return "LinkedIn Premium upsell modal detected."

    async def _open_more_menu(self) -> bool:
        """Open the profile's More (three-dot) menu in a locale-independent way.

        Locates the More button structurally as ``actionRoot
        button[aria-expanded]`` — the action-root walk discriminates the
        profile More button from any other More-labelled buttons elsewhere
        on the page (notably the video-player More on profiles with
        background videos), and ``aria-expanded`` distinguishes the menu
        opener from primary action buttons (which carry ``aria-label``
        instead). Returns True iff the click landed and a ``[role='menu']``
        became visible. The caller is expected to follow up with
        ``_read_action_signals`` to scan the now-rendered menu items for
        the vanityName invite anchor; this helper does not classify menu
        contents itself.
        """
        try:
            clicked = await self._session.run_on_linkedin(OPEN_MORE_BUTTON_JS)
        except OffLinkedInLandingError:
            raise
        except Exception:
            logger.debug("More button click via JS failed", exc_info=True)
            return False
        if not clicked:
            return False
        # Any visible menu, not the first in the document: profiles with a
        # video post render the player's hidden settings menus earlier in the
        # DOM, and waiting on those timed out with the More menu already open
        # (measured live 2026-11-24).
        try:
            await self._session.page.wait_for_selector(
                "[role='menu'] >> visible=true", timeout=3000
            )
            return True
        except PlaywrightTimeoutError:
            logger.debug("More menu did not appear after click")
            return False

    async def _read_top_card_actions(self, username: str) -> dict[str, bool]:
        """Return ``{"connect", "pending", "connected", "read"}`` from the
        page's props for the top card (see ``TOP_CARD_ACTIONS_JS``).

        ``read`` is False when the probe could not run, found no top card, or
        the page carries no props for the card's controls, so its silence
        says nothing.
        """
        try:
            data = await self._session.run_on_linkedin(TOP_CARD_ACTIONS_JS, username)
        except OffLinkedInLandingError:
            raise
        except Exception:
            logger.debug("Top-card action probe failed", exc_info=True)
            data = None
        if not isinstance(data, dict):
            data = {}
        return {
            "connect": bool(data.get("connect")),
            "pending": bool(data.get("pending")),
            "connected": bool(data.get("connected")),
            "read": data.get("read") is True,
        }

    async def _read_more_menu(self, username: str) -> dict[str, bool] | None:
        """Open the top card's More menu, classify it, and close it again.

        Returns ``{"connect", "pending", "connected"}`` for the menu that
        belongs to ``username``, or None when the menu did not open or no
        open menu links back to the member.
        """
        if not await self._open_more_menu():
            return None
        try:
            data = await self._session.run_on_linkedin(MENU_ACTIONS_JS, username)
        except OffLinkedInLandingError:
            raise
        except Exception:
            logger.debug("More-menu action probe failed", exc_info=True)
            data = None
        try:
            await self._press_escape()
        except OffLinkedInLandingError:
            raise
        except Exception:
            logger.debug("Escape after More-menu probe failed", exc_info=True)
        if not isinstance(data, dict) or not data.get("menus"):
            return None
        return {
            "connect": bool(data.get("connect")),
            "pending": bool(data.get("pending")),
            "connected": bool(data.get("connected")),
        }

    async def _connect_still_offered(
        self, username: str, signals: ActionSignals, via: str | None
    ) -> bool:
        """Whether the re-read profile still offers Connect after a send."""
        if signals.has_invite_anchor:
            return True
        card = await self._read_top_card_actions(username)
        if card["pending"]:
            return False
        if card["connect"]:
            return True
        if via == "more_menu":
            menu = await self._read_more_menu(username)
            return bool(menu and menu["connect"] and not menu["pending"])
        return False

    async def _send_landed(
        self, username: str, signals: ActionSignals, via: str | None
    ) -> bool:
        """Whether a re-read profile proves a just-sent invitation landed.

        Connect no longer offered is not enough on its own: a top-card read
        that failed, or a More menu that would not open, offers no Connect
        either. Only a pending or accepted invitation is evidence: a Pending
        control or a network distance of 1 in the page's props or, on a card whose Connect was found
        through its props (``via``), the More menu or the sent-invitations
        list. The structural Pending is evidence only on the card that
        linked Connect to the invite deeplink: the redesigned card has a
        labelled anchor (the notification bell) on every profile, so there it
        reads Pending whether or not anything was sent.
        """
        if await self._connect_still_offered(username, signals, via):
            return False
        card = await self._read_top_card_actions(username)
        # Pending, or already accepted: the member may accept before the
        # re-read, and then the sent list no longer has the invitation.
        if card["pending"] or card["connected"]:
            return True
        if via is None:
            return connection.detect_connection_state(signals) in (
                "pending",
                "already_connected",
            )
        if via == "more_menu":
            menu = await self._read_more_menu(username)
            if menu and (menu["pending"] or menu["connected"]):
                return True
        return await self._invitation_is_pending(username)

    async def _click_incoming_accept(self) -> bool:
        """Click Accept on an incoming-request profile, locale-independently.

        Delegates to ``CLICK_INCOMING_ACCEPT_JS``: the click fires only
        when the full incoming-row fingerprint matches and its two action
        buttons are told apart without words (the page's props, or emphasis
        and position agreeing). Clicking the other button would silently and
        irreversibly Ignore the request; the strict fingerprint, the refusal
        on any doubt and the caller's verify-after-click are the mitigations.
        Returns True iff the click landed.
        """
        try:
            return bool(await self._session.run_on_linkedin(CLICK_INCOMING_ACCEPT_JS))
        except OffLinkedInLandingError:
            raise
        except Exception:
            logger.debug("Incoming accept click via JS failed", exc_info=True)
            return False

    async def _invitation_is_pending(self, username: str) -> bool:
        """Report whether the sent-invitations page lists an invitation to
        ``username``.

        Used only to settle ``already_connected``, whose structural signals
        cannot tell a 1st-degree connection from a pending invitation whose
        Pending control sits in the More menu. Any failure to read the page
        reports False so the caller keeps its structural answer.
        """
        return await self._page_lists_member(SENT_INVITATIONS_URL, username)

    async def _listed_as_connection(self, username: str) -> bool:
        """Whether the connections list links to ``username``; False on any
        failure to read it."""
        return await self._page_lists_member(CONNECTIONS_URL, username)

    async def _page_lists_member(self, url: str, username: str) -> bool:
        """Open a member list and report whether it links to ``username``."""
        try:
            await self._navigator._navigate_to_page(url)
            try:
                await self._session.page.wait_for_selector(
                    _SENT_INVITATION_ANCHOR_SELECTOR, timeout=5000
                )
            except PlaywrightTimeoutError:
                return False
            return bool(
                await self._session.run_on_linkedin(INVITATION_PENDING_JS, username)
            )
        except OffLinkedInLandingError:
            raise
        except Exception:
            logger.debug("Member list check failed: %s", url, exc_info=True)
            return False

    async def _incoming_on_top_card(
        self, username: str, click: str | None = None
    ) -> InvitationButtons:
        """Read the profile top card's Accept / Ignore pair; click one if asked.

        ``click`` is ``"accept"``, ``"ignore"`` or None (read only).
        """
        try:
            data = await self._session.run_on_linkedin(
                INCOMING_TOP_CARD_JS, {"username": username, "click": click}
            )
        except OffLinkedInLandingError:
            raise
        except Exception:
            logger.debug("Top-card invitation probe failed", exc_info=True)
            data = None
        return InvitationButtons.from_page(data)

    async def _on_manager(self, script: str, arg: Any = None) -> Any:
        """Run *script* on the invitation manager, bounded.

        Raises:
            PageReadError: when the page did not answer in time.
        """
        limit = _MANAGER_SCRIPT_SECONDS
        if self._manager_deadline is not None:
            limit = min(limit, max(1.0, self._manager_deadline - time.monotonic()))
        try:
            return await asyncio.wait_for(
                self._session.run_on_linkedin(script, arg), timeout=limit
            )
        except TimeoutError:
            raise PageReadError(
                "The invitation manager stopped responding "
                f"(no answer within {limit:.0f}s). Nothing was clicked; try again."
            ) from None

    async def _open_received_invitations(self, *, deadline: float) -> bool:
        """Open the received-invitations manager; True once a row is shown.

        *deadline* also bounds every page script of the manager work that
        follows (see ``_on_manager``).
        """
        self._manager_deadline = deadline
        await self._navigator._navigate_to_page(
            RECEIVED_INVITATIONS_URL, deadline=deadline
        )
        try:
            await self._session.page.wait_for_selector(
                _RECEIVED_ROW_SELECTOR,
                timeout=max(1000, min(10000, (deadline - time.monotonic()) * 1000)),
            )
            return True
        except PlaywrightTimeoutError:
            return False

    async def _read_received_rows(self) -> dict[str, Any]:
        data = await self._on_manager(RECEIVED_ROWS_JS)
        if not isinstance(data, dict):
            return {"rows": [], "total": None}
        rows = [r for r in data.get("rows") or [] if isinstance(r, dict)]
        return {"rows": rows, "total": data.get("total")}

    async def _load_more_received(
        self, loaded: int, *, deadline: float, wait: float = 3.0
    ) -> int:
        """Scroll the list's end into view and wait up to ``wait`` seconds, and
        never past *deadline*, for more rows. Returns the number of rows
        loaded afterwards."""
        await self._on_manager(SCROLL_RECEIVED_JS)
        end = min(time.monotonic() + wait, deadline)
        count = loaded
        while time.monotonic() < end:
            await asyncio.sleep(0.3)
            answer = await self._on_manager(COUNT_RECEIVED_JS)
            count = answer if isinstance(answer, int) else loaded
            if count > loaded:
                break
        return count

    async def _incoming_in_manager(
        self,
        username: str,
        click: str | None = None,
        *,
        deadline: float,
    ) -> InvitationButtons:
        """Find ``username``'s row in the received-invitations manager, loading
        more rows until it shows up, the list ends or *deadline* passes; click
        its Accept or Ignore if asked.

        A list that never showed a row says nothing about this member unless
        LinkedIn's own count says the list is empty, so it answers
        ``complete=False`` rather than "not there"."""
        if not await self._open_received_invitations(deadline=deadline):
            data = await self._read_received_rows()
            return InvitationButtons(complete=data["total"] == 0)
        stalls = 0
        while True:
            data = await self._on_manager(
                RECEIVED_ROW_ACTION_JS, {"username": username, "click": click}
            )
            row = InvitationButtons.from_page(data)
            if row.found:
                return row
            if time.monotonic() > deadline:
                return InvitationButtons(complete=False)
            loaded = int(data.get("rows") or 0) if isinstance(data, dict) else 0
            if await self._load_more_received(loaded, deadline=deadline) > loaded:
                stalls = 0
            else:
                stalls += 1
                if stalls >= 3:
                    return row

    async def _is_connected(self, username: str) -> bool:
        """Whether the loaded profile shows a 1st-degree connection: the
        structural Message-only top card, or a network distance of 1 in the
        page's profile-view event."""
        signals = await self._read_action_signals(username)
        if connection.detect_connection_state(signals) == "already_connected":
            return True
        return (await self._read_top_card_actions(username))["connected"]

    async def _accept_incoming(
        self, username: str, url: str, page_text: str, *, deadline: float
    ) -> dict[str, Any]:
        """Accept ``username``'s invitation and verify the connection.

        On the profile's top card first (see ``INCOMING_TOP_CARD_JS``), or the
        structural fingerprint when the card carries no props for its buttons.
        A pair that cannot be told apart is accepted in the invitation manager
        instead; a fingerprint click that fails is reported, and nothing else
        is tried, as before the redesign. Verified by re-reading the profile:
        the Accept / Ignore pair has gone and the card shows a 1st-degree
        connection (see ``_is_connected``), or, when the card cannot say so,
        the connections list links to the member.
        """
        probe = await self._incoming_on_top_card(username, click="accept")
        accepted_via = None
        if probe.clicked:
            accepted_via = "profile"
        elif not probe.found:
            if await self._click_incoming_accept():
                accepted_via = "profile"
        else:
            row = await self._incoming_in_manager(
                username,
                click="accept",
                deadline=deadline,
            )
            if row.clicked:
                accepted_via = "invitation_manager"
                await asyncio.sleep(2.0)
        if accepted_via is None:
            return _connection_result(
                url,
                "send_failed",
                "The profile shows an incoming invitation, but no Accept button "
                "could be identified or clicked. Nothing else was clicked.",
                profile=page_text,
            )
        logger.info("Clicked Accept for %s via %s", username, accepted_via)

        # LinkedIn propagates the accepted state asynchronously; an immediate
        # re-read can still render the old top card (observed live
        # 2026-06-11), so the check settles for a few seconds.
        verified_text = ""
        pair_gone = False
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(3.0)
            verified = await self._read_main_profile(username)
            verified_text = verified.get("sections", {}).get("main_profile", "")
            again = await self._incoming_on_top_card(username)
            if not again.read or again.found:
                continue
            pair_gone = True
            if await self._is_connected(username):
                # No profile text here: LinkedIn keeps rendering the old degree
                # ("2nd") in it for a while after the card itself has changed
                # (measured live 2026-11-26), which would contradict the status.
                result = _connection_result(
                    url,
                    "accepted",
                    "Connection request accepted: the Accept button is gone and "
                    "the profile shows a 1st-degree connection.",
                )
                result["accepted_via"] = accepted_via
                return result
        # The network distance can lag behind the accepted invitation, and the
        # redesigned card says "1st degree" structurally on no profile: the
        # connections list settles it.
        if pair_gone and await self._listed_as_connection(username):
            result = _connection_result(
                url,
                "accepted",
                "Connection request accepted: the Accept button is gone and "
                "the member is in your connections list.",
            )
            result["accepted_via"] = accepted_via
            return result
        return _connection_result(
            url,
            "send_failed",
            "Clicked Accept, but the profile did not show a 1st-degree "
            "connection afterwards. Check the profile before trying again.",
            profile=verified_text or page_text,
        )

    async def ignore_incoming_invitation(
        self, username: str, *, dry_run: bool = False
    ) -> dict[str, Any]:
        """Ignore (decline) ``username``'s incoming invitation.

        Uses the profile top card's Ignore (see ``INCOMING_TOP_CARD_JS``); when the
        profile does not show one, the member's row in the invitation
        manager. With ``dry_run`` the button is found and nothing is clicked.
        Verified by re-reading where it was clicked: the Accept / Ignore pair
        (or the row's buttons) must be gone.
        """
        deadline = time.monotonic() + invitation_manager_budget()
        username = normalize_person_identifier(username)
        url = person_profile_url(username, "/")
        await self._read_main_profile(username)

        def outcome(status: str, message: str, **extra: Any) -> dict[str, Any]:
            result: dict[str, Any] = {"url": url, "status": status, "message": message}
            result.update(extra)
            return result

        click = None if dry_run else "ignore"
        probe = await self._incoming_on_top_card(username, click=click)
        if probe.usable:
            if dry_run:
                return outcome(
                    "dry_run",
                    "Found the Ignore button on the profile; nothing was clicked.",
                    found_on="profile",
                    button=probe.ignore,
                )
            if probe.clicked:
                for attempt in range(3):
                    await asyncio.sleep(2.5 if not attempt else 3.0)
                    await self._read_main_profile(username)
                    again = await self._incoming_on_top_card(username)
                    if again.read and not again.found:
                        return outcome(
                            "ignored",
                            "Invitation ignored; the profile no longer shows it.",
                            ignored_via="profile",
                        )
                return outcome(
                    "ignore_unverified",
                    "Clicked Ignore on the profile, but it still shows the "
                    "invitation. Check LinkedIn before trying again.",
                    ignored_via="profile",
                )

        row = await self._incoming_in_manager(
            username,
            click=click,
            deadline=deadline,
        )
        if not row.found:
            if not row.complete:
                return outcome(
                    "unknown",
                    "The profile shows no incoming invitation and the invitation "
                    "manager could not be read to the end in time. Nothing was "
                    "clicked.",
                )
            return outcome(
                "no_incoming_invitation",
                "There is no incoming invitation from this person (not on the "
                "profile, not in the invitation manager). Nothing was clicked.",
            )
        if not row.usable:
            return outcome(
                "ignore_unavailable",
                "The invitation is listed, but its Ignore button could not be "
                "identified. Nothing was clicked.",
                found_on="invitation_manager",
            )
        if dry_run:
            return outcome(
                "dry_run",
                "Found the Ignore button in the invitation manager; nothing was "
                "clicked.",
                found_on="invitation_manager",
                button=row.ignore,
            )
        for attempt in range(3):
            await asyncio.sleep(2.5 if not attempt else 3.0)
            again = await self._on_manager(
                RECEIVED_ROW_ACTION_JS, {"username": username, "click": None}
            )
            if isinstance(again, dict) and not again.get("usable"):
                return outcome(
                    "ignored",
                    "Invitation ignored; the invitation manager no longer offers it.",
                    ignored_via="invitation_manager",
                )
        return outcome(
            "ignore_unverified",
            "Clicked Ignore in the invitation manager, but the row still offers "
            "Accept and Ignore. Check LinkedIn before trying again.",
            ignored_via="invitation_manager",
        )

    async def list_incoming_invitations(
        self,
        *,
        max_invitations: int | None = DEFAULT_INVITATION_PAGE,
        offset: int = 0,
        budget_seconds: float | None = None,
    ) -> dict[str, Any]:
        """Read one page of the received-invitations manager, newest first.

        Loads rows only until ``offset + max_invitations`` are on the page (all
        of them when ``max_invitations`` is None), so the first page costs a
        few seconds however long the list is. Read-only: scrolls and reads,
        clicks nothing. ``complete`` says the list's end was reached;
        ``next_offset`` is where the next page starts, or None at the end.
        """
        if budget_seconds is None:
            budget_seconds = invitation_manager_budget()
        offset = max(0, offset)
        wanted = None if max_invitations is None else offset + max_invitations
        deadline = time.monotonic() + budget_seconds
        url = RECEIVED_INVITATIONS_URL
        loaded_any = await self._open_received_invitations(deadline=deadline)
        seen: dict[str, dict[str, Any]] = {}
        total = None
        complete = False
        stalls = 0
        while True:
            data = await self._read_received_rows()
            total = data["total"] if data["total"] is not None else total
            for row in data["rows"]:
                key = str(row.get("urn") or row.get("href") or len(seen))
                seen.setdefault(key, row)
            if not loaded_any:
                complete = total == 0
                break
            if wanted is not None and len(seen) > wanted:
                break
            if time.monotonic() > deadline:
                break
            loaded = len(data["rows"])
            if await self._load_more_received(loaded, deadline=deadline) > loaded:
                stalls = 0
            else:
                stalls += 1
                if stalls >= 3:
                    complete = True
                    break

        rows = list(seen.values())
        page = rows[offset:wanted]
        more = len(rows) > (wanted if wanted is not None else len(rows)) or not complete
        invitations = []
        for row in page:
            urn = str(row.get("urn") or "")
            member = row.get("username") or None
            invitations.append(
                {
                    "name": str(row.get("name") or ""),
                    "username": member,
                    "profile_url": person_profile_url(member, "/")
                    if member
                    else str(row.get("href") or "") or None,
                    "headline": str(row.get("headline") or "") or None,
                    "mutual_connections": str(row.get("mutual") or "") or None,
                    "message": str(row.get("message") or "") or None,
                    "sent_at": invitation_sent_at(urn),
                    "invitation_id": urn.rsplit(":", 1)[-1] or None,
                }
            )
        next_offset = offset + len(invitations) if more and invitations else None
        result: dict[str, Any] = {
            "url": url,
            "offset": offset,
            "count": len(invitations),
            "next_offset": next_offset,
            "total_shown_by_linkedin": total,
            "complete": complete,
            "invitations": invitations,
        }
        if not loaded_any and total != 0:
            result["message"] = (
                "The invitation list did not load (no rows appeared); the "
                "result may be incomplete."
            )
        elif not complete and (wanted is None or len(rows) < wanted):
            result["message"] = (
                "Stopped at the time limit before this page was full; "
                f"call again with offset={next_offset} for the rest."
                if next_offset is not None
                else "Stopped at the time limit before reaching this page."
            )
        elif next_offset is not None:
            result["message"] = (
                f"More invitations follow; call again with offset={next_offset}."
            )
        return result

    async def _read_action_signals(self, username: str) -> ActionSignals:
        """Read locale-independent structural signals for a profile's
        relationship state.

        Detection uses URL patterns and ARIA attribute presence only — never
        text values — per the AGENTS.md LinkedIn Page Rules. The vanityName invite
        anchor is searched document-wide because LinkedIn renders the More
        menu's contents in a portal-mounted ``[role='menu']`` outside ``<main>``;
        the URL is uniquely scoped to the target user, so document-wide
        search introduces no false positives. The compose anchor used for
        action-root discovery is scoped to ``<main>`` to avoid the
        portal-rendered "Send profile in a message" anchor that appears
        inside the More menu after click.
        """
        data = await self._session.run_on_linkedin(ACTION_SIGNALS_JS, username)
        if not isinstance(data, dict):
            return ActionSignals(
                has_invite_anchor=False,
                has_compose_anchor_in_action_root=False,
                has_edit_intro_anchor=False,
                has_labeled_action_button=False,
                has_labeled_action_anchor=False,
                has_incoming_action_row=False,
            )
        return ActionSignals(
            has_invite_anchor=bool(data.get("hasInvite")),
            has_compose_anchor_in_action_root=bool(data.get("hasComposeInActionRoot")),
            has_edit_intro_anchor=bool(data.get("hasEditIntro")),
            has_labeled_action_button=bool(data.get("hasLabeledActionButton")),
            has_labeled_action_anchor=bool(data.get("hasLabeledActionAnchor")),
            has_incoming_action_row=bool(data.get("hasIncomingActionRow")),
        )

    async def _submit_invite_dialog(
        self, note: str | None
    ) -> tuple[bool, bool, str | None]:
        """Submit the invite dialog opened by the custom-invite deeplink.

        Returns ``(submitted, note_sent, note_limit_message)``.

        ``note_sent`` reports *delivery*, not textarea fill — it stays
        False on any failure path, including the Premium upsell that
        LinkedIn shows when the free personalized-note quota is exhausted.
        ``note_limit_message`` is the raw LinkedIn Premium dialog text when
        the upsell was detected; in that case ``submitted`` is False, the
        dialog is dismissed, and callers should surface that text directly.

        All interaction uses structural selectors and positional indexing
        — no localized text matching. Owns dialog cleanup: the dialog is
        dismissed on every failure path, callers must not dismiss again.
        """
        if not await self._dialog_is_open(timeout=5000):
            return False, False, None

        note_filled = False
        if note:
            textarea_count = await self._session.page.locator(
                _DIALOG_TEXTAREA_SELECTOR
            ).count()
            if textarea_count == 0:
                # Reveal the note textarea via the secondary action.
                # Two layouts are now in the wild and both place "Add a
                # note" at index ``btn_count - 2``:
                #   * Legacy invite dialog (3 buttons): dismiss, secondary
                #     "Add a note", primary "Send" -> nth(1) is secondary.
                #   * "Add a note to your invitation?" gating dialog (2
                #     buttons, rolled out 2026-05): "Add a note",
                #     "Send without a note" -> nth(0) is the only path
                #     that mounts the textarea. See issue #455.
                # If LinkedIn ever serves a 2-button dismiss/primary
                # no-note layout, the click below misroutes to dismiss;
                # the textarea-presence recheck via _fill_dialog_textarea
                # then fails and the caller returns connect_unavailable
                # without sending — the same outcome as today.
                buttons = self._session.page.locator(
                    f"{_DIALOG_SELECTOR} button, {_DIALOG_SELECTOR} [role='button']"
                )
                btn_count = await buttons.count()
                if btn_count >= 2:
                    async with linkedin_element(buttons.nth(btn_count - 2)) as add_note:
                        await add_note.click()
                    textarea_appeared = True
                    try:
                        await self._session.page.wait_for_selector(
                            _DIALOG_TEXTAREA_SELECTOR,
                            state="visible",
                            timeout=3000,
                        )
                    except PlaywrightTimeoutError:
                        logger.debug("Note textarea did not appear")
                        textarea_appeared = False
                    # ponytail: LinkedIn now renders a persistent Premium
                    # nudge banner on this step even when quota is NOT
                    # exhausted (observed: "3 personalized invitations
                    # remaining this month" alongside a live, fillable
                    # textarea). Bailing on banner presence alone false-
                    # positives on every note send. Only treat it as a
                    # real block when the textarea never mounted at all —
                    # the one case where LinkedIn actually replaces the
                    # note UI with the upsell instead of showing both.
                    if not textarea_appeared:
                        note_limit_message = await self._get_premium_upsell_message()
                        if note_limit_message is not None:
                            logger.info(
                                "Premium upsell blocked opening invite note editor"
                            )
                            await self._dismiss_dialog()
                            return False, False, note_limit_message

            note_filled = await self._fill_dialog_textarea(note)
            if not note_filled:
                # Same gate as the reveal step: the Premium nudge banner sits
                # beside a live textarea, so a failed fill is a quota block
                # only once no visible textarea is left. A count that fails
                # proves no absence, so it claims no block either: a false
                # block invites the caller to resend without the note.
                try:
                    textarea_visible = (
                        await self._session.page.locator(
                            f"{_DIALOG_TEXTAREA_SELECTOR} >> visible=true"
                        ).count()
                        > 0
                    )
                except Exception:
                    textarea_visible = True
                if textarea_visible:
                    logger.info(
                        "Invite note fill failed without evidence of a quota block"
                    )
                    await self._dismiss_dialog()
                    return False, False, None
                note_limit_message = await self._get_premium_upsell_message()
                if note_limit_message is not None:
                    logger.info("Premium upsell blocked filling invite note")
                    await self._dismiss_dialog()
                    return False, False, note_limit_message
                await self._dismiss_dialog()
                return False, False, None

        sent = await self._click_dialog_primary_button()
        if not sent:
            # Fallback: focus the primary button positionally so a subsequent
            # Enter targets it instead of a focused textarea (where Enter
            # would just insert a newline).
            buttons = self._session.page.locator(
                f"{_DIALOG_SELECTOR} button, {_DIALOG_SELECTOR} [role='button']"
            )
            btn_count = await buttons.count()
            if btn_count > 0:
                try:
                    # Through the handle, so Enter lands on this button in
                    # this document rather than on whatever holds focus.
                    async with linkedin_element(buttons.nth(btn_count - 1)) as button:
                        await button.press("Enter")
                    sent = not await self._dialog_is_open(timeout=2000)
                except OffLinkedInLandingError:
                    raise
                except Exception:
                    logger.debug("Keyboard submit fallback failed", exc_info=True)
            if not sent:
                # The Send click can also fail because LinkedIn swapped the
                # invite dialog for the Premium upsell at submit time — the
                # original primary button is then detached or pointer-event
                # covered, so the click raises or times out. Check for the
                # upsell here so we surface the raw note-limit message
                # instead of dismissing silently and returning
                # connect_unavailable.
                if note:
                    note_limit_message = await self._get_premium_upsell_message()
                    if note_limit_message is not None:
                        logger.info(
                            "Premium upsell modal intercepted invite submit click"
                        )
                        await self._dismiss_dialog()
                        return False, False, note_limit_message
                await self._dismiss_dialog()
                return False, False, None

        dialog_closed = True
        try:
            await self._session.page.wait_for_selector(
                _DIALOG_SELECTOR, state="hidden", timeout=5000
            )
        except PlaywrightTimeoutError:
            logger.debug("Invite dialog did not close after submit")
            dialog_closed = False

        # LinkedIn may swap the invite dialog for a Premium upsell when the
        # free note quota is exhausted, instead of closing it after Send —
        # the textarea was filled but the invite was not delivered, so
        # surface LinkedIn's raw dialog text. Gated on the dialog still
        # being open: the same benign nudge banner that can sit alongside a
        # live, fillable textarea (see the reveal-step fix above) can also
        # still be in the DOM for a moment right after a successful Send,
        # before it unmounts with the closing dialog. Checking unconditionally
        # here would report a genuinely delivered invite as blocked. A dialog
        # that failed to close is real evidence something went wrong; one
        # that closed on schedule is not, banner or no banner.
        if note and not dialog_closed:
            note_limit_message = await self._get_premium_upsell_message()
            if note_limit_message is not None:
                logger.info("Premium upsell modal intercepted invite submit")
                await self._dismiss_dialog()
                return False, False, note_limit_message

        return True, note_filled, None

    async def _probe_invite_note_limit(self) -> str | None:
        """Open the note editor only to read a Premium note-quota message.

        This is used when the profile did not expose the normal invite anchor.
        Navigating to the custom-invite deeplink and opening the note editor is
        non-destructive, but submitting would weaken the write gate for
        follow-only/unavailable profiles. Therefore this helper never clicks
        the primary Send button: it returns the raw LinkedIn Premium dialog
        text if LinkedIn shows it while opening the note editor, then
        dismisses the dialog.
        """
        if not await self._dialog_is_open(timeout=5000):
            return None
        note_limit_message = await self._get_premium_upsell_message(timeout=500)
        if note_limit_message is not None:
            await self._dismiss_dialog()
            return note_limit_message

        try:
            textarea_count = await self._session.page.locator(
                _DIALOG_TEXTAREA_SELECTOR
            ).count()
        except Exception:
            textarea_count = 0
        if textarea_count > 0:
            await self._dismiss_dialog()
            return None

        buttons = self._session.page.locator(
            f"{_DIALOG_SELECTOR} button, {_DIALOG_SELECTOR} [role='button']"
        )
        try:
            btn_count = await buttons.count()
        except Exception:
            btn_count = 0
        if btn_count >= 3:
            try:
                async with linkedin_element(buttons.nth(btn_count - 2)) as add_note:
                    await add_note.click()
            except OffLinkedInLandingError:
                raise
            except Exception:
                logger.debug("Could not open invite note editor", exc_info=True)
            try:
                await self._session.page.wait_for_selector(
                    _DIALOG_TEXTAREA_SELECTOR,
                    state="visible",
                    timeout=3000,
                )
            except PlaywrightTimeoutError:
                logger.debug("Note textarea did not appear during quota probe")

        note_limit_message = await self._get_premium_upsell_message()
        await self._dismiss_dialog()
        return note_limit_message

    async def connect_with_person(
        self,
        username: str,
        *,
        note: str | None = None,
    ) -> dict[str, Any]:
        """Send a LinkedIn connection request or accept an incoming one.

        Detection is locale-independent: classification uses URL patterns
        (vanityName invite anchor, edit-intro anchor) and ARIA-attribute
        presence on top-card buttons (`aria-label` for primary actions,
        `aria-expanded` for the More-menu opener). The deeplink-submit
        path is gated strictly on `has_invite_anchor=True` *after* the
        optional More-menu retry, so Pending and follow-only profiles
        cannot trigger a write. If a note was requested but no invite
        anchor is visible, the custom-invite deeplink may still be opened
        only as a non-submitting note-quota probe. Sending itself uses the
        ``/preload/custom-invite/?vanityName=`` deeplink, which works
        whether the user-visible Connect button is in the action bar
        or buried under the More menu.
        """
        deadline = time.monotonic() + invitation_manager_budget()
        username = normalize_person_identifier(username)
        url = person_profile_url(username, "/")

        profile = await self._read_main_profile(username)
        page_text = profile.get("sections", {}).get("main_profile", "")
        if not page_text:
            return _connection_result(
                url, "unavailable", "Could not read profile page."
            )

        signals = await self._read_action_signals(username)
        state = connection.detect_connection_state(signals)
        logger.info(
            "Connection signals for %s: state=%s signals=%s", username, state, signals
        )

        if state == "self_profile":
            return _connection_result(
                url,
                "connect_unavailable",
                "Cannot send a connection request to your own profile.",
                profile=page_text,
            )

        # An incoming invitation before anything else. The November 2026 top
        # card labels the More button and repeats the row in a hidden sticky
        # header, so the profile could fall through to Pending (2026-11-26).
        # The page's props for Accept / Ignore settle it; the fingerprint
        # still covers a page without them.
        incoming = await self._incoming_on_top_card(username)
        logger.info("Top-card invitation probe for %s: %s", username, incoming)
        if incoming.found or state == "incoming_request":
            return await self._accept_incoming(
                username, url, page_text, deadline=deadline
            )

        # How the invite dialog may be opened: None while LinkedIn has shown
        # no Connect for this member; "top_card" / "more_menu" once a Connect
        # control for them was found there (see TOP_CARD_ACTIONS_JS).
        connect_via: str | None = None
        # Whether a control said Pending (or the sent list has the member).
        pending_seen = False
        # Whether the page carries props for the top card at all. Only then
        # is the structural Pending below in doubt; a page without them keeps
        # the structural answer, as before the redesign.
        card_read = False
        if not signals.has_invite_anchor:
            card = await self._read_top_card_actions(username)
            logger.info("Top-card actions for %s: %s", username, card)
            card_read = card["read"]
            if card["pending"]:
                state = "pending"
                pending_seen = True
            elif card["connect"]:
                # The structural probe reads this Connect anchor as Pending.
                state = "connectable"
                connect_via = "top_card"
            elif card["connected"] and state in ("pending", "follow_only"):
                # The bell reads as Pending, a Follow button as follow-only;
                # the page's network distance says connected.
                state = "already_connected"

        if state == "pending" and not pending_seen and card_read:
            # The structural Pending signal is any labelled anchor in the
            # action root, and the redesigned top card has one on every
            # profile (the notification bell). Pending is reported only when a
            # control says so, in the top card or the More menu, or the
            # sent-invitations list has the member: only an outgoing request.
            menu = await self._read_more_menu(username)
            logger.info("More menu for unconfirmed Pending %s: %s", username, menu)
            if menu and menu["pending"]:
                pending_seen = True
            elif menu and menu["connected"]:
                state = "already_connected"
            elif menu and menu["connect"]:
                state = "connectable"
                connect_via = "more_menu"
            elif await self._invitation_is_pending(username):
                pending_seen = True
            else:
                state = "unavailable"

        if state == "already_connected" and await self._invitation_is_pending(username):
            state = "pending"
        if state == "already_connected":
            return _connection_result(
                url,
                "already_connected",
                "You are already connected with this profile.",
                profile=page_text,
            )
        if state == "pending":
            return _connection_result(
                url,
                "pending",
                "A connection request is already pending for this profile.",
                profile=page_text,
            )

        # Follow-only profiles may have Connect hidden under the More menu
        # (high-follower / creator-mode profiles). Try opening it and
        # re-reading signals; if the vanityName invite anchor surfaces in
        # the menu, we can proceed with the deeplink. (The
        # has_invite_anchor=False guard is implicit: detect_connection_state
        # only returns "follow_only" after the has_invite_anchor branch
        # has already failed, so reaching this branch already implies it.)
        if state == "follow_only":
            opened = await self._open_more_menu()
            menu = None
            if opened:
                signals = await self._read_action_signals(username)
                try:
                    menu = await self._session.run_on_linkedin(
                        MENU_ACTIONS_JS, username
                    )
                except OffLinkedInLandingError:
                    raise
                except Exception:
                    logger.debug("More-menu action probe failed", exc_info=True)
                # Close the menu before any subsequent navigation so it
                # doesn't intercept the upcoming page transition.
                try:
                    await self._press_escape()
                except OffLinkedInLandingError:
                    raise
                except Exception:
                    logger.debug("Escape after More-menu reread failed", exc_info=True)
                logger.info(
                    "Post-More signals for %s: signals=%s menu=%s",
                    username,
                    signals,
                    menu,
                )
            if isinstance(menu, dict) and menu.get("menus"):
                if menu.get("pending"):
                    return _connection_result(
                        url,
                        "pending",
                        "A connection request is already pending for this profile.",
                        profile=page_text,
                    )
                if menu.get("connected"):
                    return _connection_result(
                        url,
                        "already_connected",
                        "You are already connected with this profile.",
                        profile=page_text,
                    )
                if menu.get("connect"):
                    connect_via = "more_menu"

        invite_url = (
            "https://www.linkedin.com/preload/custom-invite/"
            f"?vanityName={quote_plus(username)}"
        )

        # Write-gate: submit only when LinkedIn exposed the vanityName invite
        # anchor. When a note is requested without that anchor, open the
        # deeplink only as a non-submitting probe so we can report the Premium
        # note-quota block without accidentally sending from a follow-only or
        # otherwise unavailable profile. A Connect control the page's props
        # bind to this member (top card or More menu, ``connect_via``) passes
        # the gate too:
        # the deeplink opens the same invite dialog that control opens.
        if not signals.has_invite_anchor and connect_via is None:
            if note:
                logger.info(
                    "No visible invite anchor for %s; probing custom-invite deeplink "
                    "because a personalized note was requested",
                    username,
                )
                await self._navigator._navigate_to_page(invite_url)
                note_limit_message = await self._probe_invite_note_limit()
                if note_limit_message is not None:
                    return _connection_result(
                        url,
                        "custom_note_limit_reached",
                        note_limit_message,
                        note_sent=False,
                        profile=page_text,
                    )
            return _connection_result(
                url,
                "connect_unavailable",
                "LinkedIn did not expose a usable Connect action for this profile.",
                profile=page_text,
            )

        await self._navigator._navigate_to_page(invite_url)

        submitted, note_sent, note_limit_message = await self._submit_invite_dialog(
            note
        )
        if note_limit_message is not None:
            return _connection_result(
                url,
                "custom_note_limit_reached",
                note_limit_message,
                note_sent=False,
                profile=page_text,
            )
        if not submitted:
            return _connection_result(
                url,
                "connect_unavailable",
                "LinkedIn did not open a usable invite dialog for this profile.",
                profile=page_text,
            )

        verified = await self._read_main_profile(username)
        verified_signals = await self._read_action_signals(username)
        # "connected" needs evidence that the invitation landed, never just
        # the absence of Connect: a failed top-card read or a More menu that
        # would not open looks the same as Connect gone.
        still_offered = not await self._send_landed(
            username, verified_signals, connect_via
        )
        if still_offered:
            # The same settle retry as the accept path: an immediate re-read
            # can still render Connect for an invitation LinkedIn already
            # recorded (observed live 2026-09-26: send_failed, then Pending).
            # Only a profile that no longer offers Connect is evidence it
            # landed (the Connect anchor reads as "pending" to the
            # structural probe, so that state alone proves nothing).
            await asyncio.sleep(3.0)
            retry = await self._read_main_profile(username)
            retry_signals = await self._read_action_signals(username)
            if await self._send_landed(username, retry_signals, connect_via):
                verified, verified_signals = retry, retry_signals
                still_offered = False
        verified_text = verified.get("sections", {}).get("main_profile", "")
        verified_state = connection.detect_connection_state(verified_signals)
        if (
            verified_state == "already_connected"
            and not still_offered
            and await self._invitation_is_pending(username)
        ):
            verified_state = "pending"

        if still_offered:
            return _connection_result(
                url,
                "send_failed",
                "Submitted the invite dialog but the profile still exposes "
                "Connect, or shows no pending invitation.",
                note_sent=note_sent,
                profile=verified_text or page_text,
            )

        return _connection_result(
            url,
            "connected",
            f"Connection request sent. State after send: {verified_state}.",
            note_sent=note_sent,
            profile=verified_text or page_text,
        )
