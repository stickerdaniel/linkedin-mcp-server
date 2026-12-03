"""Tests for linkedin_mcp_server.drivers.browser runtime-aware auth startup."""

import asyncio
import json
import logging
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from linkedin_mcp_server.config.schema import AppConfig
from linkedin_mcp_server.core.exceptions import (
    AccountRestrictedError,
    OffLinkedInLandingError,
    ProxyConnectionError,
)
from linkedin_mcp_server.exceptions import BrowserShutdownUnconfirmedError
from linkedin_mcp_server.drivers.browser import (
    _feed_auth_succeeds,
    get_or_create_browser,
    reset_browser_for_testing,
    validate_imported_cookies,
)
import linkedin_mcp_server.drivers.browser as browser_module
from linkedin_mcp_server.session_state import (
    portable_cookie_path,
    runtime_profile_dir,
    runtime_state_path,
    runtime_storage_state_path,
    source_state_path,
)


@pytest.fixture(autouse=True)
def _reset_browser():
    reset_browser_for_testing()
    yield
    reset_browser_for_testing()


@pytest.fixture(autouse=True)
def _mock_config(monkeypatch, tmp_path):
    config = AppConfig()
    config.browser.user_data_dir = str(tmp_path / "profile")
    monkeypatch.setattr(
        "linkedin_mcp_server.drivers.browser.get_config", lambda: config
    )


def _make_mock_browser() -> MagicMock:
    browser = MagicMock()
    browser.start = AsyncMock()
    browser.close = AsyncMock()
    browser.page = MagicMock()
    browser.page.url = "https://www.linkedin.com/feed/"
    browser.page.goto = AsyncMock()
    browser.page.set_default_timeout = MagicMock()
    browser.page.title = AsyncMock(return_value="LinkedIn")
    browser.page.evaluate = AsyncMock(return_value="Feed")
    locator = MagicMock()
    locator.count = AsyncMock(return_value=0)
    browser.page.locator = MagicMock(return_value=locator)
    browser.import_cookies = AsyncMock(return_value=False)
    # A store that still holds the session, so startup must not import over it.
    browser.context.cookies = AsyncMock(
        return_value=[{"name": "li_at", "value": "present", "domain": ".linkedin.com"}]
    )
    browser.export_cookies = AsyncMock(return_value=False)
    browser.export_storage_state = AsyncMock(return_value=True)
    return browser


def _write_source_state(tmp_path, *, runtime_id: str, login_generation: str = "gen-1"):
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "Default").mkdir(parents=True, exist_ok=True)
    (profile_dir / "Default" / "Cookies").write_text("placeholder")
    portable_cookie_path(profile_dir).write_text(
        json.dumps([{"name": "li_at", "domain": ".linkedin.com"}])
    )
    source_state_path(profile_dir).write_text(
        json.dumps(
            {
                "version": 1,
                "source_runtime_id": runtime_id,
                "login_generation": login_generation,
                "created_at": "2026-03-12T17:00:00Z",
                "profile_path": str(profile_dir),
                "cookies_path": str(portable_cookie_path(profile_dir)),
            }
        )
    )
    return profile_dir


def _write_runtime_state(
    tmp_path,
    runtime_id: str,
    *,
    source_runtime_id: str = "macos-arm64-host",
    source_login_generation: str = "gen-1",
    with_storage_state: bool = True,
):
    profile_dir = runtime_profile_dir(runtime_id, tmp_path / "profile")
    profile_dir.mkdir(parents=True, exist_ok=True)
    (profile_dir / "Default").mkdir(parents=True, exist_ok=True)
    (profile_dir / "Default" / "Cookies").write_text("placeholder")
    storage_state_path = runtime_storage_state_path(runtime_id, tmp_path / "profile")
    if with_storage_state:
        storage_state_path.parent.mkdir(parents=True, exist_ok=True)
        storage_state_path.write_text("{}")
    runtime_state_path(runtime_id, tmp_path / "profile").write_text(
        json.dumps(
            {
                "version": 1,
                "runtime_id": runtime_id,
                "source_runtime_id": source_runtime_id,
                "source_login_generation": source_login_generation,
                "created_at": "2026-03-12T17:10:00Z",
                "committed_at": "2026-03-12T17:10:05Z",
                "profile_path": str(profile_dir),
                "storage_state_path": str(storage_state_path),
                "commit_method": "checkpoint_restart",
            }
        )
    )
    return profile_dir


@pytest.mark.asyncio
async def test_get_or_create_browser_requires_source_state():
    from linkedin_mcp_server.core import AuthenticationError

    with pytest.raises(AuthenticationError):
        await get_or_create_browser()


@pytest.mark.asyncio
async def test_same_runtime_uses_source_profile(tmp_path):
    _write_source_state(tmp_path, runtime_id="macos-arm64-host")
    source_browser = _make_mock_browser()

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="macos-arm64-host",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=source_browser,
        ) as ctor,
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        result = await get_or_create_browser()

    assert result is source_browser
    ctor.assert_called_once()
    assert ctor.call_args.kwargs["user_data_dir"] == tmp_path / "profile"
    source_browser.import_cookies.assert_not_awaited()


@pytest.mark.asyncio
async def test_same_runtime_restores_a_store_that_opened_empty(tmp_path):
    """The portable file is loaded before anything navigates.

    A hot cookie-store journal rolls back on the next open. The jar is then
    empty while ``cookies.json`` still holds the session, and the first
    navigation is what would be exported back over that file.
    """
    profile_dir = _write_source_state(tmp_path, runtime_id="windows-amd64-host")
    source_browser = _make_mock_browser()
    order: list[str] = []

    async def read_cookies() -> list[dict[str, str]]:
        order.append("cookies")
        return []

    async def import_cookies(path: object, preset_name: str | None = None) -> bool:
        order.append("import")
        assert path == portable_cookie_path(profile_dir)
        assert preset_name is None
        return True

    async def goto(*args: object, **kwargs: object) -> None:
        order.append("goto")

    source_browser.context.cookies = read_cookies
    source_browser.import_cookies = import_cookies
    source_browser.page.goto = goto

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="windows-amd64-host",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=source_browser,
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        result = await get_or_create_browser()

    assert result is source_browser
    assert order.index("import") < order.index("goto")


