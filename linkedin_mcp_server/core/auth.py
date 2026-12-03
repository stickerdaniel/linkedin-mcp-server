"""Authentication functions for LinkedIn."""

import asyncio
from collections.abc import Callable
import logging
import re
from urllib.parse import urlparse

from patchright.async_api import (
    Error as PlaywrightError,
    Page,
    TimeoutError as PlaywrightTimeoutError,
)

from .destination import is_linkedin_landing, linkedin_element
from .exceptions import (
    AccountRestrictedError,
    AuthenticationError,
    OffLinkedInLandingError,
)

logger = logging.getLogger(__name__)

# LinkedIn's account-restriction route. The page is localized, so only the path
# is read, as its final segments so the route without the flagship-web prefix
# counts too. Observations, and any new route, go in
# docs/linkedin-auth-routes.md first; nothing here is guessed.
_ACCOUNT_RESTRICTION_PATH_TAIL = ("login", "login-restriction")
_AUTH_BLOCKER_URL_PATTERNS = (
    "/login",
    "/authwall",
    "/checkpoint",
    "/challenge",
    "/uas/login",
    "/uas/consumer-email-challenge",
)
_LOGIN_TITLE_PATTERNS = (
    "linkedin login",
    "sign in | linkedin",
)
# English only, and knowingly so: these are the words the account picker uses,
# and the words change with the interface language while nothing about the page
# announces which one is in play. The structural check below carries the
# locales this table does not, which is why it runs first.
_AUTH_BARRIER_TEXT_MARKERS = (
    ("welcome back", "sign in using another account"),
    ("welcome back", "join now"),
    ("choose an account", "sign in using another account"),
    ("continue as", "sign in using another account"),
)
_REMEMBER_ME_CONTAINER_SELECTOR = "#rememberme-div"
_REMEMBER_ME_BUTTON_SELECTOR = "#rememberme-div button"
_AUTH_SNAPSHOT_JS = """({ picker, includeBody }) => ({
    href: location.href,
    title: document.title || '',
    picker: document.querySelector(picker) !== null,
    body: includeBody ? (document.body?.innerText || '') : '',
})"""
_MANUAL_LOGIN_STATUS_INTERVAL_SECONDS = 30
_AUTH_COOKIE_URL = "https://www.linkedin.com/feed/"


async def has_signed_in_nav(page: Page) -> bool:
    """Whether LinkedIn's signed-in global navigation is on *page*."""
    old_selectors = '.global-nav__primary-link, [data-control-name="nav.settings"]'
    old_count = await page.locator(old_selectors).count()

    new_selectors = (
        'nav a[href*="/feed"], nav button:has-text("Home"), nav a[href*="/mynetwork"]'
    )
    new_count = await page.locator(new_selectors).count()

    return old_count > 0 or new_count > 0


async def is_logged_in(page: Page) -> bool:
    """Check if currently logged in to LinkedIn.

    Uses a three-tier strategy:
    1. Fail-fast on auth blocker URLs
    2. Check for navigation elements (primary)
    3. URL-based fallback for authenticated-only pages

    Raises:
        AccountRestrictedError: On LinkedIn's account-restriction route.
    """
    _raise_if_account_restricted(page.url)
    try:
        current_url = page.url

        # Step 1: Fail-fast on auth blockers
        if _is_auth_blocker_url(current_url):
            return False

        # Step 2: Selector check (PRIMARY)
        has_nav_elements = await has_signed_in_nav(page)

        # Step 3: URL fallback
        authenticated_only_pages = [
            "/feed",
            "/mynetwork",
            "/messaging",
            "/notifications",
        ]
        is_authenticated_page = any(
            pattern in current_url for pattern in authenticated_only_pages
        )

        if not is_authenticated_page:
            return has_nav_elements

        if has_nav_elements:
            return True

        # Empty authenticated-only pages are a false positive during cookie
        # bridge recovery. Require some real page content before trusting URL.
        body_text = await page.evaluate("() => document.body?.innerText || ''")
        if not isinstance(body_text, str):
            return False

        return bool(body_text.strip())
    except PlaywrightTimeoutError:
        logger.warning(
            "Timeout checking login status on %s — treating as not logged in",
            page.url,
        )
        return False
    except Exception:
        logger.error("Unexpected error checking login status", exc_info=True)
        raise


async def detect_auth_barrier(page: Page) -> str | None:
    """Detect LinkedIn auth/account-picker barriers on the current page."""
    return await _detect_auth_barrier(page, include_body_text=True)


