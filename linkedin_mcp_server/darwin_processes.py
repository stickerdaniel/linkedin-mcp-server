"""Process snapshots on macOS from the kernel, without ``ps``.

``/bin/ps`` is setuid root on macOS, and a sandbox (Seatbelt, as used by nono
and similar agent sandboxes) refuses to execute setuid binaries. There, every
``ps`` snapshot fails, no drain can prove Chromium gone, and the profile lease
is never released. The kernel answers the same questions without privileges:
``sysctl(KERN_PROC_ALL)`` lists every process, zombies included, with parent,
group, state, start time and owner, and ``sysctl(KERN_PROCARGS2)`` returns the
environment of the caller's own processes.

Stdlib only: ``process_guardian`` loads this file by path under ``python -I -S``.
"""

from __future__ import annotations

import ctypes
import errno
import os
import struct
import sys
import threading
import time
from collections.abc import Collection
from typing import NamedTuple

_CTL_KERN = 1
_KERN_ARGMAX = 8
_KERN_PROC = 14
_KERN_PROC_ALL = 0
_KERN_PROC_PID = 1
_KERN_PROCARGS2 = 49

# ``struct kinfo_proc`` (<sys/sysctl.h>) on 64-bit macOS: ``kp_proc``, an
# ``extern_proc``, then ``kp_eproc``. Offsets measured on macOS 27 arm64 against
# the process's own pid, parent, group, uid and ``proc_bsdinfo`` start time.
_KINFO_SIZE = 648
_P_STARTTIME = 0  # p_un.__p_starttime: time_t tv_sec, int32 tv_usec
_P_STAT = 36  # char
_P_PID = 40
_E_UID = 420  # kp_eproc.e_ucred.cr_uid, the effective uid
_E_PPID = 560
_E_PGID = 564
# ``p_stat`` (<sys/proc.h>) as the BSD ``ps`` state letter the callers read.
_STATE_LETTERS = {1: "I", 2: "R", 3: "S", 4: "T", 5: "Z"}
_ZOMBIE = "Z"
_SNAPSHOT_ATTEMPTS = 8  # a table that keeps growing between sizing and read

Row = tuple[int, int, str | None, str | None]


class Process(NamedTuple):
    pid: int
    parent: int
    group: int
    state: str | None
    start: str
    uid: int


class _Kernel:
    def __init__(self) -> None:
        libc = ctypes.CDLL("/usr/lib/libSystem.B.dylib", use_errno=True)
        self.sysctl = libc.sysctl
        self.sysctl.argtypes = [
            ctypes.POINTER(ctypes.c_int),
            ctypes.c_uint,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_size_t),
            ctypes.c_void_p,
            ctypes.c_size_t,
        ]
        self.sysctl.restype = ctypes.c_int

    def read(self, name: tuple[int, ...], size: int | None) -> bytes | None:
        """The value of sysctl *name*: sized by the kernel when *size* is None."""
        mib = (ctypes.c_int * len(name))(*name)
        for _ in range(_SNAPSHOT_ATTEMPTS):
            length = ctypes.c_size_t(0)
            if size is None:
                if self.sysctl(mib, len(name), None, ctypes.byref(length), None, 0):
                    return None
                # Room for processes started between the sizing call and the read.
                length.value += 64 * _KINFO_SIZE
            else:
                length.value = size
            buffer = ctypes.create_string_buffer(length.value)
            if self.sysctl(mib, len(name), buffer, ctypes.byref(length), None, 0) == 0:
                return buffer.raw[: length.value]
            # Too small means the table grew past the slack: size it again
            # rather than return a cut-off list as if it were complete.
            if size is not None or ctypes.get_errno() != errno.ENOMEM:
                return None
        return None


_kernel: _Kernel | None = None


def _bound() -> _Kernel | None:
    global _kernel
    if _kernel is None and sys.platform == "darwin":
        try:
            _kernel = _Kernel()
        except (AttributeError, OSError):
            return None
    return _kernel


def available() -> bool:
    """Whether this host answers process snapshots from the kernel."""
    return _bound() is not None


def _process(entry: bytes, offset: int) -> Process:
    start_sec, start_usec = struct.unpack_from("qi", entry, offset + _P_STARTTIME)
    (pid,) = struct.unpack_from("i", entry, offset + _P_PID)
    (parent,) = struct.unpack_from("i", entry, offset + _E_PPID)
    (group,) = struct.unpack_from("i", entry, offset + _E_PGID)
    (uid,) = struct.unpack_from("I", entry, offset + _E_UID)
    return Process(
        pid,
        parent,
        group,
        _STATE_LETTERS.get(entry[offset + _P_STAT]),
        f"darwin:{start_sec}:{start_usec}",
        uid,
    )