@pytest.mark.asyncio
async def test_a_restricted_account_stops_the_startup_feed_check(tmp_path):
    """Not a dead session: the caller must not retire it and log in again."""
    profile_dir = _write_source_state(tmp_path, runtime_id="macos-arm64-host")
    source_browser = _make_mock_browser()
    source_browser.page.url = (
        "https://www.linkedin.com/flagship-web/login/login-restriction/"
    )

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="macos-arm64-host",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=source_browser,
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
            new_callable=AsyncMock,
            return_value=False,
        ),
        pytest.raises(AccountRestrictedError, match="identity verification"),
    ):
        await get_or_create_browser()

    source_browser.close.assert_awaited()
    assert source_state_path(profile_dir).exists()
    assert (profile_dir / "Default" / "Cookies").exists()


@pytest.mark.asyncio
async def test_same_runtime_clicks_remember_me_during_feed_validation(tmp_path):
    _write_source_state(tmp_path, runtime_id="macos-arm64-host")
    source_browser = _make_mock_browser()

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="macos-arm64-host",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=source_browser,
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
            new_callable=AsyncMock,
            return_value=True,
        ) as remember_me,
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        result = await get_or_create_browser()

    assert result is source_browser
    assert source_browser.page.goto.await_count == 2
    assert remember_me.await_count == 1


@pytest.mark.asyncio
async def test_feed_auth_retries_feed_after_remember_me_error_recovery():
    browser = _make_mock_browser()
    browser.page.goto = AsyncMock(
        side_effect=[Exception("net::ERR_TOO_MANY_REDIRECTS"), None]
    )

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
            new_callable=AsyncMock,
            return_value=True,
        ) as remember_me,
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        assert await _feed_auth_succeeds(browser) is True

    assert browser.page.goto.await_count == 2
    remember_me.assert_awaited_once()


@pytest.mark.asyncio
async def test_feed_auth_records_single_post_recovery_trace():
    browser = _make_mock_browser()
    browser.page.goto = AsyncMock(
        side_effect=[Exception("net::ERR_TOO_MANY_REDIRECTS"), None]
    )

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
            new_callable=AsyncMock,
            return_value=True,
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.record_page_trace",
            new_callable=AsyncMock,
        ) as record_page_trace,
    ):
        assert await _feed_auth_succeeds(browser) is True

    steps = [call.args[1] for call in record_page_trace.await_args_list]
    assert "feed-after-remember-me-error-recovery" in steps
    assert "feed-navigation-error-before-remember-me-retry" not in steps


@pytest.mark.asyncio
async def test_experimental_derived_runtime_reuses_matching_committed_profile(
    tmp_path, monkeypatch
):
    _write_source_state(tmp_path, runtime_id="macos-arm64-host")
    derived_profile = _write_runtime_state(tmp_path, "linux-amd64-container")
    derived_browser = _make_mock_browser()
    monkeypatch.setenv("LINKEDIN_EXPERIMENTAL_PERSIST_DERIVED_SESSION", "1")

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="linux-amd64-container",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=derived_browser,
        ) as ctor,
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        result = await get_or_create_browser()

    assert result is derived_browser
    assert ctor.call_args.kwargs["user_data_dir"] == derived_profile
    derived_browser.import_cookies.assert_not_awaited()
    derived_browser.export_storage_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_default_foreign_runtime_bridges_fresh_each_startup(tmp_path):
    _write_source_state(
        tmp_path, runtime_id="macos-arm64-host", login_generation="gen-2"
    )
    _write_runtime_state(
        tmp_path,
        "linux-amd64-container",
        source_login_generation="gen-2",
    )
    first_browser = _make_mock_browser()
    first_browser.import_cookies = AsyncMock(return_value=True)

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="linux-amd64-container",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=first_browser,
        ) as ctor,
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        result = await get_or_create_browser()

    expected_profile = runtime_profile_dir(
        "linux-amd64-container", tmp_path / "profile"
    )
    assert result is first_browser
    assert ctor.call_count == 1
    assert ctor.call_args.kwargs["user_data_dir"] == expected_profile
    first_browser.import_cookies.assert_awaited_once_with(
        portable_cookie_path(tmp_path / "profile")
    )
    first_browser.export_storage_state.assert_not_awaited()
    first_browser.close.assert_not_awaited()
    assert not runtime_state_path(
        "linux-amd64-container", tmp_path / "profile"
    ).exists()


@pytest.mark.asyncio
async def test_experimental_missing_derived_runtime_bridges_and_checkpoint_commits(
    tmp_path, monkeypatch
):
    _write_source_state(
        tmp_path, runtime_id="macos-arm64-host", login_generation="gen-2"
    )
    first_browser = _make_mock_browser()
    first_browser.import_cookies = AsyncMock(return_value=True)
    reopened_browser = _make_mock_browser()
    monkeypatch.setenv("LINKEDIN_EXPERIMENTAL_PERSIST_DERIVED_SESSION", "1")

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="linux-amd64-container",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            side_effect=[first_browser, reopened_browser],
        ) as ctor,
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        result = await get_or_create_browser()

    expected_profile = runtime_profile_dir(
        "linux-amd64-container", tmp_path / "profile"
    )
    expected_storage = runtime_storage_state_path(
        "linux-amd64-container", tmp_path / "profile"
    )
    assert result is reopened_browser
    assert ctor.call_count == 2
    assert ctor.call_args_list[0].kwargs["user_data_dir"] == expected_profile
    assert ctor.call_args_list[1].kwargs["user_data_dir"] == expected_profile
    first_browser.import_cookies.assert_awaited_once_with(
        portable_cookie_path(tmp_path / "profile")
    )
    first_browser.export_storage_state.assert_awaited_once_with(
        expected_storage,
        indexed_db=True,
    )
    first_browser.close.assert_awaited_once()
    runtime_state = json.loads(
        runtime_state_path("linux-amd64-container", tmp_path / "profile").read_text()
    )
    assert runtime_state["source_login_generation"] == "gen-2"
    assert runtime_state["storage_state_path"] == str(expected_storage.resolve())


@pytest.mark.asyncio
async def test_debug_skip_checkpoint_restart_keeps_fresh_bridged_browser(
    tmp_path, monkeypatch
):
    _write_source_state(
        tmp_path, runtime_id="macos-arm64-host", login_generation="gen-2"
    )
    first_browser = _make_mock_browser()
    first_browser.import_cookies = AsyncMock(return_value=True)
    monkeypatch.setenv("LINKEDIN_EXPERIMENTAL_PERSIST_DERIVED_SESSION", "1")
    monkeypatch.setenv("LINKEDIN_DEBUG_SKIP_CHECKPOINT_RESTART", "1")

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="linux-amd64-container",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=first_browser,
        ) as ctor,
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        result = await get_or_create_browser()

    assert result is first_browser
    assert ctor.call_count == 1
    first_browser.import_cookies.assert_awaited_once_with(
        portable_cookie_path(tmp_path / "profile")
    )
    first_browser.export_storage_state.assert_not_awaited()
    first_browser.close.assert_not_awaited()
    assert not runtime_state_path(
        "linux-amd64-container", tmp_path / "profile"
    ).exists()


