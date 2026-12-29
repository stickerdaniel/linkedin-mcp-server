import asyncio
import json
import logging
import sys

import pytest

from linkedin_mcp_server.config.schema import BrowserConfig
from linkedin_mcp_server.debug_trace import get_trace_dir, reset_trace_state_for_testing
from linkedin_mcp_server.logging_config import (
    CompactFormatter,
    MCPJSONFormatter,
    configure_logging,
    teardown_trace_logging,
)
from linkedin_mcp_server.server import create_mcp_server


def setup_function():
    reset_trace_state_for_testing()


def teardown_function():
    teardown_trace_logging()
    reset_trace_state_for_testing()


def test_configure_logging_registers_trace_cleanup_once(monkeypatch, tmp_path):
    registrations = []

    monkeypatch.setenv("USER_DATA_DIR", str(tmp_path / "profile"))
    monkeypatch.setattr(
        "linkedin_mcp_server.logging_config.atexit.register",
        lambda fn: registrations.append(fn),
    )
    monkeypatch.setattr(
        "linkedin_mcp_server.logging_config._TRACE_CLEANUP_REGISTERED",
        False,
    )

    configure_logging()
    configure_logging()

    assert registrations == [teardown_trace_logging]


def test_registered_trace_cleanup_removes_ephemeral_trace_dir(monkeypatch, tmp_path):
    registrations = []

    monkeypatch.setenv("USER_DATA_DIR", str(tmp_path / "profile"))
    monkeypatch.setattr(
        "linkedin_mcp_server.logging_config.atexit.register",
        lambda fn: registrations.append(fn),
    )
    monkeypatch.setattr(
        "linkedin_mcp_server.logging_config._TRACE_CLEANUP_REGISTERED",
        False,
    )

    configure_logging()
    trace_dir = get_trace_dir()

    assert trace_dir is not None
    assert trace_dir.exists()
    assert registrations == [teardown_trace_logging]

    registrations[0]()

    assert not trace_dir.exists()
    assert not any(
        handler
        for handler in logging.getLogger().handlers
        if isinstance(handler, logging.FileHandler)
    )


def _record(*, exc_info=None, stack_info=None):
    return logging.LogRecord(
        name="linkedin_mcp_server.cli_main",
        level=logging.ERROR,
        pathname=__file__,
        lineno=1,
        msg="Unexpected %s",
        args=("error",),
        exc_info=exc_info,
        sinfo=stack_info,
    )


def test_compact_format_prints_the_exception():
    try:
        raise ValueError("proxy refused")
    except ValueError:
        record = _record(exc_info=sys.exc_info())

    first, *rest = CompactFormatter().format(record).splitlines()

    assert first.endswith(" - cli_main - ERROR - Unexpected error")
    assert rest[0] == "Traceback (most recent call last):"
    assert rest[-1] == "ValueError: proxy refused"


def test_compact_format_prints_the_stack():
    record = _record(stack_info="Stack (most recent call last):\n  caller")

    lines = CompactFormatter().format(record).splitlines()

    assert lines[1:] == ["Stack (most recent call last):", "  caller"]


@pytest.mark.parametrize("exc_info", [None, False])
def test_compact_format_stays_on_one_line_without_an_exception(exc_info):
    line = CompactFormatter().format(_record(exc_info=exc_info))

    assert line.endswith(" - cli_main - ERROR - Unexpected error")
    assert "\n" not in line


@pytest.mark.parametrize("formatter", [CompactFormatter(), MCPJSONFormatter()])
def test_tracebacks_mask_the_proxy_credentials(formatter, monkeypatch):
    monkeypatch.setattr(
        "linkedin_mcp_server.core.proxy_errors._browser_config",
        lambda: BrowserConfig(
            proxy_server="http://gate:7000",
            proxy_username="zone-acct",
            proxy_password="s3cr3t p@ss",
        ),
    )
    try:
        try:
            raise OSError("launch http://zone-acct:s3cr3t%20p%40ss@gate:7000")
        except OSError as error:
            raise RuntimeError("Failed to start browser") from error
    except RuntimeError:
        record = _record(exc_info=sys.exc_info())

    output = formatter.format(record)

    assert "OSError: launch http://***:***@gate:7000" in output
    assert "RuntimeError: Failed to start browser" in output
    assert "zone-acct" not in output
    assert "s3cr3t" not in output


def test_json_format_carries_the_exception():
    try:
        raise ValueError("proxy refused")
    except ValueError:
        record = _record(exc_info=sys.exc_info())

    logged = json.loads(MCPJSONFormatter().format(record))

    assert logged["exception"].startswith("Traceback (most recent call last):")
    assert logged["exception"].endswith("ValueError: proxy refused")


async def _fail_a_task(name, error, monkeypatch):
    from linkedin_mcp_server import bootstrap

    async def fail():
        raise error

    state = bootstrap.get_bootstrap_state()
    task = asyncio.create_task(fail())
    monkeypatch.setattr(state, name, task)
    await asyncio.wait([task])
    await bootstrap._refresh_background_task_state()


async def _fail_a_setup(error, monkeypatch):
    await _fail_a_task("setup_task", error, monkeypatch)


async def _fail_a_login(error, monkeypatch):
    await _fail_a_task("login_task", error, monkeypatch)


async def _fail_a_page_read(error, monkeypatch):
    from linkedin_mcp_server.error_diagnostics import build_issue_diagnostics

    build_issue_diagnostics(error, context="extract_page")


@pytest.mark.parametrize("fail", [_fail_a_setup, _fail_a_login, _fail_a_page_read])
@pytest.mark.parametrize("json_format", [False, True])
async def test_a_logged_failure_masks_the_proxy_credentials(
    fail, json_format, monkeypatch, isolate_profile_dir, capsys
):
    monkeypatch.setattr(
        "linkedin_mcp_server.core.proxy_errors._browser_config",
        lambda: BrowserConfig(
            proxy_server="http://gate:7000",
            proxy_username="zone-acct",
            proxy_password="s3cr3t p@ss",
        ),
    )
    configure_logging("WARNING", json_format)
    error = RuntimeError("launch http://zone-acct:s3cr3t%20p%40ss@gate:7000")
    error.__cause__ = OSError("refused zone-acct with s3cr3t p@ss")

    await fail(error, monkeypatch)

    logged = capsys.readouterr().err
    assert "OSError: refused *** with ***" in logged
    assert "launch http://***:***@gate:7000" in logged
    assert "zone-acct" not in logged
    assert "s3cr3t" not in logged


async def test_server_log_keeps_the_root_cause_of_a_failed_tool(
    monkeypatch, tmp_path, isolate_profile_dir
):
    trace_dir = tmp_path / "trace"
    monkeypatch.setenv("LINKEDIN_DEBUG_TRACE_DIR", str(trace_dir))

    async def unreachable_browser(_ctx, *, tool_name):
        try:
            raise PermissionError("the profile is locked")
        except PermissionError as cause:
            raise RuntimeError("the tab did not open") from cause

    monkeypatch.setattr(
        "linkedin_mcp_server.tools.person.get_ready_extractor", unreachable_browser
    )
    configure_logging("WARNING", json_format=True)

    await create_mcp_server().call_tool(
        "get_person_profile", {"linkedin_username": "testuser"}
    )

    logged = (trace_dir / "server.log").read_text()
    assert "PermissionError: the profile is locked" in logged
    assert "in unreachable_browser" in logged