def _processes(name: tuple[int, ...]) -> list[Process] | None:
    kernel = _bound()
    if kernel is None:
        return None
    table = kernel.read(name, None)
    if table is None or len(table) % _KINFO_SIZE:
        return None
    return [_process(table, offset) for offset in range(0, len(table), _KINFO_SIZE)]


def snapshot() -> list[Process] | None:
    """Every process on the host, zombies included; None without a snapshot."""
    return _processes((_CTL_KERN, _KERN_PROC, _KERN_PROC_ALL, 0))


class SnapshotError(OSError):
    """The kernel did not answer; nothing follows about any process."""


def process(pid: int) -> Process | None:
    """*pid*'s entry, zombie or not; None when there is no such process.

    Raises SnapshotError when the lookup fails, which is not absence.
    """
    found = _processes((_CTL_KERN, _KERN_PROC, _KERN_PROC_PID, pid))
    if found is None:
        raise SnapshotError(f"no kernel entry could be read for pid {pid}")
    return found[0] if found else None


def process_rows(deadline: float | None = None) -> dict[int, Row] | None:
    """pid -> (parent, group, start identity, state); None without a snapshot."""
    if deadline is not None and time.monotonic() >= deadline:
        return None
    processes = snapshot()
    if processes is None:
        return None
    return {p.pid: (p.parent, p.group, p.start, p.state) for p in processes}


# One ``kern.argmax``-sized buffer (about 1 MiB), reused: a scan reads every
# process of this user, and the guardian scans every few milliseconds. Scans
# run in worker threads and ``sysctl`` releases the GIL, so the read and the
# copy out of the buffer hold the lock together.
_arguments: ctypes.Array[ctypes.c_char] | None = None
_arguments_lock = threading.Lock()


def process_strings(pid: int) -> frozenset[bytes] | None:
    """*pid*'s executable path, arguments and environment; None if unreadable."""
    global _arguments
    kernel = _bound()
    if kernel is None:
        return None
    mib = (ctypes.c_int * 3)(_CTL_KERN, _KERN_PROCARGS2, pid)
    with _arguments_lock:
        if _arguments is None:
            size = ctypes.sizeof(ctypes.c_int)
            raw = kernel.read((_CTL_KERN, _KERN_ARGMAX), size)
            if raw is None:
                return None
            _arguments = ctypes.create_string_buffer(struct.unpack("i", raw)[0])
        length = ctypes.c_size_t(len(_arguments))
        if kernel.sysctl(mib, 3, _arguments, ctypes.byref(length), None, 0):
            return None
        raw = ctypes.string_at(_arguments, length.value)
    return procargs2_strings(raw)


def procargs2_strings(raw: bytes) -> frozenset[bytes] | None:
    """Every string in a ``KERN_PROCARGS2`` buffer; None when it is unreadable.

    The buffer holds ``int argc``, the executable path, NUL padding, the
    arguments and the environment. Where padding ends is not recorded: an
    empty argument or environment entry looks the same. So no boundary is
    guessed; every NUL-separated string counts, as ``ps eww`` shows the
    command line and the environment together.
    """
    if len(raw) < 4:
        return None
    return frozenset(filter(None, raw[4:].split(b"\0")))


def marked(
    entries: Collection[bytes], deadline: float | None = None
) -> list[Process] | None:
    """Processes that hold one of *entries* as a whole string; None when unknown.

    Unknown means no snapshot, a passed *deadline*, a failed lookup, or a live
    process running as this user whose environment could not be read: it may
    carry the marker. Only a process whose effective uid is this user's can
    carry it, and only those answer ``KERN_PROCARGS2``; a setuid program that
    this user started (``login``, ``sudo``) runs as root and is skipped. A
    zombie has released everything.
    """
    processes = snapshot()
    if processes is None:
        return None
    own = os.geteuid()
    wanted = frozenset(entries)
    found: list[Process] = []
    for candidate in processes:
        if deadline is not None and time.monotonic() >= deadline:
            return None
        if candidate.state == _ZOMBIE or candidate.uid != own:
            continue
        # A process between fork and exec, or on its way out, can refuse one
        # read; ask once more before calling the whole scan unknown.
        strings = process_strings(candidate.pid)
        if strings is None:
            strings = process_strings(candidate.pid)
        if strings is None:
            try:
                now = process(candidate.pid)
            except SnapshotError:
                return None
            if now is None or now.state == _ZOMBIE:
                continue  # exited since the snapshot
            return None
        if not wanted.isdisjoint(strings):
            found.append(candidate)
    return found
