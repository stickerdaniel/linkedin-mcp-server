"""Keep a crashed owner's profile lease until marked browser groups are gone."""

from __future__ import annotations

import ctypes
import os
from pathlib import Path
import signal
import struct
import sys
import time

_BROWSER_PROCESS_MARKER = "LINKEDIN_MCP_BROWSER_PROCESS_MARKER"
_POLL_SECONDS = 0.01
_QUIET_SECONDS = 1.0
#: ``struct kinfo_proc`` from ``<sys/sysctl.h>``, the same on arm64 and x86_64:
#: ``p_flag``, ``p_stat``, ``p_pid``, ``cr_uid``, ``e_ppid`` and ``e_pgid`` of its
#: 648 bytes.
_KINFO_PROC = struct.Struct("=32xIb3xi376xI136x2i80x")
_P_WEXIT = 0x2000
_SZOMB = 5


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


def _sysctl(*name: int) -> bytes:
    """Read one Darwin kernel value, or raise ``OSError``."""
    libc = ctypes.CDLL(None, use_errno=True)
    mib = (ctypes.c_int * len(name))(*name)
    size = ctypes.c_size_t()
    if libc.sysctl(mib, len(name), None, ctypes.byref(size), None, 0) == 0:
        # The kernel cuts a value that outgrew the buffer without an error, so a
        # buffer filled to its spare byte holds an incomplete answer.
        value = ctypes.create_string_buffer(size.value + 1)
        size.value = len(value)
        if libc.sysctl(mib, len(name), value, ctypes.byref(size), None, 0) == 0:
            if size.value < len(value):
                return value.raw[: size.value]
    raise OSError(ctypes.get_errno(), "sysctl failed")


def darwin_process_rows(
    uid: int | None = None,
) -> dict[int, tuple[int, int, str | None, str | None]]:
    """Read parent, group and exit state per process, or raise ``OSError``.

    The kernel answers directly because a sandboxed process may not run the
    setuid ``ps``. The state is ``Z`` for a zombie and ``E`` for a process that
    is exiting.
    """
    rows = {
        pid: (
            parent,
            group,
            None,
            "Z" if state == _SZOMB else "E" if flags & _P_WEXIT else None,
        )
        # CTL_KERN, KERN_PROC, KERN_PROC_ALL. Some sandboxes refuse KERN_PROC_UID.
        for flags, state, pid, owner, parent, group in _KINFO_PROC.iter_unpack(
            _sysctl(1, 14, 0, 0)
        )
        if uid is None or owner == uid
    }
    if os.getpid() not in rows or rows[os.getpid()][1] != os.getpgrp():
        raise OSError("The process table does not describe this process")
    return rows


def darwin_marked_processes(markers: set[str]) -> dict[int, int] | None:
    """Map every process carrying one of *markers* to its group.

    None when the table or a live process of this user could not be read, since
    that process may be the browser. The environment of an exiting process is
    gone before the process is, and some hang like that for hours after their
    program stopped. So a failed read counts only if a second table still lists
    the process and does not show it exiting.

    The kernel omits the environment of a program signed with ``restrict``, such
    as Google Chrome, without an error. Such a browser is never found here.
    """
    needles = [f"\0{_BROWSER_PROCESS_MARKER}={item}\0".encode() for item in markers]
    marked: dict[int, int] = {}
    unread: set[int] = set()
    try:
        for pid, (_, group, _, state) in darwin_process_rows(os.geteuid()).items():
            # Root owns pid 0, the kernel itself, which has no environment.
            if pid == 0 or state == "Z":
                continue
            try:
                # CTL_KERN, KERN_PROCARGS2: arguments, then environment.
                arguments = _sysctl(1, 49, pid)
            except OSError:
                unread.add(pid)
                continue
            if any(needle in arguments for needle in needles):
                marked[pid] = group
        if unread:
            rows = darwin_process_rows(os.geteuid())
            if any(pid in rows and rows[pid][3] is None for pid in unread):
                return None
    except (OSError, struct.error):
        return None
    return marked


def _marked_groups(markers: set[str]) -> set[int] | None:
    if not markers:
        return set()
    if sys.platform.startswith("linux"):
        return _linux_groups(markers)
    marked = darwin_marked_processes(markers)
    return None if marked is None else set(marked.values())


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
