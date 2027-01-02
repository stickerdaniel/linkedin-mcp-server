"""macOS process snapshots from the kernel, without the setuid ``ps``."""

from __future__ import annotations

import ctypes
import errno
import os
import secrets
import struct
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

from linkedin_mcp_server import darwin_processes, process_guardian, process_tree

_DARWIN_ONLY = pytest.mark.skipif(
    not darwin_processes.available(), reason="macOS kernel process snapshots"
)


def _procargs2(argv: list[bytes], environment: list[bytes]) -> bytes:
    """A buffer laid out as the kernel returns ``KERN_PROCARGS2``."""
    return (
        struct.pack("i", len(argv))
        + b"/bin/sleep\0\0\0\0"
        + b"".join(arg + b"\0" for arg in argv)
        + b"".join(entry + b"\0" for entry in environment)
    )


def test_empty_strings_cannot_hide_an_entry():
    """Padding and empty strings look alike, so no boundary is guessed."""
    raw = _procargs2([b"", b"--flag"], [b"", b"HOME=/tmp", b"MARK=ours"])

    strings = darwin_processes.procargs2_strings(raw)

    assert strings is not None and {b"MARK=ours", b"HOME=/tmp"} <= strings


def test_a_buffer_without_argc_is_unreadable():
    assert darwin_processes.procargs2_strings(b"\x01\0") is None


@pytest.fixture
def marker() -> str:
    """Unique per test: parallel workers' children must not match each other."""
    return secrets.token_hex(32)


@pytest.fixture
def marked_child(marker: str) -> Iterator[int]:
    """A child carrying the marker in its environment, as a browser does."""
    name = process_guardian._BROWSER_PROCESS_MARKER
    environment = {**os.environ, name: marker}
    child = subprocess.Popen(["sleep", "30"], env=environment, start_new_session=True)
    # Give exec a moment to replace the forked image with ``sleep``.
    time.sleep(0.2)
    try:
        yield child.pid
    finally:
        child.kill()
        child.wait()


def _settled(scan: Callable[[], Any], inconclusive: Any) -> Any:
    """Ask again, as a drain does: a process mid-fork can leave one round unknown."""
    for _ in range(20):
        answer = scan()
        if answer != inconclusive:
            return answer
        time.sleep(0.05)
    return answer


def _no_subprocess(*_args: Any, **_kwargs: Any) -> Any:
    """What a Seatbelt sandbox answers the setuid ``ps``."""
    raise PermissionError(1, "Operation not permitted", "/bin/ps")


@_DARWIN_ONLY
def test_marker_scan_finds_the_marked_process(
    monkeypatch: pytest.MonkeyPatch, marker: str, marked_child: int
):
    marked = marked_child
    monkeypatch.setattr(process_tree.subprocess, "run", _no_subprocess)

    scan = _settled(
        lambda: process_tree._scan_marked_posix_processes(marker),
        process_tree._MarkerScan((), False),
    )

    assert scan == process_tree._MarkerScan((marked,), True)


@_DARWIN_ONLY
def test_marker_scan_matches_the_whole_entry(
    monkeypatch: pytest.MonkeyPatch, marker: str
):
    """Another launch's marker that merely starts with this one is not ours."""
    longer = {**os.environ, process_guardian._BROWSER_PROCESS_MARKER: marker + "b"}
    other = subprocess.Popen(["sleep", "30"], env=longer, start_new_session=True)
    time.sleep(0.2)
    try:
        monkeypatch.setattr(process_tree.subprocess, "run", _no_subprocess)

        scan = _settled(
            lambda: process_tree._scan_marked_posix_processes(marker),
            process_tree._MarkerScan((), False),
        )

        assert scan == process_tree._MarkerScan((), True)
    finally:
        other.kill()
        other.wait()


@_DARWIN_ONLY
def test_crash_guardian_finds_the_browser_group_without_ps(
    monkeypatch: pytest.MonkeyPatch, marker: str, marked_child: int
):
    marked = marked_child
    monkeypatch.setattr(process_guardian.subprocess, "run", _no_subprocess)

    # ``start_new_session`` made the marked child lead its own group.
    groups = _settled(lambda: process_guardian._marked_groups({marker}), None)

    assert groups == {marked}