@pytest.mark.asyncio
async def test_debug_bridge_every_startup_skips_matching_committed_profile(
    tmp_path, monkeypatch
):
    _write_source_state(
        tmp_path, runtime_id="macos-arm64-host", login_generation="gen-2"
    )
    _write_runtime_state(
        tmp_path,
        "linux-amd64-container",
        source_login_generation="gen-2",
    )
    first_browser = _make_mock_browser()
    first_browser.import_cookies = AsyncMock(return_value=True)
    monkeypatch.setenv("LINKEDIN_EXPERIMENTAL_PERSIST_DERIVED_SESSION", "1")
    monkeypatch.setenv("LINKEDIN_DEBUG_BRIDGE_EVERY_STARTUP", "1")
    monkeypatch.setenv("LINKEDIN_DEBUG_SKIP_CHECKPOINT_RESTART", "1")

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="linux-amd64-container",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=first_browser,
        ) as ctor,
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        result = await get_or_create_browser()

    expected_profile = runtime_profile_dir(
        "linux-amd64-container", tmp_path / "profile"
    )
    assert result is first_browser
    assert ctor.call_count == 1
    assert ctor.call_args.kwargs["user_data_dir"] == expected_profile
    first_browser.import_cookies.assert_awaited_once_with(
        portable_cookie_path(tmp_path / "profile")
    )
    first_browser.export_storage_state.assert_not_awaited()


@pytest.mark.asyncio
async def test_debug_bridge_cookie_set_flows_through_foreign_runtime_bridge(
    tmp_path, monkeypatch
):
    _write_source_state(
        tmp_path, runtime_id="macos-arm64-host", login_generation="gen-2"
    )
    first_browser = _make_mock_browser()
    first_browser.import_cookies = AsyncMock(return_value=True)
    monkeypatch.setenv("LINKEDIN_DEBUG_BRIDGE_COOKIE_SET", "bridge_core")

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="linux-amd64-container",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=first_browser,
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        await get_or_create_browser()

    first_browser.import_cookies.assert_awaited_once_with(
        portable_cookie_path(tmp_path / "profile")
    )


@pytest.mark.asyncio
async def test_experimental_stale_derived_runtime_rebuilds_from_new_generation(
    tmp_path, monkeypatch
):
    _write_source_state(
        tmp_path, runtime_id="macos-arm64-host", login_generation="gen-3"
    )
    stale_profile = _write_runtime_state(
        tmp_path,
        "linux-amd64-container",
        source_login_generation="old-gen",
    )
    old_marker = stale_profile / "stale.txt"
    old_marker.write_text("stale")
    first_browser = _make_mock_browser()
    first_browser.import_cookies = AsyncMock(return_value=True)
    reopened_browser = _make_mock_browser()
    monkeypatch.setenv("LINKEDIN_EXPERIMENTAL_PERSIST_DERIVED_SESSION", "1")

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="linux-amd64-container",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            side_effect=[first_browser, reopened_browser],
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ),
    ):
        await get_or_create_browser()

    assert not old_marker.exists()
    runtime_state = json.loads(
        runtime_state_path("linux-amd64-container", tmp_path / "profile").read_text()
    )
    assert runtime_state["source_login_generation"] == "gen-3"


@pytest.mark.asyncio
async def test_experimental_matching_derived_runtime_failure_rebridges_from_source(
    tmp_path, monkeypatch
):
    _write_source_state(tmp_path, runtime_id="macos-arm64-host")
    _write_runtime_state(tmp_path, "linux-amd64-container")
    invalid_browser = _make_mock_browser()
    bridged_browser = _make_mock_browser()
    bridged_browser.import_cookies = AsyncMock(return_value=True)
    monkeypatch.setenv("LINKEDIN_EXPERIMENTAL_PERSIST_DERIVED_SESSION", "1")
    monkeypatch.setenv("LINKEDIN_DEBUG_SKIP_CHECKPOINT_RESTART", "1")

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="linux-amd64-container",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            side_effect=[invalid_browser, bridged_browser],
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            side_effect=["login title: linkedin login", None],
        ),
    ):
        result = await get_or_create_browser()

    assert result is bridged_browser
    invalid_browser.close.assert_awaited_once()
    invalid_browser.import_cookies.assert_not_awaited()
    bridged_browser.import_cookies.assert_awaited_once_with(
        portable_cookie_path(tmp_path / "profile")
    )


@pytest.mark.asyncio
async def test_same_runtime_start_failure_closes_browser(tmp_path):
    _write_source_state(tmp_path, runtime_id="macos-arm64-host")
    source_browser = _make_mock_browser()
    source_browser.start = AsyncMock(side_effect=RuntimeError("start failed"))

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="macos-arm64-host",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=source_browser,
        ),
        pytest.raises(RuntimeError, match="start failed"),
    ):
        await get_or_create_browser()

    source_browser.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_default_foreign_runtime_start_failure_closes_browser(tmp_path):
    _write_source_state(tmp_path, runtime_id="macos-arm64-host")
    first_browser = _make_mock_browser()
    first_browser.start = AsyncMock(side_effect=RuntimeError("start failed"))

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="linux-amd64-container",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=first_browser,
        ),
        pytest.raises(RuntimeError, match="start failed"),
    ):
        await get_or_create_browser()

    first_browser.close.assert_awaited_once()
    assert not runtime_profile_dir(
        "linux-amd64-container", tmp_path / "profile"
    ).exists()
    assert not runtime_state_path(
        "linux-amd64-container", tmp_path / "profile"
    ).exists()


