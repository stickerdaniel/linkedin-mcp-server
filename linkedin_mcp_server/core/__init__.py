"""Core browser management, authentication, and page-reading utilities."""

from typing import TYPE_CHECKING

from .auth import (
    detect_auth_barrier,
    detect_auth_barrier_quick,
    has_signed_in_nav,
    is_logged_in,
    resolve_remember_me_prompt,
    wait_for_manual_login,
)
from .destination import is_another_site, is_linkedin_landing, raise_if_off_linkedin
from .exceptions import (
    AccountRestrictedError,
    AuthenticationError,
    ElementNotFoundError,
    LinkedInOperationError,
    NetworkError,
    OffLinkedInLandingError,
    PageReadError,
    ProfileNotFoundError,
    ProxyConnectionError,
    RateLimitError,
)
from .proxy_errors import (
    as_proxy_error,
    goto_reporting_proxy_errors,
    is_proxy_error,
    proxy_hint,
    raise_if_proxy_configured,
    raise_if_proxy_error,
    redact_proxy_credentials,
    redacted_copy,
)
from .utils import detect_rate_limit, handle_modal_close, scroll_to_bottom

if TYPE_CHECKING:
    from .browser import BrowserManager, await_deferring_cancels

_LAZY_BROWSER_EXPORTS = frozenset({"BrowserManager", "await_deferring_cancels"})


def __getattr__(name: str) -> object:
    """Resolve browser lifecycle exports without loading them for leaf imports."""
    if name not in _LAZY_BROWSER_EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    from importlib import import_module

    browser = import_module(".browser", __name__)
    value = getattr(browser, name)
    globals()[name] = value
    return value


__all__ = [
    "AccountRestrictedError",
    "AuthenticationError",
    "BrowserManager",
    "await_deferring_cancels",
    "detect_auth_barrier",
    "detect_auth_barrier_quick",
    "ElementNotFoundError",
    "LinkedInOperationError",
    "NetworkError",
    "OffLinkedInLandingError",
    "PageReadError",
    "ProfileNotFoundError",
    "ProxyConnectionError",
    "RateLimitError",
    "as_proxy_error",
    "goto_reporting_proxy_errors",
    "is_proxy_error",
    "proxy_hint",
    "raise_if_proxy_configured",
    "raise_if_proxy_error",
    "redact_proxy_credentials",
    "redacted_copy",
    "detect_rate_limit",
    "handle_modal_close",
    "is_another_site",
    "is_linkedin_landing",
    "has_signed_in_nav",
    "is_logged_in",
    "raise_if_off_linkedin",
    "resolve_remember_me_prompt",
    "scroll_to_bottom",
    "wait_for_manual_login",
]