async def _detect_auth_barrier(
    page: Page,
    *,
    include_body_text: bool,
) -> str | None:
    """Detect LinkedIn auth/account-picker barriers on the current page.

    Raises:
        AccountRestrictedError: On LinkedIn's account-restriction route, which
            no login can clear and so is not reported as a barrier.
    """
    # Ahead of every signal below, because none of them names a host: a filter
    # page titled "LinkedIn Login", or one that happens to carry the picker's
    # id, would otherwise be reported as LinkedIn asking for a sign-in, and the
    # recovery for that retires the session. A page LinkedIn did not serve is
    # the caller's to refuse, through `raise_if_off_linkedin`.
    if not is_linkedin_landing(page.url):
        return None
    # Outside any try, which would answer the failure with "no barrier". Ahead
    # of the blocker routes, which the bare /login/login-restriction/ also
    # matches.
    _raise_if_account_restricted(page.url)
    if _is_auth_blocker_url(page.url):
        return f"auth blocker URL: {page.url}"

    # One evaluation, so the title, the picker and the body text are all the
    # document's whose address comes back with them. Read one at a time, a
    # redirect landing between the address check and a later read paired
    # LinkedIn's address with a portal's title.
    try:
        snapshot = await page.evaluate(
            _AUTH_SNAPSHOT_JS,
            {
                "picker": _REMEMBER_ME_CONTAINER_SELECTOR,
                "includeBody": include_body_text,
            },
        )
    except PlaywrightTimeoutError:
        logger.warning(
            "Timeout checking auth barrier on %s — continuing without barrier detection",
            page.url,
        )
        return None
    except Exception:
        # Also a document replaced mid-read, which leaves nothing to judge.
        logger.debug("Could not read the page for auth barriers", exc_info=True)
        return None
    if not isinstance(snapshot, dict):
        return None
    address = snapshot.get("href")
    if not is_linkedin_landing(address):
        return None
    _raise_if_account_restricted(address)
    if _is_auth_blocker_url(address):
        return f"auth blocker URL: {address}"

    title = snapshot.get("title")
    title = title.strip().lower() if isinstance(title, str) else ""
    if any(pattern in title for pattern in _LOGIN_TITLE_PATTERNS):
        return f"login title: {title}"

    # An id, so it says the same thing in every interface language, which
    # the picker's own words do not. The rest of the codebase already reads
    # this container as the picker; here it is the only signal that
    # survives a locale change, because the URL of an in-place picker is
    # the page that was asked for and its title is that page's title.
    #
    # Ahead of the quick check's exit, and not behind it, because the two
    # signals it does read are exactly the two this page defeats. The
    # quick check runs after every navigation, so a picker served in a
    # locale the table below does not cover reached every reading tool
    # as page text. It costs one selector lookup inside the same read,
    # where the body text is what the quick check exists to skip.
    if snapshot.get("picker") is True:
        return f"account picker: {_REMEMBER_ME_CONTAINER_SELECTOR}"

    if not include_body_text:
        return None

    body_text = snapshot.get("body")
    if not isinstance(body_text, str):
        body_text = ""
    normalized = re.sub(r"\s+", " ", body_text).strip().lower()
    for marker_group in _AUTH_BARRIER_TEXT_MARKERS:
        if all(marker in normalized for marker in marker_group):
            return f"auth barrier text: {' + '.join(marker_group)}"

    return None


async def detect_auth_barrier_quick(page: Page) -> str | None:
    """Cheap auth-barrier check for normal navigations.

    Uses URL and title only, avoiding a full body-text fetch on healthy pages.
    """
    return await _detect_auth_barrier(page, include_body_text=False)