@pytest.mark.asyncio
async def test_experimental_checkpoint_reopen_failure_clears_runtime_dir(
    tmp_path, monkeypatch
):
    from linkedin_mcp_server.core import AuthenticationError

    _write_source_state(
        tmp_path, runtime_id="macos-arm64-host", login_generation="gen-2"
    )
    first_browser = _make_mock_browser()
    first_browser.import_cookies = AsyncMock(return_value=True)
    reopened_browser = _make_mock_browser()
    monkeypatch.setenv("LINKEDIN_EXPERIMENTAL_PERSIST_DERIVED_SESSION", "1")

    barrier_mock = AsyncMock(side_effect=[None, "checkpoint"])
    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="linux-amd64-container",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            side_effect=[first_browser, reopened_browser],
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            barrier_mock,
        ),
        pytest.raises(AuthenticationError),
    ):
        await get_or_create_browser()

    assert not runtime_state_path(
        "linux-amd64-container", tmp_path / "profile"
    ).exists()
    assert not runtime_profile_dir(
        "linux-amd64-container", tmp_path / "profile"
    ).exists()
    reopened_browser.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_experimental_reopen_start_failure_closes_reopened_browser(
    tmp_path, monkeypatch
):
    _write_source_state(
        tmp_path, runtime_id="macos-arm64-host", login_generation="gen-2"
    )
    first_browser = _make_mock_browser()
    first_browser.import_cookies = AsyncMock(return_value=True)
    reopened_browser = _make_mock_browser()
    reopened_browser.start = AsyncMock(side_effect=RuntimeError("reopen failed"))
    monkeypatch.setenv("LINKEDIN_EXPERIMENTAL_PERSIST_DERIVED_SESSION", "1")

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="linux-amd64-container",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            side_effect=[first_browser, reopened_browser],
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            new_callable=AsyncMock,
            return_value=None,
        ),
        pytest.raises(RuntimeError, match="reopen failed"),
    ):
        await get_or_create_browser()

    reopened_browser.close.assert_awaited_once()
    assert not runtime_state_path(
        "linux-amd64-container", tmp_path / "profile"
    ).exists()
    assert not runtime_profile_dir(
        "linux-amd64-container", tmp_path / "profile"
    ).exists()


@pytest.mark.asyncio
async def test_experimental_bridge_validation_failure_before_commit_clears_runtime_dir(
    tmp_path, monkeypatch
):
    from linkedin_mcp_server.core import AuthenticationError

    _write_source_state(
        tmp_path, runtime_id="macos-arm64-host", login_generation="gen-2"
    )
    first_browser = _make_mock_browser()
    first_browser.import_cookies = AsyncMock(return_value=True)
    monkeypatch.setenv("LINKEDIN_EXPERIMENTAL_PERSIST_DERIVED_SESSION", "1")

    barrier_mock = AsyncMock(return_value="login title: linkedin login")
    with (
        patch(
            "linkedin_mcp_server.drivers.browser.get_runtime_id",
            return_value="linux-amd64-container",
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=first_browser,
        ),
        patch(
            "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
            barrier_mock,
        ),
        pytest.raises(AuthenticationError),
    ):
        await get_or_create_browser()

    assert not runtime_state_path(
        "linux-amd64-container", tmp_path / "profile"
    ).exists()
    assert not runtime_profile_dir(
        "linux-amd64-container", tmp_path / "profile"
    ).exists()


@pytest.mark.asyncio
async def test_validate_imported_cookies_returns_feed_result(tmp_path, monkeypatch):
    browser = _make_mock_browser()
    browser.import_cookies = AsyncMock(return_value=True)
    cookie_path = tmp_path / "cookies.json"
    cookie_path.write_text(json.dumps([{"name": "li_at"}]))

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=browser,
        ),
        patch(
            "linkedin_mcp_server.drivers.browser._feed_auth_succeeds",
            new_callable=AsyncMock,
            return_value=True,
        ) as feed_ok,
    ):
        result = await validate_imported_cookies(cookie_path, tmp_path / "profile")

    assert result is True
    feed_ok.assert_awaited_once()
    browser.import_cookies.assert_awaited_once_with(
        cookie_path, preset_name="bridge_core"
    )
    browser.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_validate_imported_cookies_returns_false_when_feed_auth_fails(
    tmp_path,
):
    # Import succeeds but the session is expired -> feed auth fails. The common
    # real-world case: importable-but-expired cookies.
    browser = _make_mock_browser()
    browser.import_cookies = AsyncMock(return_value=True)
    cookie_path = tmp_path / "cookies.json"
    cookie_path.write_text(json.dumps([{"name": "li_at"}]))

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=browser,
        ),
        patch(
            "linkedin_mcp_server.drivers.browser._feed_auth_succeeds",
            new_callable=AsyncMock,
            return_value=False,
        ) as feed_ok,
    ):
        result = await validate_imported_cookies(cookie_path, tmp_path / "profile")

    assert result is False
    feed_ok.assert_awaited_once()
    browser.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_validate_imported_cookies_short_circuits_on_import_failure(
    tmp_path,
):
    browser = _make_mock_browser()
    browser.import_cookies = AsyncMock(return_value=False)
    cookie_path = tmp_path / "cookies.json"
    cookie_path.write_text(json.dumps([{"name": "li_at"}]))

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=browser,
        ),
        patch(
            "linkedin_mcp_server.drivers.browser._feed_auth_succeeds",
            new_callable=AsyncMock,
            return_value=True,
        ) as feed_ok,
    ):
        result = await validate_imported_cookies(cookie_path, tmp_path / "profile")

    assert result is False
    feed_ok.assert_not_awaited()  # short-circuits before the feed check
    browser.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_validate_imported_cookies_closes_browser_on_error(tmp_path):
    browser = _make_mock_browser()
    browser.page.goto = AsyncMock(side_effect=RuntimeError("nav boom"))
    cookie_path = tmp_path / "cookies.json"
    cookie_path.write_text(json.dumps([{"name": "li_at"}]))

    with (
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=browser,
        ),
        pytest.raises(RuntimeError, match="nav boom"),
    ):
        await validate_imported_cookies(cookie_path, tmp_path / "profile")

    browser.close.assert_awaited_once()


@pytest.mark.asyncio
async def test_validate_uses_local_manager_not_singleton(tmp_path):
    browser = _make_mock_browser()
    browser.import_cookies = AsyncMock(return_value=True)
    cookie_path = tmp_path / "cookies.json"
    cookie_path.write_text(json.dumps([{"name": "li_at"}]))

    reset_browser_for_testing()
    with (
        patch(
            "linkedin_mcp_server.drivers.browser.BrowserManager",
            return_value=browser,
        ),
        patch(
            "linkedin_mcp_server.drivers.browser._feed_auth_succeeds",
            new_callable=AsyncMock,
            return_value=True,
        ),
    ):
        await validate_imported_cookies(cookie_path, tmp_path / "profile")

    # The singleton globals must remain untouched by the import validator.
    assert browser_module._browser is None
    assert browser_module._browser_cookie_export_path is None


