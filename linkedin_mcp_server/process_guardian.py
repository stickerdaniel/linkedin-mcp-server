"""Keep a crashed owner's profile lease until marked browser groups are gone."""

from __future__ import annotations

import functools
import importlib.util
import os
from pathlib import Path
import signal
import subprocess
import sys
import time
from types import ModuleType

_BROWSER_PROCESS_MARKER = "LINKEDIN_MCP_BROWSER_PROCESS_MARKER"
_POLL_SECONDS = 0.01
_QUIET_SECONDS = 1.0
#: How long one ``ps`` may take outside Linux. It prints every process's
#: environment, which is slow on a Mac even without load; see the process scan
#: entries in docs/daemon-measurements.md. A scan cut off by this bound proves
#: nothing and is asked again, so a bound that a loaded host's ``ps`` keeps
#: exceeding holds the profile and leaves the browser running for as long as
#: the load lasts. The drain has no deadline of its own, so the bound only has
#: to stop a ``ps`` that never returns.
_SNAPSHOT_SECONDS = 5.0


def _linux_groups(markers: set[str]) -> set[int] | None:
    groups: set[int] = set()
    expected = {f"{_BROWSER_PROCESS_MARKER}={marker}".encode() for marker in markers}
    try:
        entries = tuple(Path("/proc").iterdir())
    except OSError:
        return None
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            environment = set((entry / "environ").read_bytes().split(b"\0"))
            raw = (entry / "stat").read_text()
        except (OSError, UnicodeError):
            continue
        if environment.isdisjoint(expected):
            continue
        closing = raw.rfind(")")
        fields = raw[closing + 2 :].split() if closing >= 0 else []
        if len(fields) <= 2:
            continue
        try:
            groups.add(int(fields[2]))
        except ValueError:
            continue
    return groups


def _ps_groups(markers: set[str]) -> set[int] | None:
    ps = next(
        (
            candidate
            for candidate in ("/bin/ps", "/usr/bin/ps")
            if Path(candidate).is_file()
        ),
        None,
    )
    if ps is None:
        return None
    try:
        snapshot = subprocess.run(
            [ps, "eww", "-A", "-o", "pid=", "-o", "pgid=", "-o", "command="],
            check=True,
            capture_output=True,
            timeout=_SNAPSHOT_SECONDS,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return None

    needles = {
        f"{_BROWSER_PROCESS_MARKER}={marker}".encode() + b" " for marker in markers
    }
    groups: set[int] = set()
    for line in snapshot.splitlines():
        fields = line.lstrip().split(maxsplit=2)
        if len(fields) != 3 or all(
            needle not in fields[2] + b" " for needle in needles
        ):
            continue
        try:
            groups.add(int(fields[1]))
        except ValueError:
            continue
    return groups


@functools.cache
def _darwin_processes() -> ModuleType | None:
    """The kernel snapshot module, loaded by path once: ``-I -S`` has no package.

    ``main`` loads it at start, while the file is surely there: after the
    owner's crash its installation may be cleaned or replaced.
    """
    path = Path(__file__).with_name("darwin_processes.py")
    try:
        spec = importlib.util.spec_from_file_location("darwin_processes", path)
        if spec is None or spec.loader is None:
            return None
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module if module.available() else None
    except Exception:  # noqa: BLE001 - a guardian must not die loading an optional path
        # Any failure only costs the kernel path; ``ps`` is still tried.
        return None


def _darwin_groups(kernel: ModuleType, markers: set[str]) -> set[int] | None:
    entries = {f"{_BROWSER_PROCESS_MARKER}={marker}".encode() for marker in markers}
    found = kernel.marked(entries)
    return None if found is None else {process.group for process in found}


def _marked_groups(markers: set[str]) -> set[int] | None:
    if not markers:
        return set()
    if sys.platform.startswith("linux"):
        return _linux_groups(markers)
    # A sandbox cannot run the setuid ``ps``; the kernel needs no privilege.
    if sys.platform == "darwin" and (kernel := _darwin_processes()) is not None:
        groups = _darwin_groups(kernel, markers)
        if groups is not None:
            return groups
        # Unknown to the kernel: ``ps`` may still answer where it can run.
    return _ps_groups(markers)


def _drain(markers: set[str]) -> None:
    own_group = os.getpgrp()
    quiet_since: float | None = None
    while True:
        groups = _marked_groups(markers)
        if groups is None:
            quiet_since = None
            time.sleep(_POLL_SECONDS)
            continue
        groups.discard(own_group)
        if groups:
            quiet_since = None
            for group in groups:
                try:
                    os.killpg(group, signal.SIGKILL)
                except OSError:
                    pass
        elif quiet_since is None:
            quiet_since = time.monotonic()
        elif time.monotonic() - quiet_since >= _QUIET_SECONDS:
            return
        time.sleep(_POLL_SECONDS)


def main() -> int:
    if len(sys.argv) != 4:
        return 2
    control_fd = int(sys.argv[1])
    ready_fd = int(sys.argv[2])
    owner_group = int(sys.argv[3])
    markers: set[str] = set()
    if sys.platform == "darwin":
        _darwin_processes()
    with os.fdopen(control_fd, "rb", closefd=True) as control:
        os.write(ready_fd, b"ready\n")
        os.close(ready_fd)
        for raw in control:
            line = raw.decode("ascii", "ignore").strip()
            if line == "release":
                return 0
            prefix = "marker "
            if line.startswith(prefix):
                marker = line.removeprefix(prefix)
                if len(marker) == 64:
                    markers.add(marker)
    if owner_group > 0 and owner_group != os.getpgrp():
        try:
            os.killpg(owner_group, signal.SIGKILL)
        except OSError:
            pass
    _drain(markers)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