async def resolve_remember_me_prompt(page: Page, *, timeout: int | None = None) -> bool:
    """Click through LinkedIn's saved-account chooser when it appears.

    ``timeout`` bounds the whole attempt in milliseconds. ``None`` retains the
    normal per-operation limits.
    """
    deadline = None
    loop = None
    if timeout is not None:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout / 1000

    def _operation_timeout(default: int) -> int | None:
        if deadline is None or loop is None:
            return default
        remaining = int((deadline - loop.time()) * 1000)
        if remaining <= 0:
            return None
        return min(default, remaining)

    try:
        logger.debug("Checking remember-me prompt on %s", page.url)
        try:
            operation_timeout = _operation_timeout(3000)
            if operation_timeout is None:
                return False
            await page.wait_for_selector(
                _REMEMBER_ME_CONTAINER_SELECTOR, timeout=operation_timeout
            )
            logger.debug("Remember-me container appeared")
        except PlaywrightTimeoutError:
            logger.debug("Remember-me container did not appear in time")
            return False

        target = page.locator(_REMEMBER_ME_BUTTON_SELECTOR).first
        try:
            operation_timeout = _operation_timeout(3000)
            if operation_timeout is None:
                return False
            await target.wait_for(state="visible", timeout=operation_timeout)
            logger.debug("Remember-me button became visible")
        except PlaywrightTimeoutError:
            logger.debug(
                "Remember-me prompt container appeared without a visible login button"
            )
            return False

        operation_timeout = _operation_timeout(3000)
        if operation_timeout is None:
            return False
        # The waits above give a redirect time to put the chooser's id on a
        # portal's page, so whatever address was seen earlier says nothing
        # about this button. Only its own document does, and the click goes
        # through the handle that was asked.
        try:
            async with linkedin_element(target, timeout=operation_timeout) as button:
                logger.info("Clicking LinkedIn saved-account chooser to resume session")
                try:
                    operation_timeout = _operation_timeout(3000)
                    if operation_timeout is None:
                        return False
                    await button.scroll_into_view_if_needed(timeout=operation_timeout)
                except PlaywrightTimeoutError:
                    logger.debug("Remember-me button did not scroll into view in time")

                try:
                    operation_timeout = _operation_timeout(5000)
                    if operation_timeout is None:
                        return False
                    await button.click(timeout=operation_timeout)
                    logger.debug("Remember-me button click succeeded")
                except PlaywrightTimeoutError:
                    logger.debug("Retrying remember-me prompt click with force=True")
                    operation_timeout = _operation_timeout(5000)
                    if operation_timeout is None:
                        return False
                    await button.click(timeout=operation_timeout, force=True)
                    logger.debug("Remember-me button force-click succeeded")
        except OffLinkedInLandingError:
            logger.warning(
                "Saved-account chooser is on a page LinkedIn did not serve; "
                "not clicking it"
            )
            return False
        try:
            operation_timeout = _operation_timeout(10000)
            if operation_timeout is None:
                return False
            await page.wait_for_load_state(
                "domcontentloaded", timeout=operation_timeout
            )
        except PlaywrightTimeoutError:
            logger.debug("Remember-me prompt click did not finish loading in time")

        if deadline is None or loop is None:
            await asyncio.sleep(1)
        else:
            remaining = deadline - loop.time()
            if remaining > 0:
                await asyncio.sleep(min(1, remaining))
        return True
    except PlaywrightTimeoutError:
        logger.debug("Remember-me prompt was present but not clickable in time")
        return False
    except Exception:
        logger.debug("Failed to resolve remember-me prompt", exc_info=True)
        return False


def _is_account_restricted_url(url: str) -> bool:
    """Return True for LinkedIn's account-restriction route."""
    if not is_linkedin_landing(url):
        return False
    segments = tuple(segment for segment in urlparse(url).path.split("/") if segment)
    return segments[-len(_ACCOUNT_RESTRICTION_PATH_TAIL) :] == (
        _ACCOUNT_RESTRICTION_PATH_TAIL
    )


def _raise_if_account_restricted(url: str) -> None:
    if _is_account_restricted_url(url):
        logger.warning("LinkedIn account restriction page: %s", url)
        raise AccountRestrictedError()


def raise_if_auth_route(url: str) -> None:
    """Refuse a page that sits on one of LinkedIn's sign-in or challenge routes.

    The address-only part of `detect_auth_barrier`, for a page whose route
    moved after the navigator judged it, such as a redirect landing past its
    settle window. In the same order: the restriction route first, because
    `/login` matches it too.

    Raises:
        AccountRestrictedError: On LinkedIn's account-restriction route.
        AuthenticationError: On a login, authwall or checkpoint route.
    """
    if not is_linkedin_landing(url):
        return
    _raise_if_account_restricted(url)
    if _is_auth_blocker_url(url):
        logger.warning("Authentication barrier detected on %s", url)
        raise AuthenticationError(
            "LinkedIn requires interactive re-authentication. "
            "Run with --login and complete the account selection/sign-in flow."
        )


def _is_auth_blocker_url(url: str) -> bool:
    """Return True only for real auth routes, not arbitrary slug substrings."""
    path = urlparse(url).path or "/"

    if path in _AUTH_BLOCKER_URL_PATTERNS:
        return True

    return any(
        path == f"{pattern}/" or path.startswith(f"{pattern}/")
        for pattern in _AUTH_BLOCKER_URL_PATTERNS
    )