@pytest.mark.asyncio
async def test_concurrent_get_or_create_creates_single_browser(monkeypatch):
    """Two concurrent callers (a tool call and a background caller resuming at
    startup) must not both launch a browser against the same profile."""
    import asyncio
    from typing import Any, cast

    from linkedin_mcp_server.drivers import browser as browser_module

    # Clean starting state regardless of test order; auto-restored at teardown.
    monkeypatch.setattr(browser_module, "_browser", None)

    calls = {"n": 0}
    sentinel = cast(Any, object())

    async def fake_create():
        calls["n"] += 1
        await asyncio.sleep(0.02)  # hold the lock so the second caller waits
        browser_module._browser = sentinel
        return sentinel

    monkeypatch.setattr(browser_module, "_create_browser", fake_create)
    first, second = await asyncio.gather(
        get_or_create_browser(), get_or_create_browser()
    )
    assert first is sentinel and second is sentinel
    assert calls["n"] == 1


class TestRepeatedCancelsDuringStartupCleanup:
    """A second cancel must not walk out of a cleanup carrying no verdict.

    ``BrowserManager.close()`` takes its handles before its first await, so a
    cancel landing inside it leaves the manager empty with Chromium possibly
    still on the profile. The startup cleanups used to await it bare: the first
    cancel failed the startup and entered the cleanup, the second escaped it,
    ``_create_browser`` released the crash guardian and the profile lease on the
    way out, and the next launch was free to open a second browser on a profile
    the first may still have been holding. One cancel is a tool timeout, the
    second is server shutdown racing it; neither is exotic.
    """

    @staticmethod
    def _wire(tmp_path, monkeypatch, *, close_proves: bool):
        _write_source_state(tmp_path, runtime_id="macos-arm64-host")
        browser = _make_mock_browser()
        in_cleanup = asyncio.Event()
        may_finish = asyncio.Event()
        closes: list[bool] = []

        async def close() -> bool:
            in_cleanup.set()
            await may_finish.wait()
            closes.append(close_proves)
            return close_proves

        browser.close = AsyncMock(side_effect=close)

        async def cancelled_feed_check(*_args, **_kwargs) -> bool:
            raise asyncio.CancelledError

        released: list[str] = []
        monkeypatch.setattr(browser_module, "start_browser_guardian", lambda _fd: None)
        monkeypatch.setattr(
            browser_module, "release_browser_guardian", lambda: released.append("go")
        )
        monkeypatch.setattr(browser_module, "_feed_auth_succeeds", cancelled_feed_check)
        monkeypatch.setattr(
            browser_module, "get_runtime_id", lambda: "macos-arm64-host"
        )
        monkeypatch.setattr(browser_module, "BrowserManager", lambda **_kw: browser)
        return browser, in_cleanup, may_finish, closes, released

    @staticmethod
    async def _two_cancels(task: asyncio.Task, may_finish: asyncio.Event) -> None:
        """Land two cancels inside the cleanup and prove neither got out."""
        for _ in range(2):
            task.cancel()
            for _ in range(4):
                await asyncio.sleep(0)
            assert not task.done(), "a cancel escaped the cleanup"
        may_finish.set()

    async def test_an_unproven_close_keeps_the_lease_and_the_guardian(
        self, tmp_path, monkeypatch
    ):
        browser, in_cleanup, may_finish, closes, released = self._wire(
            tmp_path, monkeypatch, close_proves=False
        )

        task = asyncio.ensure_future(get_or_create_browser())
        await in_cleanup.wait()
        await self._two_cancels(task, may_finish)

        with pytest.raises(BrowserShutdownUnconfirmedError):
            await task

        assert closes == [False], "the close verdict was never obtained"
        assert browser_module._browser is None, "the manager became the singleton"
        assert released == [], "the crash guardian was released without a verdict"
        lease = browser_module._browser_lease
        assert lease is not None, "the profile was handed back unproven"
        assert lease.browser_open is True

    async def test_a_proved_close_still_re_raises_the_original_failure(
        self, tmp_path, monkeypatch
    ):
        """Nothing is swallowed: the cancellation that failed the startup is it."""
        browser, in_cleanup, may_finish, closes, released = self._wire(
            tmp_path, monkeypatch, close_proves=True
        )

        task = asyncio.ensure_future(get_or_create_browser())
        await in_cleanup.wait()
        await self._two_cancels(task, may_finish)

        with pytest.raises(asyncio.CancelledError):
            await task

        assert closes == [True]
        assert browser_module._browser is None
        # Proved gone, so the profile may go back -- and only now.
        assert released == ["go"]
        assert browser_module._browser_lease is None


class TestProxyLaunchOptions:
    """The proxy must reach every browser this module launches."""

    def test_no_proxy_omits_the_key(self):
        launch_options, _ = browser_module._launch_options()
        assert "proxy" not in launch_options

    def test_configured_proxy_is_passed_through(self):
        browser_module.get_config().browser.proxy_server = "http://gate.example:7000"
        browser_module.get_config().browser.proxy_username = "user"
        browser_module.get_config().browser.proxy_password = "pw"
        launch_options, _ = browser_module._launch_options()
        assert launch_options["proxy"] == {
            "server": "http://gate.example:7000",
            "username": "user",
            "password": "pw",
        }

    def test_credentials_are_not_logged(self, caplog):
        browser_module.get_config().browser.proxy_server = "http://gate.example:7000"
        browser_module.get_config().browser.proxy_username = "user"
        browser_module.get_config().browser.proxy_password = "s3cr3t"
        with caplog.at_level(logging.INFO):
            browser_module._launch_options()
        assert "gate.example" in caplog.text
        assert "s3cr3t" not in caplog.text

    def test_a_proxy_keeps_webrtc_off_the_direct_route(self):
        """Without this, WebRTC hands the page the real address over UDP.

        Measured against a real STUN server: the page saw the proxy's address
        in the HTTP request and the machine's real IPv4 and IPv6 in the ICE
        candidates simultaneously, which makes the proxy pointless against
        anyone who correlates the two.
        """
        browser_module.get_config().browser.proxy_server = "http://gate.example:7000"
        launch_options, _ = browser_module._launch_options()

        args = launch_options["args"]
        assert "--webrtc-ip-handling-policy=disable_non_proxied_udp" in args
        # Both spellings: full Chrome reads the plain one through the
        # command-line pref store, chrome-headless-shell reads only the
        # --force- variant. Passing one covers half the browser ladder.
        assert "--force-webrtc-ip-handling-policy=disable_non_proxied_udp" in args

    def test_no_proxy_leaves_webrtc_alone(self):
        """With a direct connection there is no bypass to prevent.

        The switches do not merely mask the address, they stop ICE from
        producing candidates at all, so applying them unconditionally would
        disable a working browser capability for no benefit.
        """
        launch_options, _ = browser_module._launch_options()
        assert "args" not in launch_options

    @pytest.mark.asyncio
    async def test_proxy_reaches_the_browser_manager(self, tmp_path):
        _write_source_state(tmp_path, runtime_id="macos-arm64-host")
        browser_module.get_config().browser.proxy_server = "http://gate.example:7000"
        source_browser = _make_mock_browser()

        with (
            patch(
                "linkedin_mcp_server.drivers.browser.get_runtime_id",
                return_value="macos-arm64-host",
            ),
            patch(
                "linkedin_mcp_server.drivers.browser.BrowserManager",
                return_value=source_browser,
            ) as ctor,
            patch(
                "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
                new_callable=AsyncMock,
                return_value=None,
            ),
        ):
            await get_or_create_browser()

        assert ctor.call_args.kwargs["proxy"] == {"server": "http://gate.example:7000"}