@_DARWIN_ONLY
def test_ancestry_rows_come_from_the_kernel(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(process_tree.subprocess, "run", _no_subprocess)

    rows = process_tree._posix_process_rows()

    assert rows[os.getpid()] == (
        os.getppid(),
        os.getpgrp(),
        process_tree._kernel_start_identity(os.getpid()),
        "R",
    )


@pytest.mark.skipif(sys.platform == "darwin", reason="non-macOS hosts")
def test_other_hosts_have_no_kernel_snapshot():
    assert not darwin_processes.available()


@_DARWIN_ONLY
def test_an_own_process_with_an_unreadable_environment_is_inconclusive(
    monkeypatch: pytest.MonkeyPatch, marker: str, marked_child: int
):
    """A sandbox may deny ``KERN_PROCARGS2``: that proves nothing absent."""
    monkeypatch.setattr(process_tree.subprocess, "run", _no_subprocess)
    monkeypatch.setattr(process_guardian.subprocess, "run", _no_subprocess)
    monkeypatch.setattr(darwin_processes, "process_strings", lambda _pid: None)
    # The guardian runs its own copy, loaded by path.
    guardian_copy = process_guardian._darwin_processes()
    assert guardian_copy is not None
    monkeypatch.setattr(guardian_copy, "process_strings", lambda _pid: None)

    assert process_tree._scan_marked_posix_processes(marker) == (
        process_tree._MarkerScan((), False)
    )
    assert process_guardian._marked_groups({marker}) is None


@_DARWIN_ONLY
def test_a_scan_after_its_deadline_is_inconclusive(
    marker: str,
    marked_child: int,
):
    passed = time.monotonic() - 1

    assert process_tree._scan_marked_posix_processes(marker, passed) == (
        process_tree._MarkerScan((), False)
    )
    assert process_tree._posix_process_rows(passed) == {}


@_DARWIN_ONLY
def test_an_unreaped_zombie_is_a_row_in_state_z():
    """``proc_pidinfo`` reads nothing for a zombie; the snapshot still lists it."""
    child = subprocess.Popen(["true"])
    try:
        time.sleep(0.3)  # exited, not yet waited for: a zombie

        row = process_tree._posix_process_rows()[child.pid]

        assert (row[0], row[1], row[3]) == (os.getpid(), os.getpgrp(), "Z")
    finally:
        child.wait()


@_DARWIN_ONLY
def test_a_process_table_that_outgrows_the_buffer_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
):
    """ENOMEM means more processes than room: never a shorter, complete list."""
    kernel = darwin_processes._bound()
    assert kernel is not None
    real = kernel.sysctl
    refused: list[int] = []

    def growing(mib: Any, count: int, old: Any, length: Any, new: Any, size: int):
        if old is not None and not refused:
            refused.append(1)
            ctypes.set_errno(errno.ENOMEM)
            return -1
        return real(mib, count, old, length, new, size)

    monkeypatch.setattr(kernel, "sysctl", growing)
    # As in a sandbox: ``ps`` cannot cover for a missing retry.
    monkeypatch.setattr(process_tree.subprocess, "run", _no_subprocess)

    rows = process_tree._posix_process_rows()

    assert refused and os.getpid() in rows


@_DARWIN_ONLY
def test_a_zombie_has_no_start_identity():
    """Callers read None as exited, as when ``proc_pidinfo`` read nothing."""
    child = subprocess.Popen(["true"])
    try:
        time.sleep(0.3)  # exited, not yet waited for: a zombie

        assert process_tree._kernel_start_identity(child.pid) is None
    finally:
        child.wait()


@_DARWIN_ONLY
def test_a_failed_lookup_is_not_proof_of_exit(
    monkeypatch: pytest.MonkeyPatch, marker: str, marked_child: int
):
    """An unreadable environment, then a lookup that fails: still unknown."""
    monkeypatch.setattr(darwin_processes, "process_strings", lambda _pid: None)

    def failing(pid: int) -> Any:
        raise darwin_processes.SnapshotError(pid)

    monkeypatch.setattr(darwin_processes, "process", failing)

    assert darwin_processes.marked((marker.encode(),)) is None