async def _has_auth_cookie(page: Page) -> bool:
    """Return whether this context can send ``li_at`` to LinkedIn's feed."""
    cookies = await page.context.cookies(_AUTH_COOKIE_URL)
    return any(
        cookie.get("name") == "li_at" and cookie.get("value") for cookie in cookies
    )


class PeerSignedInError(Exception):
    """Another login published a session while this one was still waiting."""


async def wait_for_manual_login(
    page: Page,
    timeout: int = 300000,
    *,
    stop_when: Callable[[], bool] | None = None,
) -> None:
    """Wait for user to manually complete login.

    Args:
        page: Patchright page object
        timeout: Timeout in milliseconds. ``0`` waits with no time limit.
        stop_when: Asked once per poll; true ends the wait.

    Raises:
        AuthenticationError: If the timeout elapses before login completes.
        AccountRestrictedError: If any tab lands on LinkedIn's
            account-restriction route.
        PeerSignedInError: *stop_when* answered true.
    """
    minutes = timeout / 60000
    if timeout:
        logger.info(
            "Please complete the login process manually in the browser. "
            "Waiting up to %.0f minutes...",
            minutes,
        )
    else:
        logger.info(
            "Please complete the login process manually in the browser. "
            "Waiting with no time limit (LOGIN_TIMEOUT=0)..."
        )

    def _timeout_error() -> AuthenticationError:
        return AuthenticationError(
            f"Manual login timeout: login was not completed within {minutes:.0f} "
            "minutes. Increase the limit with LOGIN_TIMEOUT (seconds, 0 = no "
            "limit) and run --login again."
        )

    loop = asyncio.get_running_loop()
    start_time = loop.time()
    deadline = start_time + timeout / 1000 if timeout else None
    next_status_time = start_time + _MANUAL_LOGIN_STATUS_INTERVAL_SECONDS

    def _check_wait_budget(*, log_status: bool = True) -> None:
        nonlocal next_status_time
        now = loop.time()
        if deadline is not None and now > deadline:
            raise _timeout_error()
        if log_status and now >= next_status_time:
            logger.info(
                "Still waiting for manual login. Complete sign-in in any "
                "LinkedIn tab in this browser."
            )
            next_status_time = now + _MANUAL_LOGIN_STATUS_INTERVAL_SECONDS

    def _remaining_wait_seconds() -> float | None:
        if deadline is None:
            return None
        remaining = deadline - loop.time()
        if remaining <= 0:
            raise _timeout_error()
        return remaining

    while True:
        _check_wait_budget(log_status=False)
        if stop_when is not None and stop_when():
            raise PeerSignedInError
        # interactive_login opens this context on a fresh empty directory, so
        # any li_at here was issued after the current login's challenges
        # cleared. The cookie belongs to the context rather than a tab and
        # survives the tab that completed sign-in being closed.
        try:
            remaining = _remaining_wait_seconds()
            if remaining is None:
                has_auth_cookie = await _has_auth_cookie(page)
            else:
                has_auth_cookie = await asyncio.wait_for(
                    _has_auth_cookie(page), timeout=remaining
                )
        except TimeoutError:
            raise _timeout_error() from None
        except PlaywrightError as exc:
            raise AuthenticationError(
                "Manual login cancelled because the browser was closed."
            ) from exc

        # Every tab, because sign-in may happen in any of them. Without this a
        # restricted account keeps the loop waiting for a cookie LinkedIn will
        # not issue, which with LOGIN_TIMEOUT=0 is forever. Ahead of the cookie,
        # so a restriction page wins even if LinkedIn did set one.
        for tab in page.context.pages:
            _raise_if_account_restricted(tab.url)

        if has_auth_cookie:
            _check_wait_budget(log_status=False)
            logger.info("Manual login completed successfully")
            return

        _check_wait_budget()

        if page.is_closed() and not page.context.pages:
            raise AuthenticationError(
                "Manual login cancelled because the browser was closed."
            )

        resolved_prompt = False
        if not page.is_closed():
            remaining = _remaining_wait_seconds()
            if remaining is None:
                resolved_prompt = await resolve_remember_me_prompt(page)
            else:
                resolved_prompt = await resolve_remember_me_prompt(
                    page, timeout=max(1, int(remaining * 1000))
                )

        if resolved_prompt:
            logger.info("Resolved saved-account chooser during manual login flow")
            continue

        remaining = _remaining_wait_seconds()
        await asyncio.sleep(1 if remaining is None else min(1, remaining))