class TestProxyFailureIsNotAnAuthFailure:
    """A dead proxy must not be reported as an expired LinkedIn session.

    Without this the feed check swallows the navigation error, the caller
    concludes the stored profile is invalid, and the user is told to run
    --login: advice that cannot fix a proxy and that retires a good profile.
    """

    @pytest.mark.asyncio
    async def test_proxy_navigation_error_raises_proxy_error(self, monkeypatch):
        browser_module.get_config().browser.proxy_server = "http://gate.example:7000"
        monkeypatch.setattr(
            "linkedin_mcp_server.config.get_config",
            browser_module.get_config,
        )
        browser = _make_mock_browser()
        browser.page.goto = AsyncMock(
            side_effect=Exception("net::ERR_PROXY_CONNECTION_FAILED at …")
        )

        with pytest.raises(ProxyConnectionError, match="gate.example"):
            await _feed_auth_succeeds(browser)

    @pytest.mark.asyncio
    async def test_proxy_error_survives_the_remember_me_retry(self, monkeypatch):
        # The recursive retries run inside the same try, so an inner
        # ProxyConnectionError would otherwise be caught by the outer except.
        browser_module.get_config().browser.proxy_server = "http://gate.example:7000"
        monkeypatch.setattr(
            "linkedin_mcp_server.config.get_config",
            browser_module.get_config,
        )
        browser = _make_mock_browser()
        # The first navigation must succeed so the remember-me branch is taken
        # and _feed_auth_succeeds calls itself; only the retry hits the proxy
        # fault. Failing on the first call would never reach the recursion and
        # would silently duplicate the test above.
        browser.page.goto = AsyncMock(
            side_effect=[None, Exception("net::ERR_TUNNEL_CONNECTION_FAILED")]
        )

        with (
            patch(
                "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=True,
            ) as resolver,
            pytest.raises(ProxyConnectionError),
        ):
            await _feed_auth_succeeds(browser)

        assert browser.page.goto.await_count == 2
        resolver.assert_awaited()

    @pytest.mark.asyncio
    async def test_proxy_password_is_not_in_the_message(self, monkeypatch):
        browser_module.get_config().browser.proxy_server = "http://gate.example:7000"
        browser_module.get_config().browser.proxy_password = "s3cr3t"
        monkeypatch.setattr(
            "linkedin_mcp_server.config.get_config",
            browser_module.get_config,
        )
        browser = _make_mock_browser()
        browser.page.goto = AsyncMock(
            side_effect=Exception("net::ERR_PROXY_CONNECTION_FAILED user:s3cr3t@gate")
        )

        with pytest.raises(ProxyConnectionError) as excinfo:
            await _feed_auth_succeeds(browser)
        assert "s3cr3t" not in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_ordinary_navigation_error_still_returns_false(self, monkeypatch):
        # The existing behaviour for a genuinely broken session is unchanged.
        monkeypatch.setattr(
            "linkedin_mcp_server.config.get_config",
            browser_module.get_config,
        )
        browser = _make_mock_browser()
        browser.page.goto = AsyncMock(
            side_effect=Exception("net::ERR_TOO_MANY_REDIRECTS")
        )

        with patch(
            "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
            new_callable=AsyncMock,
            return_value=False,
        ):
            assert await _feed_auth_succeeds(browser) is False


def _documents(browser: MagicMock, *, committed: bool) -> None:
    """Give each read of ``performance.timeOrigin`` the document it would see.

    A committed navigation replaces the document, so the read after it
    differs from the one before; one that never committed reads the same.
    """
    origins = iter([1.0, 2.0 if committed else 1.0])

    async def evaluate(expression, *args):
        if "timeOrigin" in expression:
            return next(origins)
        return "Feed"

    browser.page.evaluate = AsyncMock(side_effect=evaluate)