@_DARWIN_ONLY
def test_root_processes_of_this_user_do_not_stall_the_scan(
    monkeypatch: pytest.MonkeyPatch, marker: str, marked_child: int
):
    """``login`` or ``sudo`` runs as root and refuses ``KERN_PROCARGS2``.

    It cannot carry the marker, so it must not leave every scan unknown.
    """
    marked = marked_child
    real = darwin_processes.snapshot
    launchd = darwin_processes.process(1)
    assert launchd is not None and launchd.uid == 0

    def with_setuid_program() -> Any:
        listed = real()
        # launchd stands in for a setuid program: effective uid root, alive,
        # environment unreadable to this user.
        return None if listed is None else [*listed, launchd]

    monkeypatch.setattr(darwin_processes, "snapshot", with_setuid_program)

    scan = _settled(
        lambda: process_tree._scan_marked_posix_processes(marker),
        process_tree._MarkerScan((), False),
    )

    assert scan == process_tree._MarkerScan((marked,), True)


@_DARWIN_ONLY
def test_ps_answers_where_the_kernel_cannot(
    monkeypatch: pytest.MonkeyPatch, marker: str, marked_child: int
):
    """Outside a sandbox an unknown kernel scan falls back to ``ps``, as before."""
    marked = marked_child
    monkeypatch.setattr(darwin_processes, "marked", lambda *_args: None)
    monkeypatch.setattr(darwin_processes, "process_rows", lambda *_args: None)
    guardian_copy = process_guardian._darwin_processes()
    assert guardian_copy is not None
    monkeypatch.setattr(guardian_copy, "marked", lambda *_args: None)

    scan = _settled(
        lambda: process_tree._scan_marked_posix_processes(marker),
        process_tree._MarkerScan((), False),
    )

    assert scan == process_tree._MarkerScan((marked,), True)
    assert _settled(lambda: process_guardian._marked_groups({marker}), None) == {marked}
    assert process_tree._posix_process_rows()[os.getpid()][:2] == (
        os.getppid(),
        os.getpgrp(),
    )


@_DARWIN_ONLY
def test_the_guardian_keeps_running_when_its_kernel_module_fails_to_load(
    monkeypatch: pytest.MonkeyPatch,
):
    """A cleaned or mismatched installation costs only the kernel path."""

    def broken(*_args: Any, **_kwargs: Any) -> Any:
        raise AttributeError("a mismatched darwin_processes.py")

    process_guardian._darwin_processes.cache_clear()
    monkeypatch.setattr(
        process_guardian.importlib.util, "spec_from_file_location", broken
    )
    try:
        assert process_guardian._darwin_processes() is None
    finally:
        process_guardian._darwin_processes.cache_clear()


@_DARWIN_ONLY
def test_concurrent_reads_never_see_each_others_environment(
    monkeypatch: pytest.MonkeyPatch,
):
    """Scans run in threads; one reader stalled between read and copy stays its own."""
    children = [
        subprocess.Popen(["sleep", "30"], env={**os.environ, "WHO": who})
        for who in ("first", "second")
    ]
    time.sleep(0.2)
    first, second = (child.pid for child in children)
    kernel = darwin_processes._bound()
    assert kernel is not None
    darwin_processes.process_strings(first)  # the shared buffer exists now
    real = kernel.sysctl
    stalled = threading.Event()

    def stalling(mib: Any, count: int, *rest: Any) -> Any:
        answer = real(mib, count, *rest)
        if count == 3 and mib[2] == first and not stalled.is_set():
            stalled.set()
            time.sleep(0.3)  # the seam: filled, not yet copied out
        return answer

    monkeypatch.setattr(kernel, "sysctl", stalling)
    results: dict[str, frozenset[bytes] | None] = {}
    reader = threading.Thread(
        target=lambda: results.update(first=darwin_processes.process_strings(first))
    )
    try:
        reader.start()
        assert stalled.wait(5)
        results["second"] = darwin_processes.process_strings(second)
        reader.join(5)
    finally:
        for child in children:
            child.kill()
            child.wait()

    assert b"WHO=first" in (results["first"] or ())
    assert b"WHO=second" in (results["second"] or ())


@_DARWIN_ONLY
def test_the_start_identity_survives_a_failing_snapshot(
    monkeypatch: pytest.MonkeyPatch,
):
    """PID-reuse checks stay independent of the snapshot they are checking."""
    monkeypatch.setattr(darwin_processes, "_processes", lambda *_args: None)

    assert process_tree._kernel_start_identity(os.getpid()) is not None
