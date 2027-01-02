"""Identity a loaded person page states about itself."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Protocol

from linkedin_mcp_server.core.exceptions import InvalidReferenceError
from linkedin_mcp_server.linkedin.identifiers import normalize_person_identifier
from linkedin_mcp_server.linkedin.session import PageSession


# The DOM is read here because neither the address nor the page text names the
# member: the address stays on /in/me/ when LinkedIn does not redirect, and the
# text carries a display name, not the slug. The slug is only in the canonical
# link and in the hrefs of the member's own edit, contact and detail links.
_SELF_PROFILE_URLS_JS = """() => {
    const collect = (selector) => Array.from(document.querySelectorAll(selector))
        .map(el => el.getAttribute('href') || '')
        .filter(Boolean);
    const canonical = document.querySelector('link[rel="canonical"]')?.getAttribute('href') || '';
    return {
        canonical,
        edit: collect('main a[href*="/in/"][href*="/edit/"]'),
        contact: collect('main a[href*="/in/"][href*="/overlay/contact-info"]'),
        details: collect('main a[href*="/in/"][href*="/details/"]'),
    };
}"""


class MessageTarget(Protocol):
    """The recipient identity a top-card compose action carries."""

    @property
    def profile_urn(self) -> str: ...


class MessageTargetResolution(Protocol):
    """One attempt at reading that identity off the current page."""

    @property
    def target(self) -> MessageTarget | None: ...


# The URN is read out of the same atomic top-card snapshot the messaging
# workflow resolves its recipient from, and that read still belongs to the
# facade until the message sender owns it. Taking it as a callable keeps the
# borrow explicit and one-directional: this module never learns what the
# facade is, and the day the sender owns the read, only the wiring moves.
ReadMessageTarget = Callable[[], Awaitable[MessageTargetResolution]]


class ProfilePageReader:
    """Read the profile URN and display name off the bound person page."""

    def __init__(
        self,
        session: PageSession,
        read_message_target: ReadMessageTarget,
    ):
        self._session = session
        self._read_message_target = read_message_target

    async def _extract_profile_urn(self) -> str | None:
        """Extract a profile URN only from one unambiguous top-card snapshot."""
        resolution = await self._read_message_target()
        return resolution.target.profile_urn if resolution.target else None

    async def _read_profile_display_name(self) -> str | None:
        """Read the visible profile name from the current person page."""
        display_name = await self._session.run_on_linkedin(
            """() => {
                const heading = document.querySelector('main h1');
                const normalize = value => (value || '').replace(/\\s+/g, ' ').trim();
                if (heading) {
                    const headingText = normalize(
                        heading.innerText || heading.textContent || ''
                    );
                    if (headingText) return headingText;
                }

                const main = document.querySelector('main');
                if (!main) return '';
                const lines = (main.innerText || '')
                    .split('\\n')
                    .map(normalize)
                    .filter(Boolean);
                return lines[0] || '';
            }"""
        )
        if not isinstance(display_name, str):
            return None
        display_name = display_name.strip()
        return display_name or None

    async def _resolve_self_profile_username(self) -> str | None:
        """Resolve the canonical ``/in/<username>/`` slug from the loaded ``/in/me/`` page.

        Relies strictly on structural URLs (canonical link and self-profile anchors
        inside ``<main>``), never visible text, and refuses ambiguous multi-slug groups.
        """
        raw = await self._session.run_on_linkedin(_SELF_PROFILE_URLS_JS)
        if not isinstance(raw, dict):
            return None

        def _valid_slug(href: object) -> str | None:
            if not isinstance(href, str) or not href.strip():
                return None
            try:
                return normalize_person_identifier(href, allow_self_alias=False)
            except InvalidReferenceError:
                return None

        canonical = _valid_slug(raw.get("canonical"))
        if canonical:
            return canonical

        for key in ("edit", "contact", "details"):
            hrefs = raw.get(key)
            if not isinstance(hrefs, list):
                continue
            slugs = {slug for href in hrefs if (slug := _valid_slug(href)) is not None}
            if len(slugs) == 1:
                return next(iter(slugs))

        return None