class TestAmbiguousProxyFailureKeepsTheSession:
    """A navigation that fails outright under a proxy is not a dead session.

    Wrong proxy credentials produce no proxy error code: Chromium retries the
    challenge until the page times out. Reading that as an invalid session
    hands the caller an AuthenticationError, whose recovery moves the stored
    profile aside and reruns login through the same broken proxy.
    """

    @pytest.mark.asyncio
    async def test_timeout_under_a_proxy_raises_instead_of_false(self, monkeypatch):
        browser_module.get_config().browser.proxy_server = "http://gate.example:7000"
        monkeypatch.setattr(
            "linkedin_mcp_server.config.get_config", browser_module.get_config
        )
        browser = _make_mock_browser()
        browser.page.goto = AsyncMock(
            side_effect=Exception("Page.goto: Timeout 30000ms exceeded.")
        )

        with (
            patch(
                "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            pytest.raises(ProxyConnectionError, match="gate.example"),
        ):
            await _feed_auth_succeeds(browser)

    @pytest.mark.asyncio
    async def test_the_same_timeout_without_a_proxy_still_returns_false(
        self, monkeypatch
    ):
        # Unchanged behaviour when no proxy is configured: a broken session
        # must still be reported as one.
        monkeypatch.setattr(
            "linkedin_mcp_server.config.get_config", browser_module.get_config
        )
        browser = _make_mock_browser()
        browser.page.goto = AsyncMock(
            side_effect=Exception("Page.goto: Timeout 30000ms exceeded.")
        )

        with patch(
            "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
            new_callable=AsyncMock,
            return_value=False,
        ):
            assert await _feed_auth_succeeds(browser) is False

    @pytest.mark.parametrize("proxy_server", [None, "http://gate.example:7000"])
    @pytest.mark.asyncio
    async def test_a_timeout_on_the_signed_in_feed_keeps_the_session(
        self, monkeypatch, proxy_server
    ):
        # The feed was served signed in and only missed the load event (#1582),
        # so the session is valid whatever sits in front of it.
        browser_module.get_config().browser.proxy_server = proxy_server
        monkeypatch.setattr(
            "linkedin_mcp_server.config.get_config", browser_module.get_config
        )
        browser = _make_mock_browser()
        browser.page.goto = AsyncMock(
            side_effect=Exception("Page.goto: Timeout 30000ms exceeded.")
        )
        browser.page.locator.return_value.count = AsyncMock(return_value=1)
        _documents(browser, committed=True)

        with patch(
            "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
            new_callable=AsyncMock,
            return_value=False,
        ):
            assert await _feed_auth_succeeds(browser) is True

    @pytest.mark.asyncio
    async def test_a_feed_the_navigation_never_replaced_still_returns_false(
        self, monkeypatch
    ):
        # An earlier signed-in feed left on screen by a navigation that never
        # committed says nothing about the session being checked now.
        monkeypatch.setattr(
            "linkedin_mcp_server.config.get_config", browser_module.get_config
        )
        browser = _make_mock_browser()
        browser.page.goto = AsyncMock(
            side_effect=Exception("Page.goto: Timeout 30000ms exceeded.")
        )
        browser.page.locator.return_value.count = AsyncMock(return_value=1)
        _documents(browser, committed=False)

        with patch(
            "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
            new_callable=AsyncMock,
            return_value=False,
        ):
            assert await _feed_auth_succeeds(browser) is False

    @pytest.mark.asyncio
    async def test_signed_in_navigation_off_the_feed_still_returns_false(
        self, monkeypatch
    ):
        # The navigation and nothing else stand behind the verdict: a page that
        # never reached the feed proves nothing about this navigation.
        monkeypatch.setattr(
            "linkedin_mcp_server.config.get_config", browser_module.get_config
        )
        browser = _make_mock_browser()
        browser.page.url = "https://www.linkedin.com/feedback/"
        browser.page.goto = AsyncMock(
            side_effect=Exception("Page.goto: Timeout 30000ms exceeded.")
        )
        browser.page.locator.return_value.count = AsyncMock(return_value=1)
        _documents(browser, committed=True)

        with patch(
            "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
            new_callable=AsyncMock,
            return_value=False,
        ):
            assert await _feed_auth_succeeds(browser) is False

    @pytest.mark.asyncio
    async def test_an_auth_barrier_under_a_proxy_still_reports_false(self, monkeypatch):
        # A barrier means a page loaded and LinkedIn refused it, which is real
        # evidence about the session, so the proxy must not mask it.
        browser_module.get_config().browser.proxy_server = "http://gate.example:7000"
        monkeypatch.setattr(
            "linkedin_mcp_server.config.get_config", browser_module.get_config
        )
        browser = _make_mock_browser()

        with (
            patch(
                "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
                new_callable=AsyncMock,
                return_value="login_wall",
            ),
        ):
            assert await _feed_auth_succeeds(browser) is False

    @pytest.mark.asyncio
    async def test_a_barrier_behind_a_failed_navigation_still_reports_false(
        self, monkeypatch
    ):
        # The sharp case: an expired session redirects /feed/ to /login and the
        # load event then times out. A URL and title survive that, so the
        # barrier is real evidence and must outrank the proxy explanation --
        # otherwise the derived-runtime re-bridge, which only catches
        # AuthenticationError, is skipped for a genuinely dead session.
        browser_module.get_config().browser.proxy_server = "http://gate.example:7000"
        monkeypatch.setattr(
            "linkedin_mcp_server.config.get_config", browser_module.get_config
        )
        browser = _make_mock_browser()
        browser.page.goto = AsyncMock(
            side_effect=Exception("Page.goto: Timeout 30000ms exceeded.")
        )
        browser.page.url = "https://www.linkedin.com/login"

        with (
            patch(
                "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
                new_callable=AsyncMock,
                return_value="auth blocker URL: /login",
            ),
        ):
            assert await _feed_auth_succeeds(browser) is False


class TestFeedFailureDoesNotLeakCredentials:
    """The trace and the log outlive the call, so both must be redacted.

    A driver error can quote the proxy URL. The trace is written to disk and
    the log is what users paste into issue reports, so redacting only the
    user-facing exception message is not enough.
    """

    @pytest.mark.asyncio
    async def test_trace_and_log_are_redacted(self, monkeypatch, caplog):
        config = browser_module.get_config()
        config.browser.proxy_server = "http://gate.example:7000"
        config.browser.proxy_username = "acctzone9"
        config.browser.proxy_password = "s3cr3t"
        monkeypatch.setattr(
            "linkedin_mcp_server.config.get_config", browser_module.get_config
        )
        browser = _make_mock_browser()
        # No proxy marker, so it reaches the trace and log below rather than
        # being converted straight away.
        browser.page.goto = AsyncMock(
            side_effect=Exception(
                "failed via http://acctzone9:s3cr3t@gate.example:7000"
            )
        )

        traces: list[str] = []

        async def capture_trace(_page, _step, extra=None):
            traces.append(str(extra))

        with (
            patch(
                "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
                new_callable=AsyncMock,
                return_value=None,
            ),
            patch(
                "linkedin_mcp_server.drivers.browser.record_page_trace", capture_trace
            ),
            caplog.at_level(logging.WARNING),
            pytest.raises(ProxyConnectionError),
        ):
            await _feed_auth_succeeds(browser)

        assert not any("s3cr3t" in trace for trace in traces)
        assert "s3cr3t" not in caplog.text
        assert "acctzone9" not in caplog.text


class TestTheFeedCheckNeedsLinkedInsPage:
    """The feed check gives a verdict only about a page LinkedIn served.

    A False here makes the caller retire the profile and open a login, and a
    True accepts the page as signed in, so a page LinkedIn did not serve has to
    raise instead, however late it arrived: the session says nothing about the
    network in front of it.
    """

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "landing",
        [
            "https://portal.invalid/interstitial",
            # Every title and route a LinkedIn sign-in has, on someone else's host.
            "https://portal.invalid/login",
            "https://linkedin.com.filter.example/feed/",
            "about:blank",
        ],
    )
    async def test_a_landing_off_linkedin_raises_instead_of_failing_auth(
        self, landing: str
    ):
        browser = _make_mock_browser()
        browser.page.url = landing
        browser.page.title = AsyncMock(return_value="LinkedIn Login")

        with (
            patch(
                "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=True,
            ) as remember_me,
            pytest.raises(OffLinkedInLandingError),
        ):
            await _feed_auth_succeeds(browser)

        remember_me.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_the_refusal_survives_the_remember_me_retry(self):
        # The retry runs inside the try whose handler answers False, so its
        # refusal would otherwise become an auth failure there.
        browser = _make_mock_browser()

        async def land_on_the_portal(*_args, **_kwargs) -> bool:
            browser.page.url = "https://portal.invalid/interstitial"
            return True

        with (
            patch(
                "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                side_effect=land_on_the_portal,
            ),
            pytest.raises(OffLinkedInLandingError),
        ):
            await _feed_auth_succeeds(browser)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "landing",
        [
            "https://www.linkedin.com/feed/",
            "https://de.linkedin.com/feed/",
            # Not the feed, but LinkedIn's, and without a barrier. A route on
            # LinkedIn's own host says nothing about the session expiring, and
            # False here retires the profile.
            "https://www.linkedin.com/",
            "https://www.linkedin.com/in/testuser/",
            "https://www.linkedin.com/mynetwork/",
            "https://www.linkedin.com/start/",
        ],
    )
    async def test_a_linkedin_landing_without_a_barrier_keeps_the_session(
        self, landing: str
    ):
        browser = _make_mock_browser()
        browser.page.url = landing

        with patch(
            "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
            new_callable=AsyncMock,
            return_value=False,
        ):
            assert await _feed_auth_succeeds(browser) is True

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("landing", "barrier"),
        [
            ("https://portal.invalid/interstitial", None),
            ("https://portal.invalid/feed/", None),
            ("https://portal.invalid/login", "login title: linkedin login"),
        ],
        ids=["would-fail", "would-pass", "barrier-before-redirect"],
    )
    async def test_a_redirect_during_the_awaited_checks_still_raises(
        self, landing: str, barrier: str | None
    ):
        """The feed was LinkedIn's on arrival and a portal's by the verdict.

        Whichever verdict the checks reached, False would retire the session
        and True would accept the portal's page as signed in.
        """
        browser = _make_mock_browser()

        async def redirect_while_checking(_page):
            browser.page.url = landing
            return barrier

        with (
            patch(
                "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
                side_effect=redirect_while_checking,
            ),
            pytest.raises(OffLinkedInLandingError, match="portal.invalid"),
        ):
            await _feed_auth_succeeds(browser)

    @pytest.mark.asyncio
    async def test_a_redirect_during_the_remember_me_wait_still_raises(self):
        browser = _make_mock_browser()

        async def redirect_while_waiting(*_args, **_kwargs) -> bool:
            browser.page.url = "https://portal.invalid/interstitial"
            return False

        with (
            patch(
                "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
                side_effect=redirect_while_waiting,
            ),
            pytest.raises(OffLinkedInLandingError, match="portal.invalid"),
        ):
            await _feed_auth_succeeds(browser)

    @pytest.mark.asyncio
    async def test_a_timed_out_navigation_onto_a_portal_raises(self):
        """No proxy, so without the refusal this was False and a retired session."""
        browser = _make_mock_browser()

        async def commit_the_portal_then_time_out(*_args, **_kwargs):
            browser.page.url = "https://portal.invalid/interstitial"
            raise Exception("Page.goto: Timeout 30000ms exceeded.")

        browser.page.goto = AsyncMock(side_effect=commit_the_portal_then_time_out)

        with (
            patch(
                "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            pytest.raises(OffLinkedInLandingError, match="portal.invalid"),
        ):
            await _feed_auth_succeeds(browser)

    @pytest.mark.asyncio
    async def test_a_redirect_during_the_error_path_checks_still_raises(self):
        browser = _make_mock_browser()
        browser.page.goto = AsyncMock(
            side_effect=Exception("Page.goto: Timeout 30000ms exceeded.")
        )

        async def redirect_while_checking(_page):
            browser.page.url = "https://portal.invalid/login"
            return "login title: linkedin login"

        with (
            patch(
                "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
                new_callable=AsyncMock,
                return_value=False,
            ),
            patch(
                "linkedin_mcp_server.drivers.browser.detect_auth_barrier_quick",
                side_effect=redirect_while_checking,
            ),
            pytest.raises(OffLinkedInLandingError, match="portal.invalid"),
        ):
            await _feed_auth_succeeds(browser)

    @pytest.mark.asyncio
    async def test_a_failed_request_keeps_its_existing_verdict(self):
        """The browser's own error page is the failure, not a landing."""
        browser = _make_mock_browser()

        async def fail_to_resolve(*_args, **_kwargs):
            browser.page.url = "chrome-error://chromewebdata/"
            raise Exception("net::ERR_NAME_NOT_RESOLVED")

        browser.page.goto = AsyncMock(side_effect=fail_to_resolve)

        with patch(
            "linkedin_mcp_server.drivers.browser.resolve_remember_me_prompt",
            new_callable=AsyncMock,
            return_value=False,
        ):
            assert await _feed_auth_succeeds(browser) is False

    @pytest.mark.asyncio
    async def test_startup_keeps_the_session_behind_a_portal(self, tmp_path):
        """The startup check reports the portal, not a stored profile gone bad."""
        _write_source_state(tmp_path, runtime_id="macos-arm64-host")
        source_browser = _make_mock_browser()
        source_browser.page.url = "https://portal.invalid/interstitial"

        with (
            patch(
                "linkedin_mcp_server.drivers.browser.get_runtime_id",
                return_value="macos-arm64-host",
            ),
            patch(
                "linkedin_mcp_server.drivers.browser.BrowserManager",
                return_value=source_browser,
            ),
            pytest.raises(OffLinkedInLandingError, match="portal.invalid"),
        ):
            await get_or_create_browser()

        source_browser.close.assert_awaited()


class TestTheCookieExportCannotStrandTheProfile:
    """Closing runs the export first, and it used to be able to hang there.

    ``export_cookies`` awaits a protocol call that has no deadline of its own,
    and on close it runs before the bounded teardown, with the singleton already
    cleared and the profile lease still held, inside a section that defers
    cancellation. A call that never answered therefore stranded the profile
    before anything bounded was reached and raised nothing for anyone to act on:
    no close result, no exception, no stand-down.
    """

    async def test_an_export_that_never_answers_gives_up(self):
        from unittest.mock import MagicMock, patch

        from linkedin_mcp_server.core import browser as core

        manager = core.BrowserManager.__new__(core.BrowserManager)
        context = MagicMock()

        async def never_answers():
            await asyncio.sleep(3600)

        context.cookies = never_answers
        manager._context = context

        with patch.object(core, "_CLEANUP_TIMEOUT_SECONDS", 0.2):
            began = asyncio.get_running_loop().time()
            exported = await manager.export_cookies("/tmp/never-written.json")
            took = asyncio.get_running_loop().time() - began

        # Reported as a failed export, not raised: the caller logs it and carries
        # on to the teardown, which is the part that must not be skipped.
        assert exported is False
        assert took < 2, f"the export was still unbounded ({took:.1f}s)"
