"""A browser that serves many calls keeps no renderer from the calls before.

The real ``BrowserManager`` launches Chromium, and the real tool middleware
runs each call: here a read of a synthetic list that loads hundreds of rows
as the page is scrolled, like the invitation manager, the heaviest page the
server opens. Before tab renewal one
tab served every call for as long as the browser lived, and its renderer kept
what those pages had taken: in a container that stayed busy, the browser
reached its 3 GiB memory limit within hours and every call after that timed
out. Measured with this page in the server's own image, six reads in one tab
held 490 to 725 MB of renderer memory between reads, and 175 MB when each read
got a fresh tab.

What the soak asserts is what an operator sees: after every call, one tab, no
more renderer processes than before the first call, and renderer memory back
within a margin of where it was before the first call. Linux only, because resident
memory is read from ``/proc``. ``LINKEDIN_MCP_SOAK_CALLS`` makes the soak
longer; the default keeps it a regular test.
"""

from __future__ import annotations

import asyncio
import os
import time
import sys
from typing import Any, cast
from unittest.mock import MagicMock

import psutil
import pytest

import linkedin_mcp_server.drivers.browser as driver
from linkedin_mcp_server.browser_launch import build_launch_options
from linkedin_mcp_server.config.schema import BrowserConfig
from linkedin_mcp_server.core.browser import BrowserManager
from linkedin_mcp_server.process_tree import _scan_marked_posix_processes
from linkedin_mcp_server.sequential_tool_middleware import (
    SequentialToolExecutionMiddleware,
)

pytestmark = [
    pytest.mark.browser_contract,
    pytest.mark.xdist_group("browser_runtime"),
    pytest.mark.skipif(
        not sys.platform.startswith("linux"), reason="reads memory from /proc"
    ),
]

_CALLS = int(os.environ.get("LINKEDIN_MCP_SOAK_CALLS", "6"))
_ROWS = 300
#: About 120 MB of page data once every row is loaded.
_ROW_KB = 400
#: Renderer memory the browser may hold between calls above what it held
#: before the first one.
_MARGIN_MB = 60


_PAGE_URL = "https://www.linkedin.com/mynetwork/invitation-manager/received/"


def _long_list_page(rows: int, row_kb: int) -> str:
    """A list that grows by ten rows per scroll and keeps *row_kb* of script
    data per row, as LinkedIn's client store does for what it has shown.
    Synthetic: no LinkedIn markup or data."""
    return f"""<!DOCTYPE html>
<html lang="en"><body style="margin:0">
<main id="main" style="height:100vh;overflow:auto"><div id="list"></div></main>
<script>
  const store = [];
  let loaded = 0;
  function more() {{
    const list = document.getElementById('list');
    for (let i = 0; i < 10 && loaded < {rows}; i++, loaded++) {{
      store.push(new Float64Array({row_kb} * 128).fill(loaded));
      const row = document.createElement('div');
      row.setAttribute('role', 'listitem');
      row.style.height = '120px';
      row.innerHTML = '<p>Row ' + loaded + '</p><canvas width="300" height="100"></canvas>';
      list.appendChild(row);
    }}
  }}
  more();
  document.getElementById('main').addEventListener('scroll', () => setTimeout(more, 20));
</script>
</body></html>"""


_LOAD_ALL_JS = """async () => {
  const main = document.getElementById('main');
  let last = -1;
  for (;;) {
    const rows = document.querySelectorAll('[role=listitem]').length;
    if (rows === last) return rows;
    last = rows;
    main.scrollTop = main.scrollHeight;
    await new Promise((resolve) => setTimeout(resolve, 150));
  }
}"""


def _renderers(marker: str) -> dict[int, int]:
    """This launch's renderer processes and their resident memory in MB.

    Found as descendants of the processes carrying the launch marker. A
    renderer is forked from a zygote and retitled, which overwrites the
    environment the marker is read from, so the marker alone misses them.
    """
    scan = _scan_marked_posix_processes(marker)
    assert scan.conclusive
    found: dict[int, int] = {}
    for root in scan.processes:
        try:
            tree = psutil.Process(root).children(recursive=True)
        except psutil.Error:
            continue
        for process in tree:
            try:
                if "--type=renderer" in " ".join(process.cmdline()):
                    found[process.pid] = process.memory_info().rss // (1024 * 1024)
            except psutil.Error:
                continue  # exited between the scan and the read
    return found


#: How long a closed tab's renderer may take to exit. The close returns once
#: the browser has the request; the process ends on its own time, which on a
#: loaded CI runner was long enough to be measured while still there.
_EXIT_GRACE_SECONDS = 15.0


async def _settled(marker: str, baseline: dict[int, int]) -> dict[int, int]:
    """The renderers once they are back within bounds, or the last reading."""
    deadline = time.monotonic() + _EXIT_GRACE_SECONDS
    while True:
        now = _renderers(marker)
        within = len(now) <= len(baseline) and sum(now.values()) <= (
            sum(baseline.values()) + _MARGIN_MB
        )
        if within or time.monotonic() >= deadline:
            return now
        await asyncio.sleep(0.25)


@pytest.fixture
async def browser(tmp_path, monkeypatch):
    launch_options, viewport = build_launch_options(BrowserConfig())
    manager = BrowserManager(
        user_data_dir=tmp_path / "profile",
        headless=True,
        viewport=viewport,
        **launch_options,
    )
    try:
        await manager.start()
    except Exception as exc:
        pytest.skip(f"chromium unavailable: {exc}")
    page_html = _long_list_page(_ROWS, _ROW_KB)
    await manager.context.route(
        "https://www.linkedin.com/**",
        lambda route: route.fulfill(content_type="text/html", body=page_html),
    )
    monkeypatch.setattr(driver, "_browser", manager)
    lease = MagicMock()
    lease.try_acquire.return_value = True
    monkeypatch.setattr(
        "linkedin_mcp_server.sequential_tool_middleware.get_profile_lease",
        lambda: lease,
    )
    try:
        yield manager
    finally:
        monkeypatch.setattr(driver, "_browser", None)
        await manager.close()


async def _one_call(middleware: SequentialToolExecutionMiddleware) -> int:
    async def read_the_list(_context: Any) -> int:
        # As a tool does: the page is the browser's current one, asked for at
        # the start of the call.
        browser = driver._browser
        assert browser is not None
        page = browser.page
        await page.goto(_PAGE_URL)
        return await page.evaluate(_LOAD_ALL_JS)

    context = MagicMock()
    context.message.name = "list_incoming_invitations"
    context.fastmcp_context = None
    return cast(int, await middleware.on_call_tool(context, cast(Any, read_the_list)))


async def test_renderer_processes_and_memory_return_to_baseline_after_every_call(
    browser,
):
    middleware = SequentialToolExecutionMiddleware()
    marker = browser._process_marker
    baseline = _renderers(marker)
    tabs_seen = set()

    for call in range(_CALLS):
        tabs_seen.add(id(browser.page))
        assert await _one_call(middleware) == _ROWS
        now = await _settled(marker, baseline)
        assert len(browser.context.pages) == 1, f"call {call}: tabs pile up"
        assert len(now) <= len(baseline), (
            f"call {call}: {len(now)} renderers, {len(baseline)} before any call"
        )
        assert sum(now.values()) <= sum(baseline.values()) + _MARGIN_MB, (
            f"call {call}: renderers hold {sum(now.values())} MB, "
            f"{sum(baseline.values())} MB before any call"
        )

    # Every call got a tab of its own.
    assert len(tabs_seen) == _CALLS
