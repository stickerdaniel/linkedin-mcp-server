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
opener) or on a structural count. No label value is read anywhere, so a
German or an opaquely labelled page classifies exactly as an English one;
``tests/test_action_signals_dom.py`` holds that line against a real DOM in
all four label sets.

The write gate is the reason the order of the checks below matters: the
invite deeplink fires only after ``has_invite_anchor`` is true, and the only
other thing that may open it is the note-quota probe, which never clicks a
primary button.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote_plus

import asyncio
import logging

from patchright.async_api import TimeoutError as PlaywrightTimeoutError

from linkedin_mcp_server.core.destination import (
    linkedin_element,
    linkedin_handle,
    raise_if_off_linkedin,
)
from linkedin_mcp_server.core.exceptions import OffLinkedInLandingError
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
# expanders (the incoming-request More button observed live carried no
# aria-label); the DOM-order guard excludes bars with trailing labeled
# buttons; the compose/invite/labeled-anchor exclusions kill follow_only,
# pending, connected top cards and sidebar cards. The scan continues over
# ALL expander candidates because cover-video profiles render the player's
# expander before the top-card row in DOM order.
#
# The search is scoped to the top card — the first <section> of <main>
# (falling back to main's first child, then main). Profile pages render
# the action row in the top card; feed, "people also viewed", and other
# widgets live in later sections. Without the scope an unrelated widget
# elsewhere in main with the same button shape could be misclassified and
# its first labeled button clicked.
#
# Inlined into ACTION_SIGNALS_JS and CLICK_INCOMING_ACCEPT_JS so a
# single change to the fingerprint propagates to both call sites.
_FIND_INCOMING_ACTION_ROW_FN_JS = r"""
function findIncomingActionRow(main) {
  const scope = main.querySelector('section') || main.firstElementChild || main;
  const matches = [];
  for (const expander of scope.querySelectorAll('button[aria-expanded]')) {
    let el = expander.parentElement;
    while (el && el !== scope && el !== main) {
      if (el.querySelectorAll('button').length >= 2) {
        const buttons = el.querySelectorAll('button');
        const labeled = el.querySelectorAll('button[aria-label]');
        const expanders = el.querySelectorAll('button[aria-expanded]');
        if (
          buttons.length === 3 &&
          labeled.length === 2 &&
          expanders.length === 1 &&
          !expanders[0].hasAttribute('aria-label') &&
          expanders[0].compareDocumentPosition(labeled[1]) &
            Node.DOCUMENT_POSITION_PRECEDING &&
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

_MATCHES_PROFILE_JS = r"""
function matchesProfile(anchor, username) {
  if (anchor.origin !== location.origin) return false;
  const match = /^\/in\/([^/]+)\/?$/.exec(anchor.pathname);
  if (!match) return false;
  try {
    return decodeURIComponent(match[1]).toLowerCase() === username.toLowerCase();
  } catch {
    return false;
  }
}
"""

# Locale-independent connection-state probe. Returns four booleans;
# per AGENTS.md LinkedIn Page Rules, every signal is based on URL patterns
# or ARIA-attribute *presence* — never on label text values.
#
# - hasInvite: vanityName-scoped invite anchor anywhere in document, or a
#   Connect-keyed anchor in the action root or an open [role="menu"].
#   Searches document (not main) so a post-More-menu reread sees
#   portal-rendered menu items.
# - hasComposeInActionRoot: any /messaging/compose/ anchor exists inside
#   the action root. Scoped to main (not document) to avoid the More
#   menu's "Send profile in a message" anchor, which is a compose URL
#   but lives outside the action area.
# - hasEditIntro: edit-intro URL exists, only rendered on own profile.
# - hasLabeledActionButton: at least one <button[aria-label]> without
#   aria-expanded inside the action root (or a disabled Connect anchor for
#   the target). Primary action buttons (Follow / Connect / Save in Sales
#   Navigator) carry aria-label; the profile More button carries
#   aria-expanded and may also carry aria-label, so expanders are excluded.
# - hasLabeledActionAnchor: a labeled link back to the target profile in
#   the action root, or a top-card Pending-keyed link (including a
#   bare-origin href). Connect-keyed links are handled separately above.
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
    + _MATCHES_PROFILE_JS
    + _FIND_ACTION_ROOT_FN_JS
    + _FIND_INCOMING_ACTION_ROW_FN_JS
    + r"""
  const main = document.querySelector('main');
  if (!main) return null;

  const isVisible = (el) =>
    !el.closest('[hidden], [aria-hidden="true"]') &&
    (typeof el.checkVisibility !== 'function' ||
      el.checkVisibility({ visibilityProperty: true, opacityProperty: true }));
  const isCustomInviteLink = (a) => {
    if (a.origin !== location.origin) return false;
    if (!/^\/preload\/custom-invite\/?$/.test(a.pathname)) return false;
    const vanity = new URLSearchParams(a.search).get('vanityName');
    return vanity !== null && vanity.toLowerCase() === username.toLowerCase();
  };

  const safe = CSS.escape(username);
  const editSel = `a[href*="/in/${safe}/edit/intro/"]`;

  let hasInvite = [
    ...document.querySelectorAll('a[href*="/preload/custom-invite/"]'),
  ].some(
    (a) =>
      isCustomInviteLink(a) &&
      isVisible(a) &&
      a.getAttribute('aria-disabled') !== 'true'
  );
  const hasEditIntro = !!main.querySelector(editSel);

  const actionRoot = findActionRoot(main);

  // Component keys distinguish modern Connect and Pending anchors from
  // other links in the top card and More menu.
  const isConnectLink = (a) =>
    /^ConnectButtonstate:invitation:urn:li:member:\d+_connect$/.test(
      a.getAttribute('componentkey') || ''
    );
  const isPendingLink = (a) =>
    /^ConnectButtonstate:invitation:urn:li:member:\d+_pending$/.test(
      a.getAttribute('componentkey') || ''
    );
  // A container that links to another member's profile belongs to them.
  const linksToOtherMember = (root) =>
    [...root.querySelectorAll('a[href]')].some(
      (a) =>
        a.origin === location.origin &&
        /^\/in\/[^/]+\/?$/.test(a.pathname) &&
        !matchesProfile(a, username)
    );
  const linksToTarget = (root) =>
    [...root.querySelectorAll('a[href]')].some(
      (a) => isVisible(a) && matchesProfile(a, username)
    );
  // Some top cards (live 2026-12-20) give the Pending link a bare-origin
  // href instead of the profile URL, so only its place can scope it: it
  // must sit in the top card, the first <section> of main. Walk up inside
  // topCard so a nested other-member card cannot pass, without letting an
  // unrelated member link at the top <section> level suppress the row.
  const isBareOrigin = (a) => a.origin === location.origin && a.pathname === '/';
  const topSection = main.querySelector('section');
  const topCard = topSection || main.firstElementChild || main;
  const rowLinksToOtherMember = (row) => {
    for (
      let el = row;
      el && el !== topCard && el !== main;
      el = el.parentElement
    ) {
      if (linksToOtherMember(el)) return true;
    }
    return !topSection && linksToOtherMember(topCard);
  };
  const isTopCardBareOrigin = (a, row) =>
    isBareOrigin(a) && topCard.contains(a) && !rowLinksToOtherMember(row);

  let hasComposeInActionRoot = false;
  let hasLabeledActionButton = false;
  let hasLabeledActionAnchor = false;
  let rootIsOtherMember = false;
  if (actionRoot) {
    hasComposeInActionRoot =
      !!actionRoot.querySelector('a[href*="/messaging/compose/"]');
    for (const b of actionRoot.querySelectorAll('button')) {
      // The More menu opener uses aria-expanded and may also carry
      // aria-label (live 2026-12-20); it is not a primary action button.
      if (b.hasAttribute('aria-label') && !b.hasAttribute('aria-expanded')) {
        hasLabeledActionButton = true;
        break;
      }
    }
    rootIsOtherMember = rowLinksToOtherMember(actionRoot);
    for (const a of actionRoot.querySelectorAll('a[href][aria-label]')) {
      if (!isVisible(a)) continue;
      const toProfile = matchesProfile(a, username);
      if (isConnectLink(a)) {
        if (toProfile) {
          if (a.getAttribute('aria-disabled') !== 'true') {
            hasInvite = true;
          } else {
            // A disabled Connect link means the profile is not 1st-degree.
            hasLabeledActionButton = true;
          }
        }
      } else if (
        toProfile ||
        (isPendingLink(a) && isTopCardBareOrigin(a, actionRoot))
      ) {
        hasLabeledActionAnchor = true;
      }
    }
  }

  // Creator-mode profiles place Connect inside a portal [role="menu"]
  // outside <main> after the More button is clicked, rendered as a
  // Connect-keyed anchor instead of /preload/custom-invite/ (live 2026-12-20).
  const topCardHasActionRoot = Boolean(
    actionRoot && topCard.contains(actionRoot) && !rootIsOtherMember
  );
  if (!hasInvite) {
    for (const menu of document.querySelectorAll('[role="menu"]')) {
      if (!isVisible(menu)) continue;
      const menuLinksToTarget = linksToTarget(menu);
      const menuIsOtherMember = linksToOtherMember(menu);
      for (const a of menu.querySelectorAll('a[href][componentkey]')) {
        if (
          isConnectLink(a) &&
          isVisible(a) &&
          a.getAttribute('aria-disabled') !== 'true' &&
          (matchesProfile(a, username) ||
            (isBareOrigin(a) &&
              topCardHasActionRoot &&
              menuLinksToTarget &&
              !menuIsOtherMember))
        ) {
          hasInvite = true;
          break;
        }
      }
      if (hasInvite) break;
    }
  }

  // A top card with Pending but no Message link gives findActionRoot no
  // compose anchor, so fall back to visible top-card Pending links.
  if (!hasInvite && !hasLabeledActionAnchor) {
    for (const a of topCard.querySelectorAll('a[href][componentkey]')) {
      if (!isPendingLink(a) || !isVisible(a)) continue;
      let row = a.parentElement;
      while (row && row !== main && row.querySelectorAll('a, button').length < 2) {
        row = row.parentElement;
      }
      if (
        row &&
        row !== main &&
        (matchesProfile(a, username) || isTopCardBareOrigin(a, row)) &&
        !linksToOtherMember(row)
      ) {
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
# the menu opener without text labels. Returns true iff the click landed;
# the caller waits for [role='menu'] visibility before re-scanning signals.
OPEN_MORE_BUTTON_JS = (
    r"""
(() => {
"""
    + _MATCHES_PROFILE_JS
    + _FIND_ACTION_ROOT_FN_JS
    + r"""
  const main = document.querySelector('main');
  if (!main) return false;
  const topSection = main.querySelector('section');
  const topCard = topSection || main.firstElementChild || main;
  const actionRoot = findActionRoot(main);
  if (!actionRoot || !topCard.contains(actionRoot)) return false;
  const pageMatch = /^\/in\/([^/]+)/.exec(location.pathname);
  if (pageMatch) {
    let pageUser = '';
    try {
      pageUser = decodeURIComponent(pageMatch[1]);
    } catch {
      pageUser = '';
    }
    if (pageUser) {
      const linksOther = (root) =>
        [...root.querySelectorAll('a[href]')].some(
          (a) =>
            a.origin === location.origin &&
            /^\/in\/[^/]+\/?$/.test(a.pathname) &&
            !matchesProfile(a, pageUser)
        );
      for (
        let el = actionRoot;
        el && el !== topCard && el !== main;
        el = el.parentElement
      ) {
        if (linksOther(el)) return false;
      }
      if (!topSection && linksOther(topCard)) return false;
    }
  }
  const moreBtn = actionRoot.querySelector('button[aria-expanded]');
  if (!moreBtn) return false;
  moreBtn.click();
  return true;
})
"""
)

# Click Accept on an incoming-request profile. Accept is the FIRST labeled
# button in the fingerprinted row — primary actions render first in
# top-card action rows (Connect/Message lead on other profile states; the
# inverse of dialogs, where the primary button renders last). Clicking the
# second button would silently and irreversibly Ignore the request, so the
# click only fires when the full fingerprint matched.
CLICK_INCOMING_ACCEPT_JS = (
    r"""
(() => {
"""
    + _FIND_INCOMING_ACTION_ROW_FN_JS
    + r"""
  const main = document.querySelector('main');
  if (!main) return false;
  const row = findIncomingActionRow(main);
  if (!row) return false;
  row.querySelectorAll('button[aria-label]')[0].click();
  return true;
})
"""
)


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
_SENT_INVITATION_ANCHOR_SELECTOR = 'main a[href*="/in/"]'
INVITATION_PENDING_JS = (
    r"""
((username) => {
"""
    + _MATCHES_PROFILE_JS
    + r"""
  const profiles = document.querySelectorAll('main a[href*="/in/"]');
  return Array.from(profiles).some(a => matchesProfile(a, username));
})
"""
)


class ConnectionActions:
    """Send, accept and probe invitations for one LinkedIn member."""

    def __init__(
        self,
        session: PageSession,
        navigator: PageNavigator,
        read_main_profile: ReadMainProfile,
    ):
        self._session = session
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
        except Exception:  # noqa: BLE001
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
        except Exception:  # noqa: BLE001
            try:
                if not await locator.is_visible():
                    return None
            except Exception:  # noqa: BLE001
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
        except Exception:  # noqa: BLE001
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
        opener from primary action buttons. Returns True iff the click
        landed and a ``[role='menu']`` became visible. The caller is
        expected to follow up with ``_read_action_signals`` to scan the
        now-rendered menu items for an invite anchor; this helper does not
        classify menu contents itself.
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
        try:
            # A video player's closed menus are hidden [role='menu'] elements earlier
            # in the document, and an unfiltered wait sits on the first of those.
            await self._session.page.wait_for_selector(
                "[role='menu']:visible", timeout=3000
            )
            return True
        except PlaywrightTimeoutError:
            logger.debug("More menu did not appear after click")
            return False

    async def _read_more_menu_signals(self, username: str) -> ActionSignals | None:
        """Open the profile's More menu, re-read action signals, and close it."""
        if not await self._open_more_menu():
            return None
        signals = await self._read_action_signals(username)
        # Close the menu before any subsequent navigation so it
        # doesn't intercept the upcoming page transition.
        try:
            await self._press_escape()
        except OffLinkedInLandingError:
            raise
        except Exception:
            logger.debug("Escape after More-menu reread failed", exc_info=True)
        logger.info("Post-More signals for %s: signals=%s", username, signals)
        return signals

    async def _click_incoming_accept(self) -> bool:
        """Click Accept on an incoming-request profile, locale-independently.

        Delegates to ``CLICK_INCOMING_ACCEPT_JS``: the click fires only
        when the full incoming-row fingerprint matches, and it targets the
        FIRST labeled button (Accept renders before Ignore — primary
        actions lead in top-card rows). Clicking the second button would
        silently and irreversibly Ignore the request; the strict
        fingerprint plus the caller's verify-after-click are the
        mitigations. Returns True iff the click landed.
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
        try:
            await self._navigator._navigate_to_page(SENT_INVITATIONS_URL)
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
            logger.debug("Sent-invitations check failed", exc_info=True)
            return False

    async def _read_action_signals(self, username: str) -> ActionSignals:
        """Read locale-independent structural signals for a profile's
        relationship state.

        Detection uses URL patterns, component keys, and ARIA attribute
        presence only — never text values — per the AGENTS.md LinkedIn Page
        Rules. The vanityName invite anchor and open ``[role='menu']``
        Connect-keyed anchors are searched document-wide because LinkedIn
        renders the More menu's contents in a portal outside ``<main>``;
        each match is scoped to the target user so document-wide search
        introduces no false positives. The compose anchor used for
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
                except Exception:  # noqa: BLE001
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
        except Exception:  # noqa: BLE001
            textarea_count = 0
        if textarea_count > 0:
            await self._dismiss_dialog()
            return None

        buttons = self._session.page.locator(
            f"{_DIALOG_SELECTOR} button, {_DIALOG_SELECTOR} [role='button']"
        )
        try:
            btn_count = await buttons.count()
        except Exception:  # noqa: BLE001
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
        # A top card showing only Message and More looks identical for a
        # 1st-degree connection and a 2nd-degree profile whose Connect
        # control sits inside More (observed live 2026-12-19). Check More
        # before treating the profile as already connected.
        used_more_menu = False
        if state == "already_connected":
            more_signals = await self._read_more_menu_signals(username)
            if (
                more_signals is not None
                and connection.detect_connection_state(more_signals) == "connectable"
            ):
                signals = more_signals
                state = "connectable"
                used_more_menu = True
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

        if state == "incoming_request":
            # Accept clicks the first labeled button in the fingerprinted
            # row. There is deliberately no locale-text fallback: clicking
            # a button matched by exact text anywhere in the page risks
            # hitting the wrong control (or the Ignore button in another
            # locale), and accepting/ignoring is irreversible. When the
            # fingerprint does not match we report send_failed rather than
            # guess.
            clicked = await self._click_incoming_accept()
            if not clicked:
                return _connection_result(
                    url,
                    "send_failed",
                    "Could not find or click the Accept button.",
                    profile=page_text,
                )
            # LinkedIn propagates the accepted state asynchronously; an
            # immediate re-read can still render the old top card and
            # would report send_failed for a successful accept (observed
            # live 2026-06-11). Verify with one settle retry.
            verified_text = ""
            verified_state = None
            for attempt in range(2):
                if attempt:
                    await asyncio.sleep(3.0)
                verified = await self._read_main_profile(username)
                verified_text = verified.get("sections", {}).get("main_profile", "")
                verified_signals = await self._read_action_signals(username)
                verified_state = connection.detect_connection_state(verified_signals)
                if verified_state == "already_connected":
                    break
            if verified_state != "already_connected":
                return _connection_result(
                    url,
                    "send_failed",
                    "Accepted, but the profile did not transition to 1st-degree.",
                    profile=verified_text or page_text,
                )
            return _connection_result(
                url,
                "accepted",
                "Connection request accepted.",
                profile=verified_text,
            )

        # Follow-only profiles may have Connect hidden under the More menu
        # (high-follower / creator-mode profiles). Try opening it and
        # re-reading signals; if an invite anchor surfaces in the menu, we
        # can proceed with the deeplink.
        if state == "follow_only":
            more_signals = await self._read_more_menu_signals(username)
            if (
                more_signals is not None
                and connection.detect_connection_state(more_signals) == "connectable"
            ):
                signals = more_signals
                state = "connectable"
                used_more_menu = True

        invite_url = (
            "https://www.linkedin.com/preload/custom-invite/"
            f"?vanityName={quote_plus(username)}"
        )

        # Write-gate: submit only when LinkedIn exposed a target-scoped invite
        # anchor (custom-invite deeplink or Connect-keyed control). When a note
        # is requested without that anchor, open the deeplink only as a
        # non-submitting probe so we can report the Premium note-quota block
        # without accidentally sending from a follow-only or otherwise
        # unavailable profile.
        if state != "connectable" or not signals.has_invite_anchor:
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
        if (
            used_more_menu
            and not verified_signals.has_invite_anchor
            and connection.detect_connection_state(verified_signals)
            in ("already_connected", "follow_only")
        ):
            more_verified = await self._read_more_menu_signals(username)
            if more_verified is not None and more_verified.has_invite_anchor:
                verified_signals = more_verified
        if verified_signals.has_invite_anchor:
            # The same settle retry as the accept path: an immediate re-read
            # can still render Connect for an invitation LinkedIn already
            # recorded (observed live 2026-09-26: send_failed, then Pending).
            # Only a pending or already accepted invitation is evidence it
            # landed.
            await asyncio.sleep(3.0)
            retry = await self._read_main_profile(username)
            retry_signals = await self._read_action_signals(username)
            retry_state = connection.detect_connection_state(retry_signals)
            if (
                used_more_menu
                and not retry_signals.has_invite_anchor
                and retry_state in ("already_connected", "follow_only")
            ):
                more_retry = await self._read_more_menu_signals(username)
                if more_retry is not None and more_retry.has_invite_anchor:
                    retry_signals = more_retry
                    retry_state = connection.detect_connection_state(retry_signals)
            if retry_state in ("pending", "already_connected"):
                verified, verified_signals = retry, retry_signals
        verified_text = verified.get("sections", {}).get("main_profile", "")
        verified_state = connection.detect_connection_state(verified_signals)
        if (
            verified_state == "already_connected"
            and not verified_signals.has_invite_anchor
            and await self._invitation_is_pending(username)
        ):
            verified_state = "pending"

        if verified_signals.has_invite_anchor:
            return _connection_result(
                url,
                "send_failed",
                "Submitted the invite dialog but the profile still exposes Connect.",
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
