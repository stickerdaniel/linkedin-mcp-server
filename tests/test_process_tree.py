"""Process containment against real descendants and deterministic race doubles."""

from __future__ import annotations

import asyncio
import contextlib
import importlib
import io
import json
import logging
import os
import secrets
import select
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path
from collections.abc import Iterator
from itertools import chain, repeat
from types import SimpleNamespace
from typing import Any, cast

import pytest

import linkedin_mcp_server.process_gate as process_gate
import linkedin_mcp_server.process_guardian as process_guardian
from linkedin_mcp_server.process_protocol import new_nonce
import linkedin_mcp_server.process_tree as process_tree
from linkedin_mcp_server.profile_lease import ProfileLease

_REPO_ROOT = Path(__file__).resolve().parents[1]
_POSIX_ONLY = pytest.mark.skipif(os.name == "nt", reason="POSIX process groups")
_WINDOWS_ONLY = pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects")
_LINUX_ONLY = pytest.mark.skipif(
    not sys.platform.startswith("linux"),
    reason="PR_SET_CHILD_SUBREAPER is a Linux facility",
)
_ZOMBIE_STATE = "Z"

#: ``PR_SET_CHILD_SUBREAPER``, from ``linux/prctl.h``. Never changed since it
#: was added in 3.4, and reading it out of a header at runtime is not something
#: a test can do portably.
_PR_SET_CHILD_SUBREAPER = 36

#: Reproduce a container's non-reaping PID 1 in one process, then time a real
#: group settlement against it. The grandchild shares the leader's group, so
#: killing the group orphans it; the subreaper below inherits it and never
#: waits, which is what keeps its unreaped entry in the group indefinitely.
_SUBREAPER_SETTLEMENT = f"""
import ctypes
import os
import subprocess
import sys
import time
from pathlib import Path

from linkedin_mcp_server.process_tree import terminate_process_group

if ctypes.CDLL("libc.so.6", use_errno=True).prctl(
    {_PR_SET_CHILD_SUBREAPER}, 1, 0, 0, 0
) != 0:
    raise SystemExit("prctl(PR_SET_CHILD_SUBREAPER) was refused")

marker = Path(sys.argv[1])
leader = subprocess.Popen(
    [
        sys.executable,
        "-c",
        "import os,subprocess,sys,time;"
        "c=subprocess.Popen([sys.executable,'-c','import time; time.sleep(600)']);"
        "Path=__import__('pathlib').Path;"
        "p=Path(sys.argv[1]);q=p.with_name(p.name+'.partial');"
        "q.write_text(f'{{os.getpid()}} {{c.pid}}');q.replace(p);"
        "time.sleep(600)",
        str(marker),
    ],
    start_new_session=True,
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
for _ in range(1000):
    if marker.exists() and len(marker.read_text().split()) == 2:
        break
    time.sleep(0.01)
else:
    raise SystemExit("the group leader never spawned its grandchild")

grandchild = int(marker.read_text().split()[1])
pgid = os.getpgid(leader.pid)
if pgid != leader.pid or os.getpgid(grandchild) != pgid:
    raise SystemExit("the grandchild did not land in the leader's group")

started = time.monotonic()
settled = terminate_process_group(pgid, timeout=10.0, child=leader)
elapsed = time.monotonic() - started

try:
    raw = Path(f"/proc/{{grandchild}}/stat").read_text()
    state = raw[raw.rfind(")") + 2:].split()[0]
except OSError:
    state = "reaped"
print(settled, f"{{elapsed:.3f}}", state, flush=True)
"""


def _windows_alive(pid: int) -> bool:
    """Query a Windows process without signaling or terminating it."""
    win32api = importlib.import_module("win32api")
    win32con = importlib.import_module("win32con")
    win32process = importlib.import_module("win32process")
    try:
        handle = win32api.OpenProcess(
            win32con.PROCESS_QUERY_LIMITED_INFORMATION,
            False,
            pid,
        )
    except Exception:
        return False
    try:
        return win32process.GetExitCodeProcess(handle) == win32con.STILL_ACTIVE
    finally:
        handle.Close()


def _liveness(pid: int) -> bool | None:
    """Whether a process is running: ``None`` when ``ps`` could not say."""
    if os.name == "nt":
        return _windows_alive(pid)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    try:
        state = subprocess.run(
            ["ps", "-o", "stat=", "-p", str(pid)],
            capture_output=True,
            text=True,
            check=False,
            timeout=5.0,
        ).stdout.strip()
    except subprocess.TimeoutExpired:
        return None
    return bool(state) and not state.startswith("Z")


def _alive(pid: int) -> bool:
    # An unanswered query proves neither survival nor exit, so it is no answer
    # to either assertion this serves.
    alive = _liveness(pid)
    assert alive is not None, f"ps could not say whether {pid} is running"
    return alive


def _wait_gone(*pids: int, within: float = 5.0) -> bool:
    # Not proven gone until a query says so; an unanswered one waits on.
    # The last verdict comes from a query begun after the deadline, so one
    # slow ps cannot spend the whole budget and leave nothing to decide on.
    deadline = time.monotonic() + within
    while True:
        began = time.monotonic()
        if all(_liveness(pid) is False for pid in pids):
            return True
        if began >= deadline:
            return False
        time.sleep(0.01)


def _first_line(process: subprocess.Popen[Any], within: float = 30.0) -> str:
    # The whole line under one deadline: readiness says only that some bytes
    # arrived, and a process can stall before the newline. Reads the pipe
    # beneath any text wrapper, so the wrapper must not be read afterwards.
    assert process.stdout is not None
    fd = process.stdout.fileno()
    deadline = time.monotonic() + within
    line = b""
    while not line.endswith(b"\n"):
        left = deadline - time.monotonic()
        assert left > 0, f"{process.pid} never wrote its first line"
        ready, _, _ = select.select([fd], [], [], left)
        if ready:
            chunk = os.read(fd, 64)
            assert chunk, f"{process.pid} closed its output before a line"
            line += chunk
    return line.decode()


def _acquire_within(lease: ProfileLease, within: float = 30.0) -> None:
    # The crash guardian holds the profile until a process scan answers, and a
    # loaded host can keep ps past its bound for as long as the load lasts.
    # Nothing in the guardian ends that hold, so the wait for it is
    # a deadline, not a count of polls that lasts a few seconds.
    deadline = time.monotonic() + within
    while not lease.try_acquire():
        if time.monotonic() >= deadline:
            pytest.fail("the crash guardian did not release the profile")
        time.sleep(0.01)


def _marked_environment(marker: str) -> dict[str, str]:
    # The crash guardian inherits its owner's environment, so a marker given
    # to the owner names the guardian too, which no argv of it does.
    return {**os.environ, process_tree._BROWSER_PROCESS_MARKER: marker}


def _end_marked(*markers: str) -> None:
    # Ends whatever still carries one of *markers*. The guardian and a detached
    # browser lead their own sessions, so the owner's group never reaches them,
    # and a stalled owner may never name them. A PID reported earlier is no
    # identity either: once its process exits, the number can belong to anyone.
    # A guardian left running keeps the profile locked after the test.
    # One marker at a time, parents first: a driver still alive between a
    # scan and its kill could launch a browser the scan never saw.
    # Failures are reported only after every marker, so one marker's failure
    # never skips the cleanup of the next.
    deadline = time.monotonic() + 30.0
    failures: list[str] = []
    for marker in markers:
        while (
            not (scan := process_tree._scan_marked_posix_processes(marker)).conclusive
            and time.monotonic() < deadline
        ):
            time.sleep(0.1)
        if not scan.conclusive:
            failures.append("no process scan answered, so a marked process may survive")
        for pid in scan.processes:
            with contextlib.suppress(ProcessLookupError):
                os.kill(pid, signal.SIGKILL)
        if not _wait_gone(*scan.processes):
            failures.append("a marked process outlived SIGKILL")
    if failures:
        pytest.fail("; ".join(failures))


@pytest.mark.parametrize(("exit_code", "expected"), [(259, True), (7, False)])
def test_windows_liveness_query_does_not_signal(
    exit_code: int, expected: bool, monkeypatch: pytest.MonkeyPatch
):
    class _Handle:
        closed = False

        def Close(self) -> None:
            self.closed = True

    handle = _Handle()

    class _Api:
        @staticmethod
        def OpenProcess(access: int, inherit: bool, pid: int) -> _Handle:
            assert (access, inherit, pid) == (0x1000, False, 4242)
            return handle

    class _Constants:
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259

    class _Process:
        @staticmethod
        def GetExitCodeProcess(opened: _Handle) -> int:
            assert opened is handle
            return exit_code

    modules = {
        "win32api": _Api,
        "win32con": _Constants,
        "win32process": _Process,
    }
    monkeypatch.setattr(importlib, "import_module", modules.__getitem__)

    assert _windows_alive(4242) is expected
    assert handle.closed


def test_gate_preserves_payload_streams_and_target_site_startup(tmp_path: Path):
    base_executable = getattr(sys, "_base_executable", sys.executable)
    environment = os.environ.copy()
    environment.pop("PYTHONNOUSERSITE", None)
    environment["PYTHONUSERBASE"] = str(tmp_path / "user-base")
    probe = subprocess.run(
        [base_executable, "-c", "import site; print(site.getusersitepackages())"],
        capture_output=True,
        text=True,
        env=environment,
        check=True,
    )
    user_site = Path(probe.stdout.strip())
    user_site.mkdir(parents=True)
    sentinel = tmp_path / "site-started.txt"
    hook_module = "_linkedin_mcp_test_gate_startup"
    (user_site / f"{hook_module}.py").write_text(
        f"import os\nopen({str(sentinel)!r}, 'a').write(str(os.getpid()) + '\\n')\n"
    )
    (user_site / "linkedin-mcp-test-gate-startup.pth").write_text(
        f"import {hook_module}\n"
    )
    target = [
        base_executable,
        "-c",
        "import os,sys; data=os.read(0, 128); "
        "print('stdout:' + data.decode()); "
        "print('stderr-only', file=sys.stderr)",
    ]
    nonce = process_tree.release_nonce()
    gate = subprocess.Popen(
        process_tree.windows_gate_command(target, nonce),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=environment,
    )
    payload = b"target payload"
    stdout, stderr = gate.communicate(
        f"release {nonce}\n".encode("ascii") + payload,
        timeout=30,
    )

    assert gate.returncode == 0
    # Normalized, because print() through the Windows text layer ends its line
    # with CRLF and what this asserts is that the payload reached the target.
    assert stdout.replace(b"\r\n", b"\n") == b"stdout:target payload\n"
    assert stderr.replace(b"\r\n", b"\n") == b"stderr-only\n"
    started = sentinel.read_text().splitlines()
    assert len(started) == 1
    assert int(started[0]) != gate.pid


def test_gate_uses_explicit_standard_handles(monkeypatch: pytest.MonkeyPatch):
    calls: list[tuple[list[str], dict[str, object]]] = []

    class _Target:
        def wait(self) -> int:
            return 7

    monkeypatch.setattr(process_gate, "_await_release", lambda _nonce: True)
    monkeypatch.setattr(
        process_gate.subprocess,
        "Popen",
        lambda command, **kwargs: calls.append((command, kwargs)) or _Target(),
    )

    assert process_gate.main(["gate", "00" * 32, "--", "target", "arg"]) == 7
    assert calls == [
        (
            ["target", "arg"],
            {"stdin": 0, "stdout": 1, "stderr": 2, "close_fds": True},
        )
    ]


def test_gate_command_disables_site_before_the_absolute_script():
    command = process_tree.windows_gate_command(["target", "arg"], "00" * 32)

    assert command[1:4] == ["-I", "-S", "-u"]
    assert Path(command[4]).is_absolute()
    assert command[-3:] == ["--", "target", "arg"]


def _supervisor(target_script: str) -> subprocess.Popen[str]:
    process = subprocess.Popen(
        [
            sys.executable,
            "-I",
            "-m",
            "linkedin_mcp_server.installer_supervisor",
            "--",
            sys.executable,
            "-c",
            target_script,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        start_new_session=os.name != "nt",
        cwd=_REPO_ROOT,
    )
    assert process.stdin is not None and process.stderr is not None
    nonce = new_nonce()
    process.stdin.write(f"{nonce}\n")
    process.stdin.flush()
    assert process.stderr.readline().strip() == f"armed {nonce}"
    process.stdin.write(f"start {nonce}\n")
    process.stdin.flush()
    cast(Any, process)._supervisor_nonce = nonce
    return process


def _started_pid(process: subprocess.Popen[str]) -> int:
    assert process.stderr is not None
    parts = process.stderr.readline().split()
    assert parts[:2] == ["started", cast(Any, process)._supervisor_nonce]
    assert len(parts) == 3
    return int(parts[2])


class _JobHandle:
    def __init__(self, value: int = 12345) -> None:
        self.value = value
        self.closed = False
        self.detached = False

    def Close(self) -> None:
        self.closed = True

    def Detach(self) -> int:
        self.detached = True
        return self.value


class TestWindowsJobSetup:
    @staticmethod
    def _modules(
        events: list[tuple[str, Any]],
        handle: _JobHandle,
        *,
        active: Iterator[object] | None = None,
        members: tuple[int | None, ...] = (909, 4242),
    ) -> dict[str, object]:
        accounting = active or iter([0])

        class _Win32Api:
            @staticmethod
            def SetHandleInformation(*args: object) -> None:
                events.append(("non-inheritable", args))

            @staticmethod
            def GetCurrentProcess() -> int:
                return 67890

            @staticmethod
            def GetLastError() -> int:
                return 0

            @staticmethod
            def OpenProcess(access: int, _inherit: bool, process: int) -> _JobHandle:
                opened = _JobHandle(process)
                events.append(("open-process", (access, opened)))
                return opened

        class _Win32Con:
            HANDLE_FLAG_INHERIT = 1
            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

        class _WinError:
            ERROR_ALREADY_EXISTS = 183

        class _Win32Process:
            @staticmethod
            def GetProcessTimes(process: _JobHandle) -> dict[str, Any]:
                # A time of its own per id, so a record pairing an id with
                # another member's creation time would show.
                return {"CreationTime": f"created-{process.value}"}

        class _Win32Job:
            JobObjectExtendedLimitInformation = 1
            JobObjectBasicAccountingInformation = 2
            JobObjectBasicProcessIdList = 3
            JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 4
            JOB_OBJECT_QUERY = 8

            @staticmethod
            def CreateJobObject(*args: object) -> _JobHandle:
                events.append(("create", args))
                return handle

            @staticmethod
            def OpenJobObject(*args: object) -> _JobHandle:
                events.append(("open", args))
                return handle

            @staticmethod
            def QueryInformationJobObject(_handle: object, info_class: int) -> Any:
                if info_class == _Win32Job.JobObjectExtendedLimitInformation:
                    return {"BasicLimitInformation": {"LimitFlags": 16}}
                if info_class == _Win32Job.JobObjectBasicProcessIdList:
                    events.append(("members", _handle))
                    return members
                events.append(("accounting", (_handle, info_class)))
                value = next(accounting)
                if isinstance(value, BaseException):
                    raise value
                return {"ActiveProcesses": value}

            @staticmethod
            def SetInformationJobObject(*args: object) -> None:
                events.append(("limits", args))

            @staticmethod
            def AssignProcessToJobObject(*args: object) -> None:
                events.append(("assign", args))

            @staticmethod
            def IsProcessInJob(*args: object) -> bool:
                events.append(("member", args))
                return True

            @staticmethod
            def TerminateJobObject(*args: object) -> None:
                events.append(("terminate", args))

        return {
            "win32api": _Win32Api,
            "win32con": _Win32Con,
            "win32job": _Win32Job,
            "winerror": _WinError,
            "win32process": _Win32Process,
        }

    @staticmethod
    def _patch_modules(
        monkeypatch: pytest.MonkeyPatch,
        modules: dict[str, object],
    ) -> None:
        # getpid alongside name: adoption refuses a member list without this
        # owner in it, and a namespace without getpid fails the adoption.
        monkeypatch.setattr(
            process_tree, "os", SimpleNamespace(name="nt", getpid=lambda: 4242)
        )
        monkeypatch.setattr(
            process_tree.importlib, "import_module", modules.__getitem__
        )

    def test_job_is_non_inheritable_and_kills_on_last_close(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        modules = self._modules(events, handle)
        self._patch_modules(monkeypatch, modules)

        job = process_tree.WindowsJob.anonymous()

        non_inherit = next(event for event in events if event[0] == "non-inheritable")
        assert non_inherit[1][1:] == (1, 0)
        limits = next(event for event in events if event[0] == "limits")
        configured = cast(dict[str, Any], limits[1][2])
        assert configured["BasicLimitInformation"]["LimitFlags"] == 20
        assert not job.closed

    def test_assignment_uses_the_popen_handle_and_verifies_membership(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        modules = self._modules(events, handle)
        self._patch_modules(monkeypatch, modules)
        job = process_tree.WindowsJob.anonymous()
        child = type("Child", (), {"pid": 999, "_handle": 777})()

        job.assign_popen(cast(Any, child))

        assigned = next(event for event in events if event[0] == "assign")
        member = next(event for event in events if event[0] == "member")
        assert assigned[1] == (handle, 777)
        assert member[1] == (777, handle)
        assert 999 not in assigned[1]

    def test_asyncio_assignment_extracts_the_transport_popen(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        modules = self._modules(events, handle)
        self._patch_modules(monkeypatch, modules)
        job = process_tree.WindowsJob.anonymous()
        popen = type("Popen", (), {"_handle": 777})()

        class _Transport:
            def get_extra_info(self, name: str) -> object:
                events.append(("extra", name))
                return popen

        child = type("Child", (), {"_transport": _Transport()})()

        assert job.assign_asyncio_process(child) is popen
        assert ("extra", "subprocess") in events
        assert any(event[0] == "assign" and event[1][1] == 777 for event in events)

    def test_asyncio_assignment_fails_closed_without_the_popen(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        modules = self._modules(events, _JobHandle())
        self._patch_modules(monkeypatch, modules)
        job = process_tree.WindowsJob.anonymous()
        child = type(
            "Child",
            (),
            {
                "_transport": type(
                    "Transport", (), {"get_extra_info": lambda *_: None}
                )()
            },
        )()

        with pytest.raises(process_tree.ProcessTreeError, match="underlying Popen"):
            job.assign_asyncio_process(child)

    def test_owner_verification_closes_and_adoption_detaches_the_named_handle(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        verified = _JobHandle(1)
        adopted = _JobHandle(2)
        handles = iter([verified, adopted])
        modules = self._modules(events, verified)
        job_api = cast(Any, modules["win32job"])
        monkeypatch.setattr(job_api, "OpenJobObject", lambda *_args: next(handles))
        monkeypatch.setattr(process_tree, "_adopted_windows_job", None)
        monkeypatch.setattr(process_tree, "_adopted_windows_infrastructure", {})
        self._patch_modules(monkeypatch, modules)

        process_tree.WindowsJob.verify_current_process("named-owner")
        process_tree.WindowsJob.adopt_current_process("named-owner")

        assert verified.closed
        assert not verified.detached
        assert adopted.detached
        assert not adopted.closed
        assert process_tree._adopted_windows_job == 2
        assert ("members", adopted) in events, "listed through the adopted handle"
        assert process_tree._adopted_windows_infrastructure == {
            909: "created-909",
            4242: "created-4242",
        }, "every member then, each with its own creation time"
        members = [event[1] for event in events if event[0] == "open-process"]
        assert [access for access, _ in members] == [0x1000, 0x1000]
        assert all(member.closed for _, member in members)

    @pytest.mark.parametrize(
        ("members", "failure", "message"),
        [
            pytest.param((909, None, 4242), None, "in part", id="unnamed-member"),
            pytest.param((909,), None, "without the owner", id="owner-missing"),
            pytest.param((909, 4242), OSError(5), "could not adopt", id="unreadable"),
        ],
    )
    def test_an_owner_job_member_that_cannot_be_recorded_fails_adoption(
        self,
        monkeypatch: pytest.MonkeyPatch,
        members: tuple[int | None, ...],
        failure: BaseException | None,
        message: str,
    ):
        """A drain ends any member the adoption did not record.

        So adopting with a member missing from the record is the defect this
        record exists to prevent, and the adoption fails instead.
        """
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        modules = self._modules(events, handle, members=members)
        if failure is not None:

            def unreadable(_process: _JobHandle) -> dict[str, Any]:
                raise failure

            monkeypatch.setattr(
                cast(Any, modules["win32process"]), "GetProcessTimes", unreadable
            )
        monkeypatch.setattr(process_tree, "_adopted_windows_job", None)
        monkeypatch.setattr(process_tree, "_adopted_windows_infrastructure", {})
        self._patch_modules(monkeypatch, modules)

        with pytest.raises(process_tree.ProcessTreeError, match=message):
            process_tree.WindowsJob.adopt_current_process("named-owner")

        assert handle.closed
        assert not handle.detached
        assert process_tree._adopted_windows_job is None
        assert process_tree._adopted_windows_infrastructure == {}
        opened = [event[1][1] for event in events if event[0] == "open-process"]
        assert all(member.closed for member in opened)

    def test_failed_owner_adoption_closes_the_named_handle(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        modules = self._modules(events, handle)
        job_api = cast(Any, modules["win32job"])
        monkeypatch.setattr(job_api, "IsProcessInJob", lambda *_args: False)
        monkeypatch.setattr(process_tree, "_adopted_windows_job", None)
        self._patch_modules(monkeypatch, modules)

        with pytest.raises(process_tree.ProcessTreeError, match="not a member"):
            process_tree.WindowsJob.adopt_current_process("named-owner")

        assert handle.closed
        assert not handle.detached
        assert process_tree._adopted_windows_job is None

    def test_named_job_collision_regenerates(self, monkeypatch: pytest.MonkeyPatch):
        events: list[tuple[str, Any]] = []
        handles = iter([_JobHandle(1), _JobHandle(2)])
        last_errors = iter([183, 0])
        modules = self._modules(events, _JobHandle())
        api = cast(Any, modules["win32api"])
        job_api = cast(Any, modules["win32job"])
        monkeypatch.setattr(job_api, "CreateJobObject", lambda *_args: next(handles))
        monkeypatch.setattr(api, "GetLastError", lambda: next(last_errors))
        tokens = iter(["a" * 32, "b" * 32])
        monkeypatch.setattr(
            process_tree.secrets, "token_hex", lambda _size: next(tokens)
        )
        self._patch_modules(monkeypatch, modules)

        job = process_tree.WindowsJob.named("owner")

        assert job.name == f"Local\\linkedin-mcp-owner-{'b' * 32}"

    def test_termination_and_drain_are_separate_and_bounded(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        modules = self._modules(events, handle, active=iter([3, 1, 0]))
        self._patch_modules(monkeypatch, modules)
        monkeypatch.setattr(process_tree.time, "sleep", lambda _seconds: None)
        job = process_tree.WindowsJob.anonymous()

        job.terminate()
        assert len([event for event in events if event[0] == "terminate"]) == 1
        assert not handle.closed

        job.wait_until_empty(timeout=1)

        assert handle.closed

    def test_exited_popen_handle_is_released_before_job_drain(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        modules = self._modules(events, _JobHandle())
        self._patch_modules(monkeypatch, modules)
        job = process_tree.WindowsJob.anonymous()

        class _ProcessHandle:
            closed = False

            def Close(self) -> None:
                self.closed = True

        process_handle = _ProcessHandle()
        child = cast(
            subprocess.Popen[Any],
            SimpleNamespace(returncode=7, _handle=process_handle),
        )

        job.release_popen_handle(child)

        assert process_handle.closed

    def test_live_popen_handle_cannot_be_released(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        modules = self._modules(events, _JobHandle())
        self._patch_modules(monkeypatch, modules)
        job = process_tree.WindowsJob.anonymous()
        child = cast(
            subprocess.Popen[Any],
            SimpleNamespace(returncode=None, _handle=_JobHandle()),
        )

        with pytest.raises(process_tree.ProcessTreeError, match="before process exit"):
            job.release_popen_handle(child)

    def test_query_failures_never_mean_empty_and_retain_containment(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        failures = iter([OSError("query")] * 3)
        modules = self._modules(events, handle, active=failures)
        self._patch_modules(monkeypatch, modules)
        monkeypatch.setattr(process_tree.time, "sleep", lambda _seconds: None)
        monkeypatch.setattr(process_tree, "_retained_windows_jobs", [])
        job = process_tree.WindowsJob.anonymous()

        with pytest.raises(process_tree.ProcessTreeError, match="verify"):
            job.wait_until_empty(timeout=1)

        assert not handle.closed
        assert process_tree._retained_windows_jobs == [job]

    def test_positive_active_count_hits_deadline_and_retains_containment(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        modules = self._modules(events, handle, active=repeat(1))
        self._patch_modules(monkeypatch, modules)
        monkeypatch.setattr(process_tree, "_retained_windows_jobs", [])
        job = process_tree.WindowsJob.anonymous()

        with pytest.raises(process_tree.ProcessTreeError, match="deadline"):
            job.wait_until_empty(timeout=0)

        assert not handle.closed
        assert process_tree._retained_windows_jobs == [job]

    def test_failed_termination_retries_without_polling_the_job(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        modules = self._modules(events, handle, active=iter([0]))
        job_api = cast(Any, modules["win32job"])
        attempts = 0

        def terminate(*args: object) -> None:
            nonlocal attempts
            attempts += 1
            events.append(("terminate", args))
            if attempts == 1:
                raise OSError("busy")

        monkeypatch.setattr(job_api, "TerminateJobObject", terminate)
        self._patch_modules(monkeypatch, modules)
        monkeypatch.setattr(process_tree.time, "sleep", lambda _seconds: None)
        job = process_tree.WindowsJob.anonymous()

        job.terminate()

        assert attempts == 2
        assert not [event for event in events if event[0] == "accounting"]
        assert not handle.closed

    def test_persistent_termination_failure_is_fatal_and_retains_the_handle(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        modules = self._modules(events, handle)
        job_api = cast(Any, modules["win32job"])

        def fail_termination(*_args: object) -> None:
            raise OSError("terminate")

        monkeypatch.setattr(job_api, "TerminateJobObject", fail_termination)
        self._patch_modules(monkeypatch, modules)
        monkeypatch.setattr(process_tree.time, "sleep", lambda _seconds: None)
        job = process_tree.WindowsJob.anonymous()

        with pytest.raises(process_tree.ProcessTreeError, match="terminate"):
            job.terminate()

        assert not handle.closed


class TestPosixProcessGroups:
    def test_darwin_kqueue_observes_exit_without_reaping(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        class _Kqueue:
            closed = False

            def control(
                self,
                changes: object,
                max_events: int,
                timeout: float,
            ) -> list[object]:
                return [] if changes is not None else [object()]

            def close(self) -> None:
                self.closed = True

        queue = _Kqueue()

        class _Select:
            KQ_FILTER_PROC = 1
            KQ_EV_ADD = 2
            KQ_EV_ENABLE = 4
            KQ_NOTE_EXIT = 8

            @staticmethod
            def kqueue() -> _Kqueue:
                return queue

            @staticmethod
            def kevent(*args: object, **kwargs: object) -> object:
                return object()

        monkeypatch.setattr(process_tree, "select", _Select)

        assert process_tree._darwin_child_exited_without_reaping(4242)
        assert queue.closed

    @_POSIX_ONLY
    def test_darwin_without_waitid_uses_kqueue(self, monkeypatch: pytest.MonkeyPatch):
        child = type("Child", (), {"pid": 4242, "returncode": None})()
        observed: list[int] = []
        monkeypatch.delattr(process_tree.os, "waitid", raising=False)
        monkeypatch.setattr(process_tree.sys, "platform", "darwin")
        monkeypatch.setattr(
            process_tree,
            "_darwin_child_exited_without_reaping",
            lambda pid: observed.append(pid) or True,
        )

        assert process_tree.child_exited_without_reaping(cast(Any, child))
        assert observed == [4242]

    @_POSIX_ONLY
    def test_cleanup_repeats_until_the_group_is_empty(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        observations = iter([None, object()])
        signals: list[int] = []
        waits: list[str] = []
        wait_flags: list[int] = []

        def observe_child(*args: int) -> object | None:
            wait_flags.append(args[2])
            return next(observations)

        monkeypatch.setattr(process_tree.os, "waitid", observe_child, raising=False)
        monkeypatch.setattr(
            process_tree.os, "killpg", lambda pgid, sent: signals.append(sent)
        )
        monkeypatch.setattr(process_tree, "process_group_exists", lambda pgid: False)

        class _Child:
            pid = 12345
            returncode: int | None = None

            def poll(self) -> None:
                return None

            def wait(self, timeout: float | None = None) -> int:
                waits.append("wait")
                self.returncode = -signal.SIGKILL
                return self.returncode

        assert process_tree.terminate_process_group(
            12345, timeout=1.0, child=cast(Any, _Child())
        )
        assert signals == [signal.SIGKILL, signal.SIGKILL]
        assert waits == ["wait"]
        assert len(wait_flags) == 2
        assert all(options & os.WNOWAIT for options in wait_flags)

    @_POSIX_ONLY
    def test_zombie_descendants_are_waited_out_without_another_group_kill(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        observations = iter([None, object()])
        remaining = iter([True, False])
        signals: list[int] = []
        monkeypatch.setattr(
            process_tree.os,
            "waitid",
            lambda *a, **k: next(observations),
            raising=False,
        )
        monkeypatch.setattr(
            process_tree.os, "killpg", lambda pgid, sent: signals.append(sent)
        )
        monkeypatch.setattr(
            process_tree, "process_group_exists", lambda pgid: next(remaining)
        )
        monkeypatch.setattr(process_tree.time, "sleep", lambda seconds: None)

        class _Child:
            pid = 12345
            returncode: int | None = None

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = -signal.SIGKILL
                return self.returncode

        assert process_tree.terminate_process_group(
            12345, timeout=1.0, child=cast(Any, _Child())
        )
        assert signals == [signal.SIGKILL, signal.SIGKILL]

    @_POSIX_ONLY
    def test_reused_pgid_does_not_replace_a_valid_installer_result(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        observations = iter([None, object()])
        identities = iter(["original leader", "replacement leader"])
        monkeypatch.setattr(
            process_tree.os,
            "waitid",
            lambda *a, **k: next(observations),
            raising=False,
        )
        monkeypatch.setattr(process_tree.os, "killpg", lambda *a, **k: None)
        monkeypatch.setattr(process_tree.os, "getpgid", lambda pid: pid)
        monkeypatch.setattr(process_tree, "process_group_exists", lambda pgid: True)
        # The group holds a live process, so only the identity comparison can
        # end this wait. Pinned rather than left to the machine's real process
        # table, which decides nothing here and could answer either way.
        monkeypatch.setattr(
            process_tree, "process_group_has_live_member", lambda pgid: True
        )
        monkeypatch.setattr(
            process_tree, "_kernel_start_identity", lambda pid: next(identities)
        )

        class _Child:
            pid = 12345
            returncode: int | None = None

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = 0
                return self.returncode

        assert process_tree.terminate_process_group(
            12345, timeout=1.0, child=cast(Any, _Child())
        )

    @staticmethod
    def _settle(
        monkeypatch: pytest.MonkeyPatch,
        rows: dict[int, tuple[int, int, str | None, str | None]],
        *,
        timeout: float,
    ) -> tuple[bool, float]:
        """Run one group settlement whose only exit is the kernel run state.

        ``process_group_exists`` never goes false and no identity ever changes,
        so the group's own members decide the result and nothing else can.
        """
        observations = iter([None, object()])
        monkeypatch.setattr(
            process_tree.os,
            "waitid",
            lambda *a, **k: next(observations),
            raising=False,
        )
        monkeypatch.setattr(process_tree.os, "killpg", lambda *a, **k: None)
        monkeypatch.setattr(process_tree, "process_group_exists", lambda pgid: True)
        monkeypatch.setattr(process_tree, "_kernel_start_identity", lambda pid: None)
        monkeypatch.setattr(process_tree, "_posix_process_rows", lambda: rows)

        class _Child:
            pid = 12345
            returncode: int | None = None

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = -signal.SIGKILL
                return self.returncode

        started = time.monotonic()
        settled = process_tree.terminate_process_group(
            12345, timeout=timeout, child=cast(Any, _Child())
        )
        return settled, time.monotonic() - started

    @_POSIX_ONLY
    def test_a_zombie_only_group_settles_without_waiting_out_the_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """The container shape: a reparented target nobody reaps.

        Measured in a plain ``python:3.13-slim`` container: SIGKILL through the
        group leaves the target as ``state=Z`` under a PID 1 that never waits,
        and ``killpg(pgid, 0)`` keeps answering that the group is alive. The
        installer supervisor turned that ten-second wait into exit status 70
        for an install that had already finished.
        """
        settled, elapsed = self._settle(
            monkeypatch,
            {
                12345: (1, 12345, "proc:100", "Z"),
                12346: (1, 12345, "proc:101", "Z"),
            },
            timeout=5.0,
        )

        assert settled
        assert elapsed < 1.0

    @_POSIX_ONLY
    @pytest.mark.parametrize("state", ["R", "S", "D", "T", "t"])
    def test_any_live_member_keeps_the_group_blocking(
        self, state: str, monkeypatch: pytest.MonkeyPatch
    ):
        """Only the zombie is discounted.

        Stopped, traced and uninterruptible members are processes that can be
        resumed and still hold everything they opened, so a group carrying one
        has not settled however many zombies stand next to it.
        """
        settled, _elapsed = self._settle(
            monkeypatch,
            {
                12345: (1, 12345, "proc:100", "Z"),
                12346: (1, 12345, "proc:101", state),
            },
            timeout=0.05,
        )

        assert not settled

    @_POSIX_ONLY
    @pytest.mark.parametrize("rows", [{}, {999: (1, 998, "proc:1", "Z")}])
    def test_a_snapshot_that_names_no_member_keeps_the_group_blocking(
        self,
        rows: dict[int, tuple[int, int, str | None, str | None]],
        monkeypatch: pytest.MonkeyPatch,
    ):
        """Not knowing is not evidence that a group is empty.

        An unreadable process table and a snapshot taken while the group was
        mid-exit look identical from here, and neither may release a caller
        that ``killpg`` still reports a group for.
        """
        settled, _elapsed = self._settle(monkeypatch, rows, timeout=0.05)

        assert not settled

    @_POSIX_ONLY
    def test_an_unreadable_process_table_keeps_the_group_blocking(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        def refuse() -> dict[int, tuple[int, int, str | None, str | None]]:
            raise OSError("the process table could not be read")

        monkeypatch.setattr(process_tree, "_posix_process_rows", refuse)

        assert process_tree.process_group_has_live_member(12345)

    @staticmethod
    def _settle_past_deadline(
        monkeypatch: pytest.MonkeyPatch,
        *,
        exists: Iterator[bool],
        live: Iterator[bool],
    ) -> tuple[bool, list[int], int, float]:
        """Run one group settlement whose first run-state poll outlasts the budget.

        The clock is the module's own, so the poll's two seconds are the whole
        delay and the deadline passes during it and nowhere else. Returns the
        verdict, every signal sent, how many run-state polls ran and the clock
        at the end, so neither a verdict bought with another group kill nor
        one bought by waiting past the deadline passes unseen.
        """
        clock = SimpleNamespace(now=0.0)
        signals: list[int] = []
        polls: list[float] = []
        observations = iter([None, object()])

        def slow_poll(pgid: int) -> bool:
            polls.append(clock.now)
            clock.now += 2.0
            return next(live)

        monkeypatch.setattr(
            process_tree,
            "time",
            SimpleNamespace(
                monotonic=lambda: clock.now,
                sleep=lambda seconds: setattr(clock, "now", clock.now + seconds),
            ),
        )
        monkeypatch.setattr(
            process_tree.os,
            "waitid",
            lambda *a, **k: next(observations),
            raising=False,
        )
        monkeypatch.setattr(
            process_tree.os, "killpg", lambda pgid, sent: signals.append(sent)
        )
        monkeypatch.setattr(
            process_tree, "process_group_exists", lambda pgid: next(exists)
        )
        monkeypatch.setattr(process_tree, "process_group_has_live_member", slow_poll)
        monkeypatch.setattr(process_tree, "_kernel_start_identity", lambda pid: None)

        class _Child:
            pid = 12345
            returncode: int | None = None

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = -signal.SIGKILL
                return self.returncode

        settled = process_tree.terminate_process_group(
            12345, timeout=1.0, child=cast(Any, _Child())
        )
        return settled, signals, len(polls), clock.now

    @_POSIX_ONLY
    def test_a_group_that_ended_during_a_slow_snapshot_is_settled(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """The flake under load: the budget ran out, the group did not outlive it.

        The run-state poll answers from a snapshot taken while the group was
        still there and returns after the deadline. The group is gone by then,
        and reporting it as undrained turns a finished browser install into a
        failed one. The verdict comes from one last look, not from waiting on.
        """
        settled, signals, polls, ended = self._settle_past_deadline(
            monkeypatch, exists=iter([True, False]), live=iter([True])
        )

        assert settled
        assert signals == [signal.SIGKILL, signal.SIGKILL]
        assert (polls, ended) == (1, 2.0), "the deadline was waited past"

    @_POSIX_ONLY
    def test_a_group_still_live_at_the_deadline_is_not_settled(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        settled, signals, polls, ended = self._settle_past_deadline(
            monkeypatch, exists=repeat(True), live=repeat(True)
        )

        assert not settled
        assert signals == [signal.SIGKILL, signal.SIGKILL]
        assert (polls, ended) == (1, 2.0), "the deadline was waited past"

    @_POSIX_ONLY
    def test_a_group_that_still_exists_at_the_deadline_is_not_settled_by_zombies(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """Past the deadline a snapshot showing only zombies is not trusted: a
        member it could not read may still run. Only the group's absence is."""
        settled, signals, polls, ended = self._settle_past_deadline(
            monkeypatch, exists=repeat(True), live=iter([True, False])
        )

        assert not settled
        assert signals == [signal.SIGKILL, signal.SIGKILL]
        assert (polls, ended) == (1, 2.0), "the deadline was waited past"

    @_LINUX_ONLY
    def test_a_zombie_only_group_settles_under_a_reaper_that_never_waits(
        self, tmp_path: Path
    ):
        """The same measurement against real processes rather than a fixture.

        ``PR_SET_CHILD_SUBREAPER`` makes the helper the parent every orphan
        below it reparents to, and it never waits for one: that is what a
        container's PID 1 is, without needing a container. The helper reports
        the grandchild's kernel state after the call, so a run that never
        produced a zombie fails instead of passing for the wrong reason.
        """
        marker = tmp_path / "pids"
        helper = subprocess.run(
            [sys.executable, "-c", _SUBREAPER_SETTLEMENT, str(marker)],
            cwd=_REPO_ROOT,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert helper.returncode == 0, helper.stderr
        settled, elapsed, state = helper.stdout.split()

        assert state == _ZOMBIE_STATE
        assert settled == "True"
        assert float(elapsed) < 2.0

    @_POSIX_ONLY
    def test_darwin_zombie_only_group_is_reaped_after_eperm(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        observations = iter([None, None, object()])
        signals: list[int] = []
        monkeypatch.setattr(
            process_tree.os,
            "waitid",
            lambda *a, **k: next(observations),
            raising=False,
        )

        def signal_group(pgid: int, sent: int) -> None:
            signals.append(sent)
            if len(signals) == 2:
                raise PermissionError("zombie-only process group")

        monkeypatch.setattr(process_tree.os, "killpg", signal_group)
        monkeypatch.setattr(process_tree, "process_group_exists", lambda pgid: False)
        monkeypatch.setattr(process_tree.time, "sleep", lambda seconds: None)

        class _Child:
            pid = 12345
            returncode: int | None = None

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = -signal.SIGKILL
                return self.returncode

        assert process_tree.terminate_process_group(
            12345, timeout=1.0, child=cast(Any, _Child())
        )
        assert signals == [signal.SIGKILL, signal.SIGKILL]

    @_POSIX_ONLY
    def test_eperm_before_the_killed_leader_is_waitable_is_waited_out(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """The loaded-macOS shape: the kill landed, waitid has not caught up.

        See the killpg EPERM entry in docs/daemon-measurements.md.
        """
        # Pre-kill check, after the kill, at the first EPERM, at the second.
        observations = iter([None, None, None, object()])
        signals: list[int] = []
        monkeypatch.setattr(
            process_tree.os,
            "waitid",
            lambda *a, **k: next(observations),
            raising=False,
        )

        def signal_group(pgid: int, sent: int) -> None:
            signals.append(sent)
            if len(signals) > 1:
                raise PermissionError("only an exiting leader is left")

        monkeypatch.setattr(process_tree.os, "killpg", signal_group)
        monkeypatch.setattr(process_tree, "process_group_exists", lambda pgid: False)
        monkeypatch.setattr(process_tree.time, "sleep", lambda seconds: None)

        class _Child:
            pid = 12345
            returncode: int | None = None

            def wait(self, timeout: float | None = None) -> int:
                self.returncode = -signal.SIGKILL
                return self.returncode

        child = _Child()
        assert process_tree.terminate_process_group(
            12345, timeout=1.0, child=cast(Any, child)
        )
        assert child.returncode == -signal.SIGKILL

    @_POSIX_ONLY
    def test_eperm_after_the_kill_still_gives_up_at_the_deadline(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """A leader that never becomes waitable cannot hold cleanup forever."""
        clock = [0.0]
        signals: list[int] = []
        monkeypatch.setattr(
            process_tree.os, "waitid", lambda *a, **k: None, raising=False
        )

        def signal_group(pgid: int, sent: int) -> None:
            signals.append(sent)
            if len(signals) > 1:
                raise PermissionError("only an exiting leader is left")

        def advance(seconds: float) -> None:
            clock[0] += seconds
            assert clock[0] < 60.0, "cleanup kept waiting past its deadline"

        monkeypatch.setattr(process_tree.os, "killpg", signal_group)
        monkeypatch.setattr(process_tree.time, "monotonic", lambda: clock[0])
        monkeypatch.setattr(process_tree.time, "sleep", advance)

        class _Child:
            pid = 12345
            returncode: int | None = None

        assert not process_tree.terminate_process_group(
            12345, timeout=1.0, child=cast(Any, _Child())
        )
        assert 1.0 <= clock[0] < 2.0

    @_POSIX_ONLY
    def test_a_group_never_signalled_fails_without_waiting_out_the_budget(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """EPERM on the first kill means no SIGKILL reached the leader."""
        monkeypatch.setattr(
            process_tree.os, "waitid", lambda *a, **k: None, raising=False
        )

        def refuse(pgid: int, sent: int) -> None:
            raise PermissionError("not ours to signal")

        monkeypatch.setattr(process_tree.os, "killpg", refuse)

        class _Child:
            pid = 12345
            returncode: int | None = None

        started = time.monotonic()
        assert not process_tree.terminate_process_group(
            12345, timeout=5.0, child=cast(Any, _Child())
        )
        assert time.monotonic() - started < 1.0

    @_POSIX_ONLY
    def test_a_reaped_leader_never_authorizes_a_numeric_group_kill(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        signals: list[int] = []
        monkeypatch.setattr(
            process_tree.os,
            "waitid",
            lambda *a, **k: (_ for _ in ()).throw(ChildProcessError()),
            raising=False,
        )
        monkeypatch.setattr(
            process_tree.os, "killpg", lambda pgid, sent: signals.append(sent)
        )

        class _Child:
            pid = 12345
            returncode = 0

        assert not process_tree.terminate_process_group(
            12345, timeout=1.0, child=cast(Any, _Child())
        )
        assert signals == []

    @_POSIX_ONLY
    def test_parent_lease_eof_removes_target_and_grandchild(self):
        target = (
            "import os,subprocess,sys,time; "
            "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(600)']); "
            "print(os.getpid(), child.pid, flush=True); time.sleep(600)"
        )
        supervisor = _supervisor(target)
        try:
            assert supervisor.stderr is not None
            assert supervisor.stdout is not None
            assert supervisor.stdin is not None
            worker_pid = _started_pid(supervisor)
            target_pid, grandchild_pid = map(int, supervisor.stdout.readline().split())
            assert os.getpgid(target_pid) == worker_pid

            supervisor.stdin.close()
            # Status 70 means the bounded group probe still saw a dead zombie.
            # It is a failed install, and live-process absence is the property
            # the shared cache depends on.
            assert supervisor.wait(timeout=30) in {1, 70}
            assert _wait_gone(worker_pid, target_pid, grandchild_pid)
            with pytest.raises(ProcessLookupError):
                os.killpg(worker_pid, 0)
        finally:
            if supervisor.poll() is None:
                os.killpg(supervisor.pid, signal.SIGKILL)
                supervisor.wait(timeout=30)

    @_POSIX_ONLY
    def test_worker_cleans_immediately_after_supervisor_death(self):
        target = (
            "import os,subprocess,sys,time; "
            "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(600)']); "
            "print(os.getpid(), child.pid, flush=True); time.sleep(600)"
        )
        supervisor = _supervisor(target)
        try:
            assert supervisor.stderr is not None
            assert supervisor.stdout is not None
            assert supervisor.stdin is not None
            worker_pid = _started_pid(supervisor)
            target_pid, grandchild_pid = map(int, supervisor.stdout.readline().split())

            os.kill(supervisor.pid, signal.SIGKILL)
            assert supervisor.wait(timeout=30) == -signal.SIGKILL
            assert _wait_gone(worker_pid, target_pid, grandchild_pid)
        finally:
            for pid in (
                locals().get("worker_pid"),
                locals().get("target_pid"),
                locals().get("grandchild_pid"),
            ):
                if isinstance(pid, int) and _liveness(pid) is not False:
                    os.kill(pid, signal.SIGKILL)

    @_POSIX_ONLY
    def test_worker_death_leaves_a_pinned_group_for_supervisor_cleanup(self):
        target = (
            "import os,subprocess,sys,time; "
            "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(600)']); "
            "print(os.getpid(), child.pid, flush=True); time.sleep(600)"
        )
        supervisor = _supervisor(target)
        try:
            assert supervisor.stderr is not None
            assert supervisor.stdout is not None
            worker_pid = _started_pid(supervisor)
            target_pid, grandchild_pid = map(int, supervisor.stdout.readline().split())

            os.kill(worker_pid, signal.SIGKILL)
            assert supervisor.wait(timeout=30) in {-signal.SIGKILL, 70}
            assert _wait_gone(worker_pid, target_pid, grandchild_pid)
        finally:
            if supervisor.poll() is None:
                os.killpg(supervisor.pid, signal.SIGKILL)
                supervisor.wait(timeout=30)
            for pid in (
                locals().get("worker_pid"),
                locals().get("target_pid"),
                locals().get("grandchild_pid"),
            ):
                if isinstance(pid, int) and _liveness(pid) is not False:
                    os.kill(pid, signal.SIGKILL)

    @_POSIX_ONLY
    def test_normal_target_exit_removes_a_lingering_descendant(self):
        target = (
            "import os,subprocess,sys; "
            "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(600)']); "
            "print(os.getpid(), child.pid, flush=True); raise SystemExit(7)"
        )
        supervisor = _supervisor(target)
        try:
            assert supervisor.stderr is not None
            assert supervisor.stdout is not None
            worker_pid = _started_pid(supervisor)
            target_pid, grandchild_pid = map(int, supervisor.stdout.readline().split())

            # Cleanup waits for the orphaned descendant's zombie to be collected,
            # then preserves the target's original status.
            assert supervisor.wait(timeout=30) == 7
            assert _wait_gone(worker_pid, target_pid, grandchild_pid)
        finally:
            if supervisor.poll() is None:
                os.killpg(supervisor.pid, signal.SIGKILL)
                supervisor.wait(timeout=30)

    @_POSIX_ONLY
    def test_hard_parent_exit_triggers_the_supervisor_lease(self):
        parent_script = r"""
import json, os, secrets, subprocess, sys
repo, target = sys.argv[1], sys.argv[2]
proc = subprocess.Popen(
    [sys.executable, "-I", "-m", "linkedin_mcp_server.installer_supervisor",
     "--", sys.executable, "-c", target],
    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    text=True, start_new_session=True, cwd=repo,
)
nonce = secrets.token_hex(32)
proc.stdin.write(nonce + "\n")
proc.stdin.flush()
assert proc.stderr.readline().strip() == "armed " + nonce
proc.stdin.write("start " + nonce + "\n")
proc.stdin.flush()
started, reported_nonce, worker_pid = proc.stderr.readline().split()
assert started == "started" and reported_nonce == nonce
worker_pid = int(worker_pid)
target_pid, grandchild_pid = map(int, proc.stdout.readline().split())
print(json.dumps([proc.pid, worker_pid, target_pid, grandchild_pid]), flush=True)
os._exit(0)
"""
        target = (
            "import os,subprocess,sys,time; "
            "child=subprocess.Popen([sys.executable,'-c','import time; time.sleep(600)']); "
            "print(os.getpid(), child.pid, flush=True); time.sleep(600)"
        )
        parent = subprocess.run(
            [sys.executable, "-c", parent_script, str(_REPO_ROOT), target],
            capture_output=True,
            text=True,
            timeout=30,
            check=True,
        )
        supervisor_pid, worker_pid, target_pid, grandchild_pid = json.loads(
            parent.stdout
        )
        try:
            assert _wait_gone(supervisor_pid, worker_pid, target_pid, grandchild_pid)
        finally:
            for pid in (supervisor_pid, worker_pid, target_pid, grandchild_pid):
                if _liveness(pid) is not False:
                    os.kill(pid, signal.SIGKILL)


@_POSIX_ONLY
def test_marked_group_kill_revalidates_kernel_identity(
    monkeypatch: pytest.MonkeyPatch,
):
    killed: list[tuple[int, signal.Signals]] = []
    original = dict(process_tree._registered_posix_groups)
    process_tree._registered_posix_groups.clear()

    def marked(leader: str, members: dict[int, str]) -> Any:
        return process_tree._PosixGroupRegistration(
            leader, members, markers={"browser"}, proved_markers={"browser"}
        )

    process_tree._registered_posix_groups.update(
        {
            123: marked("old", {124: "old-member"}),
            456: marked("gone", {457: "same-member"}),
            789: marked("gone", {790: "unknown-member"}),
        }
    )
    monkeypatch.setattr(
        process_tree,
        "_kernel_start_identity",
        lambda process: (
            "new" if process == 123 else "same-member" if process == 457 else None
        ),
    )
    monkeypatch.setattr(
        process_tree,
        "_posix_process_rows",
        lambda _deadline=None: {
            457: (1, 456, "same-member", "S"),
            790: (1, 789, None, "S"),
        },
    )
    monkeypatch.setattr(
        process_tree,
        "_scan_marked_posix_processes",
        lambda _marker, _deadline=None: process_tree._MarkerScan((), True),
    )
    monkeypatch.setattr(process_tree, "process_group_exists", lambda group: True)
    monkeypatch.setattr(os, "getpgrp", lambda: 100)
    monkeypatch.setattr(os, "killpg", lambda group, sig: killed.append((group, sig)))

    try:
        process_tree._kill_marked_process_groups("browser")
    finally:
        process_tree._registered_posix_groups.clear()
        process_tree._registered_posix_groups.update(original)

    assert killed == [(456, signal.SIGKILL)]


@_POSIX_ONLY
def test_registered_group_uses_kernel_fallback_when_snapshot_is_empty(
    monkeypatch: pytest.MonkeyPatch,
):
    registration = process_tree._PosixGroupRegistration(
        leader_identity=None,
        members={457: "member-start"},
    )
    monkeypatch.setattr(process_tree, "process_group_exists", lambda _group: True)
    monkeypatch.setattr(os, "getpgid", lambda process: 456 if process == 457 else 0)
    monkeypatch.setattr(
        process_tree,
        "_kernel_start_identity",
        lambda process: "member-start" if process == 457 else None,
    )

    assert process_tree._registered_group_still_matches(456, registration, {})


def test_unknown_leader_identity_does_not_authenticate_a_reused_group(
    monkeypatch: pytest.MonkeyPatch,
):
    registration = process_tree._PosixGroupRegistration(
        leader_identity=None,
        members={},
    )
    monkeypatch.setattr(process_tree, "process_group_exists", lambda _group: True)
    monkeypatch.setattr(process_tree, "_kernel_start_identity", lambda _process: None)

    assert not process_tree._registered_group_still_matches(
        456,
        registration,
        {456: (1, 456, None, "S")},
    )


@_POSIX_ONLY
def test_marked_kill_rescans_for_later_browser_groups(
    monkeypatch: pytest.MonkeyPatch,
):
    killed: list[tuple[int, signal.Signals]] = []
    original_groups = dict(process_tree._registered_posix_groups)
    original_markers = set(process_tree._registered_browser_markers)
    process_tree._registered_posix_groups.clear()
    process_tree._registered_browser_markers.clear()
    process_tree._registered_browser_markers.add("launch-marker")
    monkeypatch.setattr(
        process_tree,
        "_scan_marked_posix_processes",
        lambda _marker, _deadline=None: process_tree._MarkerScan((900,), True),
    )
    monkeypatch.setattr(
        process_tree,
        "_posix_process_rows",
        lambda _deadline=None: {900: (1, 789, "late-member", "S")},
    )
    monkeypatch.setattr(process_tree, "_kernel_start_identity", lambda process: None)
    monkeypatch.setattr(process_tree, "process_group_exists", lambda group: True)
    monkeypatch.setattr(os, "getpgrp", lambda: 100)
    monkeypatch.setattr(os, "killpg", lambda group, sig: killed.append((group, sig)))

    try:
        targeted = process_tree._kill_marked_process_groups("launch-marker")
        registration = process_tree._registered_posix_groups[789]
    finally:
        process_tree._registered_posix_groups.clear()
        process_tree._registered_posix_groups.update(original_groups)
        process_tree._registered_browser_markers.clear()
        process_tree._registered_browser_markers.update(original_markers)

    assert targeted == (789,)
    assert registration.members == {900: "late-member"}
    assert killed == [(789, signal.SIGKILL)]


@_POSIX_ONLY
def test_group_wait_polls_until_targeted_groups_disappear(
    monkeypatch: pytest.MonkeyPatch,
):
    checks = iter([True, True, False])
    slept: list[float] = []
    monkeypatch.setattr(process_tree, "_registered_browser_markers", set())
    monkeypatch.setattr(
        process_tree,
        "_registered_posix_groups",
        {
            456: process_tree._PosixGroupRegistration(
                leader_identity=None,
                members={457: "member-start"},
            )
        },
    )
    monkeypatch.setattr(
        process_tree,
        "_posix_process_rows",
        lambda _deadline=None: {457: (1, 456, "member-start", "S")},
    )
    monkeypatch.setattr(
        process_tree, "process_group_exists", lambda group: next(checks)
    )
    monkeypatch.setattr(process_tree.time, "sleep", slept.append)

    process_tree._wait_for_process_groups((456,))

    assert slept == [process_tree._JOB_POLL_SECONDS, process_tree._JOB_POLL_SECONDS]


@_POSIX_ONLY
def test_group_wait_stops_when_a_group_identity_is_reused(
    monkeypatch: pytest.MonkeyPatch,
):
    snapshots = iter(
        [
            {457: (1, 456, "member-start", "S")},
            {456: (1, 456, "reused-leader", "S")},
        ]
    )
    slept: list[float] = []
    monkeypatch.setattr(process_tree, "_registered_browser_markers", set())
    monkeypatch.setattr(
        process_tree,
        "_registered_posix_groups",
        {
            456: process_tree._PosixGroupRegistration(
                leader_identity="leader-start",
                members={457: "member-start"},
            )
        },
    )
    monkeypatch.setattr(
        process_tree, "_posix_process_rows", lambda _deadline=None: next(snapshots)
    )
    monkeypatch.setattr(process_tree, "process_group_exists", lambda _group: True)
    monkeypatch.setattr(process_tree.time, "sleep", slept.append)

    process_tree._wait_for_process_groups((456,))

    assert slept == [process_tree._JOB_POLL_SECONDS]


@_POSIX_ONLY
def test_reused_browser_group_replaces_the_old_registration(
    monkeypatch: pytest.MonkeyPatch,
):
    original = dict(process_tree._registered_posix_groups)
    process_tree._registered_posix_groups.clear()
    process_tree._registered_posix_groups[456] = process_tree._PosixGroupRegistration(
        "old", {457: "old-member"}
    )
    monkeypatch.setattr(process_tree, "_posix_process_rows", lambda: {})
    monkeypatch.setattr(
        process_tree,
        "_posix_detached_descendants",
        lambda *_args: ((458, 456, "new-member"),),
    )
    monkeypatch.setattr(
        process_tree, "_kernel_start_identity", lambda process: "new-leader"
    )

    try:
        process_tree.remember_detached_process_groups()
        registration = process_tree._registered_posix_groups[456]
        assert registration.leader_identity == "new-leader"
        assert registration.members == {458: "new-member"}
    finally:
        process_tree._registered_posix_groups.clear()
        process_tree._registered_posix_groups.update(original)


def test_confirmed_browser_close_forgets_its_marker_registration(
    monkeypatch: pytest.MonkeyPatch,
):
    marker = "launch-marker"
    shared = "shared-marker"
    monkeypatch.setattr(process_tree, "_registered_browser_markers", {marker, shared})
    monkeypatch.setattr(
        process_tree,
        "_registered_posix_groups",
        {
            456: process_tree._PosixGroupRegistration(
                leader_identity="leader",
                members={457: "member"},
                markers={marker},
            ),
            789: process_tree._PosixGroupRegistration(
                leader_identity="leader",
                members={790: "member"},
                markers={marker, shared},
            ),
        },
    )

    process_tree.forget_browser_process_marker(marker)

    assert process_tree._registered_browser_markers == {shared}
    assert 456 not in process_tree._registered_posix_groups
    assert process_tree._registered_posix_groups[789].markers == {shared}


@_POSIX_ONLY
class TestOneLaunchesResidualBrowser:
    """What a single browser close may kill, and what it must prove.

    Patchright's graceful close waits for the leader it spawned and for its
    temporary directories, and signals the detached group only when that attempt
    fails (1.61.2, 1.63.0 and 1.64.4, ``packages/utils/processLauncher.ts``). So
    a close that returns cleanly is not evidence, and the drain that supplies it
    runs while the owner keeps living -- which is what makes its aim, rather than
    its reach, the thing worth testing.
    """

    @staticmethod
    def _registry(monkeypatch: pytest.MonkeyPatch, groups: dict) -> None:
        monkeypatch.setattr(process_tree, "_registered_browser_markers", {"browser"})
        monkeypatch.setattr(process_tree, "_registered_posix_groups", groups)
        monkeypatch.setattr(
            process_tree,
            "_scan_marked_posix_processes",
            lambda _m, _deadline=None: process_tree._MarkerScan((), True),
        )
        monkeypatch.setattr(process_tree, "_kernel_start_identity", lambda _p: None)
        monkeypatch.setattr(os, "getpgrp", lambda: 100)

    def test_it_spares_a_group_only_ancestry_tied_to_this_launch(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """The installer supervisor is detached too, and nobody asked it to stop."""
        killed: list[tuple[int, signal.Signals]] = []
        alive = iter([True, False])
        self._registry(
            monkeypatch,
            {
                456: process_tree._PosixGroupRegistration(
                    leader_identity=None,
                    members={457: "browser-member"},
                    markers={"browser"},
                    proved_markers={"browser"},
                ),
                789: process_tree._PosixGroupRegistration(
                    leader_identity=None,
                    members={790: "installer-member"},
                    markers={"browser"},
                ),
            },
        )
        monkeypatch.setattr(
            process_tree,
            "_posix_process_rows",
            lambda _deadline=None: {
                457: (1, 456, "browser-member", "S"),
                790: (1, 789, "installer-member", "S"),
            },
        )
        monkeypatch.setattr(
            process_tree, "process_group_exists", lambda _group: next(alive)
        )
        monkeypatch.setattr(
            os, "killpg", lambda group, sig: killed.append((group, sig))
        )

        assert process_tree.drain_browser_process_marker("browser") is True
        assert killed == [(456, signal.SIGKILL)]
        assert 789 in process_tree._registered_posix_groups

    def test_it_never_signals_the_owners_own_group(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """A registration can only reach the owner's group by mistake, and once is enough."""
        killed: list[int] = []
        self._registry(
            monkeypatch,
            {
                100: process_tree._PosixGroupRegistration(
                    leader_identity=None,
                    members={101: "member"},
                    markers={"browser"},
                    proved_markers={"browser"},
                )
            },
        )
        monkeypatch.setattr(
            process_tree,
            "_posix_process_rows",
            lambda _deadline=None: {101: (1, 100, "member", "S")},
        )
        monkeypatch.setattr(process_tree, "process_group_exists", lambda _group: True)
        monkeypatch.setattr(os, "killpg", lambda group, _sig: killed.append(group))

        assert process_tree.drain_browser_process_marker("browser") is True
        assert killed == []

    def test_a_group_that_will_not_die_is_reported_rather_than_waited_out(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        killed: list[int] = []
        self._registry(
            monkeypatch,
            {
                456: process_tree._PosixGroupRegistration(
                    leader_identity=None,
                    members={457: "browser-member"},
                    markers={"browser"},
                    proved_markers={"browser"},
                )
            },
        )
        monkeypatch.setattr(
            process_tree,
            "_posix_process_rows",
            lambda _deadline=None: {457: (1, 456, "browser-member", "S")},
        )
        monkeypatch.setattr(process_tree, "process_group_exists", lambda _group: True)
        monkeypatch.setattr(os, "killpg", lambda group, _sig: killed.append(group))
        monkeypatch.setattr(process_tree.time, "sleep", lambda _seconds: None)

        assert (
            process_tree.drain_browser_process_marker("browser", timeout=0.0) is False
        )
        assert killed == [456]

    def test_a_marked_process_no_group_kill_can_reach_stays_unproven(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """The kill works on groups; the proof is that nothing carries the marker."""
        self._registry(monkeypatch, {})
        monkeypatch.setattr(
            process_tree,
            "_scan_marked_posix_processes",
            lambda _m, _deadline=None: process_tree._MarkerScan((900,), True),
        )
        monkeypatch.setattr(
            process_tree,
            "_posix_process_rows",
            lambda _deadline=None: {900: (1, 100, "owner-group", "S")},
        )
        monkeypatch.setattr(process_tree.time, "sleep", lambda _seconds: None)

        assert (
            process_tree.drain_browser_process_marker("browser", timeout=0.0) is False
        )

    def test_a_launch_that_registered_nothing_needs_no_scan(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(process_tree, "_registered_browser_markers", set())
        monkeypatch.setattr(
            process_tree,
            "_scan_marked_posix_processes",
            lambda _m, _deadline=None: pytest.fail(
                "scanned for a marker no browser was given"
            ),
        )

        assert process_tree.drain_browser_process_marker("browser") is True

    def test_a_scan_that_could_not_look_never_ends_the_drain(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """A broken ``ps`` reports an empty machine, and that is not a drain.

        The registry is empty here, so nothing is killed and nothing is waited
        for: the only thing standing between this and a confirmed shutdown is
        whether the scan that found nothing was able to look.
        """
        self._registry(monkeypatch, {})
        monkeypatch.setattr(
            process_tree,
            "_scan_marked_posix_processes",
            lambda _m, _deadline=None: process_tree._MarkerScan((), False),
        )
        monkeypatch.setattr(process_tree.time, "sleep", lambda _seconds: None)

        assert (
            process_tree.drain_browser_process_marker("browser", timeout=0.0) is False
        )

    def test_a_scan_that_looked_and_found_nothing_ends_the_drain(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """The same empty result, from a scan that actually ran."""
        self._registry(monkeypatch, {})
        monkeypatch.setattr(process_tree.time, "sleep", lambda _seconds: None)

        assert process_tree.drain_browser_process_marker("browser", timeout=0.0) is True


@_POSIX_ONLY
class TestTheMarkerScanSeparatesEmptyFromUnanswerable:
    """Outside Linux the scan shells out, and a shell-out has a third outcome.

    ``ps`` can be absent, hang or exit non-zero, and each of those produces the
    same no rows as a browser that has gone. Only one of the four is proof, so
    the scan reports whether it managed to look rather than leaving the caller
    to read it out of an empty tuple.
    """

    @staticmethod
    def _bsd(monkeypatch: pytest.MonkeyPatch) -> None:
        """Take the ``ps`` branch, which is the only one that can fail to answer."""
        monkeypatch.setattr(process_tree.sys, "platform", "darwin")

    def test_a_missing_ps_answers_nothing(self, monkeypatch: pytest.MonkeyPatch):
        self._bsd(monkeypatch)
        monkeypatch.setattr(process_tree.Path, "is_file", lambda _self: False)
        monkeypatch.setattr(
            process_tree.subprocess,
            "run",
            lambda *_args, **_kwargs: pytest.fail("ran a ps that is not installed"),
        )

        assert process_tree._scan_marked_posix_processes("marker") == (
            process_tree._MarkerScan((), False)
        )

    @pytest.mark.parametrize(
        "failure",
        [
            subprocess.TimeoutExpired(cmd="ps", timeout=1.0),
            subprocess.CalledProcessError(1, "ps"),
            OSError("could not execute ps"),
        ],
        ids=["timeout", "non-zero", "oserror"],
    )
    def test_a_ps_that_fails_answers_nothing(
        self, monkeypatch: pytest.MonkeyPatch, failure: Exception
    ):
        self._bsd(monkeypatch)
        monkeypatch.setattr(process_tree.Path, "is_file", lambda _self: True)

        def run(*_args: Any, **_kwargs: Any) -> Any:
            raise failure

        monkeypatch.setattr(process_tree.subprocess, "run", run)

        assert process_tree._scan_marked_posix_processes("marker") == (
            process_tree._MarkerScan((), False)
        )

    def test_a_ps_that_ran_and_saw_nothing_is_proof(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        self._bsd(monkeypatch)
        monkeypatch.setattr(process_tree.Path, "is_file", lambda _self: True)
        monkeypatch.setattr(
            process_tree.subprocess,
            "run",
            lambda *_args, **_kwargs: SimpleNamespace(stdout=b""),
        )

        assert process_tree._scan_marked_posix_processes("marker") == (
            process_tree._MarkerScan((), True)
        )

    def test_a_ps_that_ran_still_names_the_marked_processes(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        self._bsd(monkeypatch)
        monkeypatch.setattr(process_tree.Path, "is_file", lambda _self: True)
        rows = (
            b"  901 /chromium --headless\n"
            b"  902 /chromium LINKEDIN_MCP_BROWSER_PROCESS_MARKER=marker --type=gpu\n"
        )
        monkeypatch.setattr(
            process_tree.subprocess,
            "run",
            lambda *_args, **_kwargs: SimpleNamespace(stdout=rows),
        )

        assert process_tree._scan_marked_posix_processes("marker") == (
            process_tree._MarkerScan((902,), True)
        )

    def test_a_ps_slowed_by_load_still_answers(self, monkeypatch: pytest.MonkeyPatch):
        """A slow ``ps`` is still a working one, and its answer is still proof.

        Printing every process's environment takes up to about a second on an
        unloaded Mac, and load stretches it past that. Reading such a scan as
        unanswerable made a drain report a clean close as unconfirmed, which
        keeps the profile until the server restarts.
        """
        self._bsd(monkeypatch)
        monkeypatch.setattr(process_tree.Path, "is_file", lambda _self: True)
        answers_after = 3.0
        rows = b"  902 /chromium LINKEDIN_MCP_BROWSER_PROCESS_MARKER=marker\n"

        def run(*_args: Any, timeout: float, **_kwargs: Any) -> Any:
            # What `subprocess.run` does with a child that needs longer than it
            # is given, without spending the seconds.
            if timeout < answers_after:
                raise subprocess.TimeoutExpired(cmd="ps", timeout=timeout)
            return SimpleNamespace(stdout=rows)

        monkeypatch.setattr(process_tree.subprocess, "run", run)

        assert process_tree._scan_marked_posix_processes("marker") == (
            process_tree._MarkerScan((902,), True)
        )

    @pytest.mark.parametrize(
        ("group", "ancestry_delays", "marker_delays", "proved", "unscanned"),
        [
            pytest.param(None, (0.1,), (3.0, 6.0), False, True, id="marker-proof"),
            pytest.param(456, (0.1,), (3.0, 6.0), False, False, id="marker-wait"),
            pytest.param(100, (0.01, 1.0), (4.95,), False, True, id="ancestry-kill"),
            pytest.param(
                456, (0.01, 0.01, 1.0), (4.95,), False, False, id="ancestry-wait"
            ),
            pytest.param(100, (0.005, 1.0), (4.995,), False, False, id="pause-proof"),
            pytest.param(
                456, (0.005, 0.0, 1.0), (4.995,), False, False, id="pause-wait"
            ),
            pytest.param(None, (0.1,), (3.0,), True, False, id="slow-but-conclusive"),
        ],
    )
    def test_slow_scans_do_not_stretch_the_drain_past_its_budget(
        self,
        monkeypatch: pytest.MonkeyPatch,
        caplog: pytest.LogCaptureFixture,
        group: int | None,
        ancestry_delays: tuple[float, ...],
        marker_delays: tuple[float, ...],
        proved: bool,
        unscanned: bool,
    ):
        """Ancestry, marker scans and polling all spend the same close budget.

        Both scanners run for real; only the subprocess waits and the clock
        are simulated. The pause cases leave less than a polling interval,
        and the ancestry cases leave less than a snapshot's usual allowance.
        This bounds waits we control, not OS process creation or scheduling.

        *unscanned* is whether the drain may say it could not scan. A pause
        that spends the budget must end the drain on the scan that answered,
        rather than on a further round whose scans no longer may run.
        """
        self._bsd(monkeypatch)
        monkeypatch.setattr(process_tree.Path, "is_file", lambda _self: True)
        now = 0.0
        ancestry = chain(ancestry_delays, repeat(ancestry_delays[-1]))
        markers = chain(marker_delays, repeat(marker_delays[-1]))
        rows = b"  902 /chromium LINKEDIN_MCP_BROWSER_PROCESS_MARKER=browser\n"
        killed: list[int] = []

        def run(args: list[str], *, timeout: float, **_kwargs: Any) -> Any:
            nonlocal now
            assert now < process_tree._MARKER_DRAIN_SECONDS, (
                "A drain must not start another ps after its deadline"
            )
            marked = "eww" in args
            need = next(markers if marked else ancestry)
            if need > timeout:
                now += timeout
                raise subprocess.TimeoutExpired(cmd="ps", timeout=timeout)
            now += need
            if marked:
                return SimpleNamespace(stdout=rows if group is not None else b"")
            return SimpleNamespace(stdout=f"902 1 {group} S\n" if group else "")

        def sleep(seconds: float) -> None:
            nonlocal now
            now += seconds

        monkeypatch.setattr(process_tree.subprocess, "run", run)
        # A shim rather than a patch on ``time`` itself, which pytest and
        # asyncio read as well.
        monkeypatch.setattr(
            process_tree, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep)
        )
        monkeypatch.setattr(process_tree, "_registered_browser_markers", {"browser"})
        monkeypatch.setattr(process_tree, "_registered_posix_groups", {})
        monkeypatch.setattr(process_tree, "process_group_exists", lambda _group: True)
        monkeypatch.setattr(
            process_tree, "_kernel_start_identity", lambda _p: "browser-member"
        )
        monkeypatch.setattr(os, "getpgrp", lambda: 100)
        monkeypatch.setattr(os, "getpgid", lambda _pid: group)
        monkeypatch.setattr(os, "killpg", lambda group, _sig: killed.append(group))
        monkeypatch.setattr(os, "waitpid", lambda _pid, _options: (0, 0))

        with caplog.at_level(logging.ERROR, logger=process_tree.__name__):
            assert process_tree.drain_browser_process_marker("browser") is proved
        assert now <= process_tree._MARKER_DRAIN_SECONDS + 1e-9, (
            "Ancestry scans and polling must share the marker drain's deadline"
        )
        assert killed == ([456] if group == 456 else [])
        assert ("could not be scanned" in caplog.text) is unscanned

    @pytest.mark.parametrize("mode", ["missing", "failing"])
    def test_an_unusable_ps_is_reported_once_rather_than_once_per_poll(
        self, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, mode
    ):
        """The scan is the loop body, so its diagnosis may not be loud.

        A drain polls every ``_JOB_POLL_SECONDS`` against a ten second budget
        and scans twice a round, once to refresh the registry and once for the
        proof. Warning on each of those buries the single line that says what to
        do under about a thousand copies of the line that says it again. The
        drain says it once, at its deadline, and that is the line the operator
        needs.

        The clock is driven here rather than slept through, so the round count
        is the assertion rather than a timing accident.
        """
        self._bsd(monkeypatch)
        monkeypatch.setattr(
            process_tree.Path, "is_file", lambda _self: mode != "missing"
        )
        if mode == "failing":

            def run(*_args: Any, **_kwargs: Any) -> Any:
                raise subprocess.TimeoutExpired(cmd="ps", timeout=1.0)

            monkeypatch.setattr(process_tree.subprocess, "run", run)

        monkeypatch.setattr(process_tree, "_registered_browser_markers", {"browser"})
        monkeypatch.setattr(process_tree, "_registered_posix_groups", {})
        monkeypatch.setattr(
            process_tree, "_posix_process_rows", lambda _deadline=None: {}
        )
        monkeypatch.setattr(os, "getpgrp", lambda: 100)
        # A shim rather than a patch on the real module: ``process_tree.time``
        # *is* ``time``, so replacing ``monotonic`` there hands a scripted clock
        # to pytest and asyncio as well and the run never ends.
        #
        # Only the poll pause moves this clock, so the drain polls for its
        # whole budget however often it reads the time.
        now = 0.0

        def sleep(seconds: float) -> None:
            nonlocal now
            now += seconds

        monkeypatch.setattr(
            process_tree, "time", SimpleNamespace(monotonic=lambda: now, sleep=sleep)
        )

        # Counted around the real scan rather than around ``ps``, so a missing
        # executable and a broken one are measured the same way.
        scans = 0
        real_scan = process_tree._scan_marked_posix_processes

        def counting(
            marker: str, deadline: float | None = None
        ) -> process_tree._MarkerScan:
            nonlocal scans
            scans += 1
            return real_scan(marker, deadline)

        monkeypatch.setattr(process_tree, "_scan_marked_posix_processes", counting)

        with caplog.at_level(logging.DEBUG, logger=process_tree.__name__):
            assert (
                process_tree.drain_browser_process_marker("browser", timeout=1.0)
                is False
            )

        assert scans > 2, "the loop did not poll, so quietness proves nothing"
        assert any(record.levelno == logging.DEBUG for record in caplog.records), (
            "the scan diagnosed nothing at all, so the demotion lost it"
        )
        loud = [
            record.getMessage()
            for record in caplog.records
            if record.levelno >= logging.WARNING
        ]
        assert len(loud) == 1, loud
        assert "unproven" in loud[0]

    def test_the_real_scan_answers_for_a_marker_nobody_carries(self):
        """Against the platform's own process table rather than a double.

        Linux reads ``/proc`` and cannot be inconclusive; everywhere else this
        is the one assertion that ``ps`` is where the code looks for it and
        speaks the flags it is given.

        A loaded host can hold ``ps`` past the scan's bound, and the scan then
        rightly answers inconclusive. So the scan is asked again within the
        drain's own budget, the way a drain would ask it; a ``ps`` that never
        answers still fails at the deadline.
        """
        marker = secrets.token_hex(32)
        deadline = time.monotonic() + process_tree._MARKER_DRAIN_SECONDS
        while True:
            answer = process_tree._scan_marked_posix_processes(marker)
            if answer.conclusive:
                break
            assert time.monotonic() < deadline, "the platform scan never answered"
            time.sleep(process_tree._JOB_POLL_SECONDS)
        assert answer == process_tree._MarkerScan((), True)


@_POSIX_ONLY
def test_marker_drain_buries_a_group_whose_leader_already_exited():
    """The leader Patchright watched can go while its group does not.

    Two launches run at once here, because the drain has to aim: the second one
    stands in for every browser, installer and guardian that is not the one
    being closed, and it is still running afterwards.
    """
    surviving = secrets.token_hex(32)
    closing = secrets.token_hex(32)
    leader_code = (
        "import subprocess, sys\n"
        "child = subprocess.Popen(\n"
        "    [sys.executable, '-c', 'import time; time.sleep(600)'],\n"
        "    stdin=subprocess.DEVNULL,\n"
        "    stdout=subprocess.DEVNULL,\n"
        "    stderr=subprocess.DEVNULL,\n"
        ")\n"
        "print(child.pid, flush=True)\n"
    )

    leaders: list[subprocess.Popen[bytes]] = []
    children: list[int] = []

    def launch(marker: str) -> tuple[int, int]:
        environment = dict(os.environ)
        environment[process_tree._BROWSER_PROCESS_MARKER] = marker
        leader = subprocess.Popen(
            [sys.executable, "-c", leader_code],
            stdout=subprocess.PIPE,
            start_new_session=True,
            env=environment,
        )
        leaders.append(leader)
        child_pid = int(_first_line(leader))
        children.append(child_pid)
        # The leader exits at once, exactly as it does once Patchright has
        # closed the browser it spawned; its group outlives it.
        assert leader.wait(timeout=30) == 0
        return leader.pid, child_pid

    def register(marker: str, group: int) -> None:
        # Setup, before anything is drained: a scan that runs past its
        # snapshot bound registers nothing, so ask again until it has.
        deadline = time.monotonic() + 30.0
        while group not in process_tree._registered_posix_groups:
            assert time.monotonic() < deadline, "the scan never registered the group"
            process_tree.remember_detached_process_groups(marker)
            if group not in process_tree._registered_posix_groups:
                time.sleep(process_tree._JOB_POLL_SECONDS)

    try:
        closing_group, closing_child = launch(closing)
        surviving_group, surviving_child = launch(surviving)
        register(closing, closing_group)
        register(surviving, surviving_group)
        registration = process_tree._registered_posix_groups[closing_group]
        assert registration.proved_markers == {closing}

        assert process_tree.drain_browser_process_marker(closing) is True
        assert _wait_gone(closing_child)
        assert _alive(surviving_child), "the drain reached another launch"
        assert surviving in process_tree._registered_browser_markers
        assert surviving in (
            process_tree._registered_posix_groups[surviving_group].markers
        )
    finally:
        for marker in (closing, surviving):
            process_tree._registered_browser_markers.discard(marker)
        for leader in leaders:
            process_tree._registered_posix_groups.pop(leader.pid, None)
            # Only while the unreaped leader still holds its id is the group
            # surely ours; once it is reaped the children are killed by pid.
            if leader.poll() is None:
                with contextlib.suppress(OSError):
                    os.killpg(leader.pid, signal.SIGKILL)
            with contextlib.suppress(subprocess.TimeoutExpired):
                leader.wait(timeout=5)
            if leader.stdout is not None:
                leader.stdout.close()
        for pid in children:
            if _liveness(pid) is not False:
                with contextlib.suppress(OSError):
                    os.kill(pid, signal.SIGKILL)
        assert _wait_gone(*children)


def _a_buried_browser_job() -> Any:
    """A per-launch Job that already proved itself empty and let its handle go."""
    return cast(Any, SimpleNamespace(closed=True, drained=True))


def _modelled_pids(count: int) -> list[int]:
    """Ids for the processes a Win32 double models, none of them this one.

    The drain spares ``os.getpid()`` by design, so a fixed constant such as 700
    could collide with the worker running the test and take the exclusion
    branch instead of the one under test. Only the doubles ever see these.
    """
    current = os.getpid()
    return [current + offset for offset in range(1, count + 1)]


def test_windows_marker_drain_spares_the_owner_and_its_other_jobs(
    monkeypatch: pytest.MonkeyPatch,
):
    """The owner-Job sweep that runs after this launch's own Job was buried.

    Windows has no marker to read, so a Job is the whole of the attribution.
    This launch's Job is drained and closed first, which is what leaves its
    escapees -- anything that Job never held -- in scope here. The exclusions
    are then the substance: this owner, and the members of a Job it still holds
    for something else, which is where the installer supervisor and its worker
    sit and where any concurrent browser launch now sits too.
    """
    current = os.getpid()
    browser, installer = _modelled_pids(2)
    queries = iter([(current, browser, installer), (current, installer)])
    terminated: list[int] = []

    class ProcessHandle:
        def __init__(self, process: int) -> None:
            self.process = process

        def Close(self) -> None:
            pass

    class Api:
        @staticmethod
        def OpenProcess(access: int, inherit: bool, process: int) -> ProcessHandle:
            return ProcessHandle(process)

        @staticmethod
        def TerminateProcess(handle: ProcessHandle, status: int) -> None:
            terminated.append(handle.process)

    class Con:
        PROCESS_TERMINATE = 1
        PROCESS_QUERY_LIMITED_INFORMATION = 2

    class Job:
        JobObjectBasicProcessIdList = 3

        @staticmethod
        def QueryInformationJobObject(handle: int, information: int) -> tuple[int, ...]:
            assert handle == 123
            return next(queries)

        @staticmethod
        def IsProcessInJob(handle: ProcessHandle, job: Any) -> bool:
            if job == "installer-job":
                return handle.process == installer
            return True

    monkeypatch.setattr(process_tree, "_IS_WINDOWS", True)
    monkeypatch.setattr(process_tree, "_adopted_windows_job", 123)
    monkeypatch.setattr(
        process_tree,
        "_live_windows_jobs",
        [SimpleNamespace(job_handle="installer-job")],
    )
    monkeypatch.setattr(
        process_tree, "_windows_modules", lambda: (Api(), Con(), Job(), object())
    )
    monkeypatch.setattr(process_tree.time, "sleep", lambda _seconds: None)

    assert (
        process_tree.drain_browser_process_marker(
            "browser", containment=_a_buried_browser_job()
        )
        is True
    )
    assert terminated == [browser]


def test_windows_marker_drain_reports_a_member_that_stays(
    monkeypatch: pytest.MonkeyPatch,
):
    current = os.getpid()
    (member,) = _modelled_pids(1)
    terminated: list[int] = []

    class ProcessHandle:
        def __init__(self, process: int) -> None:
            self.process = process

        def Close(self) -> None:
            pass

    class Api:
        @staticmethod
        def OpenProcess(access: int, inherit: bool, process: int) -> ProcessHandle:
            return ProcessHandle(process)

        @staticmethod
        def TerminateProcess(handle: ProcessHandle, status: int) -> None:
            terminated.append(handle.process)

    class Con:
        PROCESS_TERMINATE = 1
        PROCESS_QUERY_LIMITED_INFORMATION = 2

    class Job:
        JobObjectBasicProcessIdList = 3

        @staticmethod
        def QueryInformationJobObject(handle: int, information: int) -> tuple[int, ...]:
            return (current, member)

        @staticmethod
        def IsProcessInJob(handle: ProcessHandle, job: Any) -> bool:
            return True

    monkeypatch.setattr(process_tree, "_IS_WINDOWS", True)
    monkeypatch.setattr(process_tree, "_adopted_windows_job", 123)
    monkeypatch.setattr(process_tree, "_live_windows_jobs", [])
    monkeypatch.setattr(
        process_tree, "_windows_modules", lambda: (Api(), Con(), Job(), object())
    )
    monkeypatch.setattr(process_tree.time, "sleep", lambda _seconds: None)

    assert (
        process_tree.drain_browser_process_marker(
            "browser", timeout=0.0, containment=_a_buried_browser_job()
        )
        is False
    )
    assert terminated == [member]


@pytest.mark.parametrize(
    ("installer", "ended_expected", "proved_expected"),
    [
        ("claims", False, True),
        ("raises", False, False),
        ("declines", True, True),
    ],
)
def test_windows_marker_drain_ends_only_a_member_every_held_job_declined(
    monkeypatch: pytest.MonkeyPatch,
    installer: str,
    ended_expected: bool,
    proved_expected: bool,
):
    """Membership in another held Job is a three-way answer.

    Two Jobs are held besides the adopted one. A member one of them claims is
    spared and the drain is proved. A member one of them could not be asked
    about, while the other declined, may be the installer or a concurrent
    launch: it is neither ended nor counted as gone, so the drain stays
    unproven at its deadline. Only a member every held Job declined is ended.
    """
    current = os.getpid()
    (member,) = _modelled_pids(1)
    terminated: list[int] = []
    asked: list[str] = []
    clock = SimpleNamespace(now=0.0)

    class ProcessHandle:
        def __init__(self, process: int) -> None:
            self.process = process

        def Close(self) -> None:
            pass

    class Api:
        @staticmethod
        def OpenProcess(access: int, inherit: bool, process: int) -> ProcessHandle:
            return ProcessHandle(process)

        @staticmethod
        def TerminateProcess(handle: ProcessHandle, status: int) -> None:
            terminated.append(handle.process)

    class Con:
        PROCESS_TERMINATE = 1
        PROCESS_QUERY_LIMITED_INFORMATION = 2

    class Job:
        JobObjectBasicProcessIdList = 3

        @staticmethod
        def QueryInformationJobObject(handle: int, information: int) -> tuple[int, ...]:
            # The member leaves the Job only if something terminates it.
            return (current,) if terminated else (current, member)

        @staticmethod
        def IsProcessInJob(handle: ProcessHandle, job: Any) -> bool:
            if job == 123:
                return True
            asked.append(job)
            if job == "installer-job":
                if installer == "raises":
                    raise OSError("IsProcessInJob did not answer")
                return installer == "claims"
            return False

    def sleep(seconds: float) -> None:
        clock.now += seconds

    monkeypatch.setattr(process_tree, "_IS_WINDOWS", True)
    monkeypatch.setattr(process_tree, "_adopted_windows_job", 123)
    monkeypatch.setattr(process_tree, "_adopted_windows_infrastructure", {})
    monkeypatch.setattr(
        process_tree,
        "_live_windows_jobs",
        [
            SimpleNamespace(job_handle="installer-job"),
            SimpleNamespace(job_handle="launch-job"),
        ],
    )
    monkeypatch.setattr(
        process_tree, "_windows_modules", lambda: (Api(), Con(), Job(), object())
    )
    monkeypatch.setattr(
        process_tree, "time", SimpleNamespace(monotonic=lambda: clock.now, sleep=sleep)
    )

    proved = process_tree.drain_browser_process_marker(
        "browser", timeout=1.0, containment=_a_buried_browser_job()
    )

    if "installer-job" not in asked:
        pytest.fail("the installer Job was never asked about the member")
    if installer != "claims" and "launch-job" not in asked:
        pytest.fail("the other held Job was never asked about the member")
    assert terminated == ([member] if ended_expected else [])
    assert proved is proved_expected


def test_linux_detached_discovery_does_not_need_ps(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(process_tree.sys, "platform", "linux")
    monkeypatch.setattr(
        process_tree,
        "_linux_process_rows",
        lambda: {
            10: (1, 10, "proc:owner", "S"),
            20: (10, 20, "proc:browser", "S"),
        },
    )
    monkeypatch.setattr(
        process_tree,
        "_ps_process_rows",
        lambda: pytest.fail("Linux discovery called ps"),
    )

    assert process_tree._posix_detached_descendants(10, 10) == (
        (20, 20, "proc:browser"),
    )


@pytest.mark.skipif(not sys.platform.startswith("linux"), reason="Linux procfs")
def test_linux_snapshot_needs_no_ps_binary():
    rows = process_tree._linux_process_rows()

    assert rows[os.getpid()] == (
        os.getppid(),
        os.getpgrp(),
        process_tree._kernel_start_identity(os.getpid()),
        "R",
    )


@_POSIX_ONLY
def test_daemon_hard_exit_signals_nothing_itself(tmp_path: Path):
    """The owner leaves as a Direct host's server does: without a signal.

    Its own status comes back rather than SIGKILL, so it did not end its group,
    and a detached descendant it registered is still running, so it swept no
    group either. Ending the browser is the crash guardian's marked drain.
    """
    marker = tmp_path / "daemon-descendant.txt"
    script = r"""
import subprocess
import sys
from pathlib import Path

from linkedin_mcp_server import process_tree
from linkedin_mcp_server.daemon import owner as daemon_owner

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(600)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
)
process_tree.remember_detached_process_groups()
# Through a rename, because the test waits for this path to exist and then
# reads it as an integer. A plain write creates the file before its bytes
# land, and a reader winning that gap reads an empty file or a truncated
# pid, which is still a valid integer naming some unrelated process.
marker = Path(sys.argv[1])
partial = marker.with_name(marker.name + ".partial")
partial.write_text(str(child.pid))
partial.replace(marker)
daemon_owner._exit_hard(None)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(marker)],
        cwd=_REPO_ROOT,
        start_new_session=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        # A deadline, not a count of polls: the child imports the daemon before
        # it starts anything, which a loaded host stretches to seconds (see
        # docs/daemon-measurements.md). The marker is checked again once an
        # exit is seen, because the child exits right after writing it.
        deadline = time.monotonic() + 30.0
        while not marker.exists():
            if process.poll() is not None and not marker.exists():
                stderr = process.stderr.read() if process.stderr is not None else ""
                pytest.fail(
                    "the daemon exited before creating its descendant: "
                    f"stderr={stderr!r}"
                )
            if time.monotonic() >= deadline:
                pytest.fail("the daemon did not create its descendant")
            time.sleep(0.01)

        descendant_pid = int(marker.read_text())
        assert process.wait(timeout=30) == 1
        assert _alive(descendant_pid)
    finally:
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=30)
        descendant_pid = locals().get("descendant_pid")
        if isinstance(descendant_pid, int) and _liveness(descendant_pid) is not False:
            os.kill(descendant_pid, signal.SIGKILL)


@_POSIX_ONLY
def test_crash_guardian_kills_the_owner_group_before_browser_drain(
    monkeypatch: pytest.MonkeyPatch,
):
    events: list[object] = []
    monkeypatch.setattr(process_guardian.sys, "argv", ["guardian", "10", "11", "456"])
    monkeypatch.setattr(
        process_guardian.os, "fdopen", lambda *_args, **_kwargs: io.BytesIO()
    )
    monkeypatch.setattr(process_guardian.os, "write", lambda *_args: 6)
    monkeypatch.setattr(process_guardian.os, "close", lambda _fd: None)
    monkeypatch.setattr(process_guardian.os, "getpgrp", lambda: 789)
    monkeypatch.setattr(
        process_guardian.os,
        "killpg",
        lambda group, sent: events.append(("kill", group, sent)),
    )
    monkeypatch.setattr(
        process_guardian,
        "_drain",
        lambda markers: events.append(("drain", markers)),
    )

    assert process_guardian.main() == 0
    assert events == [
        ("kill", 456, signal.SIGKILL),
        ("drain", set()),
    ]


@_POSIX_ONLY
def test_crash_guardian_requires_a_quiet_interval_after_an_empty_scan(
    monkeypatch: pytest.MonkeyPatch,
):
    snapshots = iter([set(), {456}, set()])
    now = [0.0]
    killed: list[int] = []

    def marked(_markers: set[str]) -> set[int]:
        return next(snapshots, set())

    def sleep(_seconds: float) -> None:
        now[0] += 0.5

    monkeypatch.setattr(process_guardian, "_marked_groups", marked)
    monkeypatch.setattr(process_guardian.os, "getpgrp", lambda: 100)
    monkeypatch.setattr(
        process_guardian.os,
        "killpg",
        lambda group, _signal: killed.append(group),
    )
    monkeypatch.setattr(process_guardian.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(process_guardian.time, "sleep", sleep)

    process_guardian._drain({"marker"})

    assert killed == [456]


def test_crash_guardian_scan_waits_for_a_ps_slowed_by_load(
    monkeypatch: pytest.MonkeyPatch,
):
    """A slow ``ps`` still answers, and the guardian has to wait for it.

    A scan cut off by its bound is asked again, so a bound that a loaded host's
    ``ps`` keeps exceeding never lets the drain see the browser at all: the
    profile stays held and the browser keeps running.
    """
    answers_after = 3.0
    rows = b"  902   902 /chromium LINKEDIN_MCP_BROWSER_PROCESS_MARKER=marker\n"

    def run(*_args: Any, timeout: float, **_kwargs: Any) -> Any:
        # What `subprocess.run` does with a child that needs longer than it is
        # given, without spending the seconds.
        if timeout < answers_after:
            raise subprocess.TimeoutExpired(cmd="ps", timeout=timeout)
        return SimpleNamespace(stdout=rows)

    monkeypatch.setattr(process_guardian.Path, "is_file", lambda _self: True)
    monkeypatch.setattr(process_guardian.subprocess, "run", run)

    assert process_guardian._ps_groups({"marker"}) == {902}


@_POSIX_ONLY
def test_crash_guardian_holds_profile_until_detached_browser_is_gone(
    tmp_path: Path,
):
    auth_root = tmp_path / "auth"
    marker = secrets.token_hex(32)
    browser_marker = secrets.token_hex(32)
    script = r"""
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from linkedin_mcp_server.process_tree import (
    new_browser_process_marker,
    remember_detached_process_groups,
    start_browser_guardian,
)
from linkedin_mcp_server.profile_lease import ProfileLease

auth_root = Path(sys.argv[1])
auth_root.mkdir(parents=True)
lease = ProfileLease(auth_root)
assert lease.try_acquire()
start_browser_guardian(lease.guardian_fd())
# The test chooses the browser's marker value, so its teardown finds the
# browser even if this owner stalls before reporting it. Sized as asked, so a
# production marker of the wrong length still fails the assert below.
secrets.token_hex = lambda nbytes: sys.argv[2][: 2 * nbytes]
marker, marker_environment = new_browser_process_marker()
assert marker == sys.argv[2]
environment = dict(os.environ)
environment.update(marker_environment)
browser = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(600)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
    env=environment,
)
remember_detached_process_groups(marker)
print(os.getpid(), browser.pid, flush=True)
time.sleep(600)
"""
    process = subprocess.Popen(
        [sys.executable, "-c", script, str(auth_root), browser_marker],
        cwd=_REPO_ROOT,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_marked_environment(marker),
    )
    contender = None
    try:
        reported_owner, browser_pid = map(int, _first_line(process).split())
        assert reported_owner == process.pid
        os.kill(process.pid, signal.SIGKILL)
        assert process.wait(timeout=30) == -signal.SIGKILL

        contender = ProfileLease(auth_root)
        _acquire_within(contender)
        assert not _alive(browser_pid)
        assert _wait_gone(browser_pid)
    finally:
        if contender is not None:
            contender.release()
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=30)
        _end_marked(marker, browser_marker)


@_POSIX_ONLY
def test_crash_guardian_stops_a_driver_before_its_delayed_browser_launch(
    tmp_path: Path,
):
    # The driver is unmarked, like the Node driver, and hands the marker only to
    # the browser it launches. It launches once the test holds the profile
    # again: the latest a surviving driver could, ordered by the lease rather
    # than by a wall-clock delay that a loaded scheduler can outlast.
    auth_root = tmp_path / "auth"
    marker = secrets.token_hex(32)
    browser_marker = secrets.token_hex(32)
    go = tmp_path / "launch"
    launched = tmp_path / "browser-pid"
    driver_code = r"""
import json
import os
import subprocess
import sys
import time
from pathlib import Path

go = Path(sys.argv[2])
while not go.exists():
    time.sleep(0.01)
environment = dict(os.environ)
environment.update(json.loads(sys.argv[3]))
browser = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(600)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
    env=environment,
)
marker = Path(sys.argv[1])
partial = marker.with_name(marker.name + ".partial")
partial.write_text(str(browser.pid))
partial.replace(marker)
time.sleep(600)
"""
    owner_code = r"""
import json
import os
import secrets
import subprocess
import sys
import time
from pathlib import Path

from linkedin_mcp_server.process_tree import (
    new_browser_process_marker,
    start_browser_guardian,
)
from linkedin_mcp_server.profile_lease import ProfileLease

auth_root = Path(sys.argv[1])
auth_root.mkdir(parents=True)
lease = ProfileLease(auth_root)
assert lease.try_acquire()
start_browser_guardian(lease.guardian_fd())
# The test chooses the browser's marker value, so its teardown finds the
# browser even if this owner stalls before reporting it. Sized as asked, so a
# production marker of the wrong length still fails the assert below.
secrets.token_hex = lambda nbytes: sys.argv[5][: 2 * nbytes]
marker, marker_environment = new_browser_process_marker()
assert marker == sys.argv[5]
driver = subprocess.Popen(
    [
        sys.executable,
        "-c",
        sys.argv[4],
        sys.argv[2],
        sys.argv[3],
        json.dumps(marker_environment),
    ],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
print(os.getpid(), driver.pid, flush=True)
time.sleep(600)
"""
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            owner_code,
            str(auth_root),
            str(launched),
            str(go),
            driver_code,
            browser_marker,
        ],
        cwd=_REPO_ROOT,
        start_new_session=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env=_marked_environment(marker),
    )
    contender = None
    try:
        reported_owner, driver_pid = map(int, _first_line(process).split())
        assert reported_owner == process.pid
        os.kill(process.pid, signal.SIGKILL)
        assert process.wait(timeout=30) == -signal.SIGKILL

        contender = ProfileLease(auth_root)
        _acquire_within(contender)
        go.touch()
        assert _wait_gone(driver_pid)
        assert not launched.exists()
    finally:
        if contender is not None:
            contender.release()
        if process.poll() is None:
            os.killpg(process.pid, signal.SIGKILL)
            process.wait(timeout=30)
        _end_marked(marker, browser_marker)


@_POSIX_ONLY
def test_process_marker_recovers_a_browser_after_driver_reparenting():
    marker = secrets.token_hex(32)
    driver_code = r"""
import os
import subprocess
import sys

environment = dict(os.environ)
environment[sys.argv[1]] = sys.argv[2]
browser = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(600)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
    start_new_session=True,
    env=environment,
)
print(browser.pid, flush=True)
"""
    driver = subprocess.Popen(
        [
            sys.executable,
            "-c",
            driver_code,
            process_tree._BROWSER_PROCESS_MARKER,
            marker,
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert driver.stdout is not None
    browser_pid = int(driver.stdout.readline())
    driver.wait(timeout=30)
    try:
        # Setup: a scan that runs past its snapshot bound registers nothing,
        # so ask again, bounded, until it has.
        deadline = time.monotonic() + 30.0
        while browser_pid not in process_tree._registered_posix_groups:
            assert time.monotonic() < deadline, "the scan never registered the group"
            process_tree.remember_detached_process_groups(marker)
            if browser_pid not in process_tree._registered_posix_groups:
                time.sleep(process_tree._JOB_POLL_SECONDS)
        registration = process_tree._registered_posix_groups[browser_pid]
        assert marker in process_tree._registered_browser_markers
        assert registration.members[browser_pid] == process_tree._kernel_start_identity(
            browser_pid
        )
    finally:
        process_tree._registered_browser_markers.discard(marker)
        process_tree._registered_posix_groups.pop(browser_pid, None)
        if _liveness(browser_pid) is not False:
            with contextlib.suppress(OSError):
                os.killpg(browser_pid, signal.SIGKILL)
        assert _wait_gone(browser_pid)


class _OwnerJobWindows:
    """The Win32 an owner's adoption and its later drains both see.

    One named Job whose members are ids with creation times; a terminated
    member leaves it, as on Windows. It stands for ``win32api``, ``win32con``,
    ``win32job`` and ``win32process`` at once, whose names do not overlap.
    """

    JOB_OBJECT_QUERY = 4
    JobObjectBasicProcessIdList = 3
    PROCESS_TERMINATE = 1
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

    def __init__(self, members: dict[int, float]) -> None:
        self.members = dict(members)
        self.terminated: list[int] = []

    def OpenJobObject(self, _access: int, _inherit: bool, _name: str) -> _JobHandle:
        return _JobHandle(123)

    def GetCurrentProcess(self) -> int:
        return -1

    def IsProcessInJob(self, process: Any, _job: Any) -> bool:
        return process == -1 or process.pid in self.members

    def QueryInformationJobObject(self, _job: Any, information: int) -> tuple:
        assert information == self.JobObjectBasicProcessIdList
        return tuple(self.members)

    def OpenProcess(self, _access: int, _inherit: bool, pid: int) -> Any:
        # The handle names the process holding the id when it was opened.
        return SimpleNamespace(pid=pid, created=self.members[pid], Close=lambda: None)

    def GetProcessTimes(self, handle: Any) -> dict[str, float]:
        return {"CreationTime": handle.created}

    def TerminateProcess(self, handle: Any, _status: int) -> None:
        self.terminated.append(handle.pid)
        if self.members.get(handle.pid) == handle.created:
            del self.members[handle.pid]


#: The adopted Job as Windows CI listed it under a venv: the gate's launcher,
#: the gate, its console host, this owner's launcher and this owner.
_GATE_LAUNCHER, _GATE, _CONSOLE, _OWNER_LAUNCHER, _OWNER = 3972, 8768, 6228, 7292, 6648


@pytest.mark.parametrize(
    "joined",
    [
        # A browser process that got past its own launch Job.
        pytest.param({700: 50.0}, id="escapee"),
        # The console host exited after adoption and its id went to a browser
        # process: the same id, a later creation time.
        pytest.param({_CONSOLE: 51.0}, id="reused-id"),
    ],
)
def test_a_drain_after_adoption_ends_only_what_joined_the_owner_job_later(
    monkeypatch: pytest.MonkeyPatch, joined: dict[int, float]
):
    """Everything the owner's Job held at adoption outlives a browser close.

    Not only the parent: under a venv the parent is the owner's own launcher,
    and the gate, its launcher and its console host sit above it. Ending them
    costs the frontend this owner's exit status, and on Windows CI the owner's
    next browser start then failed. What joined later is a browser's and goes,
    including a process that inherited an infrastructure id.
    """
    windows = _OwnerJobWindows(
        {
            _GATE_LAUNCHER: 1.0,
            _GATE: 2.0,
            _CONSOLE: 3.0,
            _OWNER_LAUNCHER: 4.0,
            _OWNER: 5.0,
        }
    )
    modules = {
        "win32api": windows,
        "win32con": windows,
        "win32job": windows,
        "win32process": windows,
        "winerror": SimpleNamespace(),
    }
    monkeypatch.setattr(
        process_tree,
        "os",
        SimpleNamespace(
            name="nt", getpid=lambda: _OWNER, getppid=lambda: _OWNER_LAUNCHER
        ),
    )
    monkeypatch.setattr(process_tree.importlib, "import_module", modules.__getitem__)
    monkeypatch.setattr(process_tree, "_IS_WINDOWS", True)
    monkeypatch.setattr(process_tree, "_adopted_windows_job", None)
    monkeypatch.setattr(process_tree, "_adopted_windows_infrastructure", {})
    monkeypatch.setattr(process_tree, "_live_windows_jobs", [])
    monkeypatch.setattr(process_tree.time, "sleep", lambda _seconds: None)

    process_tree.WindowsJob.adopt_current_process("named-owner")
    windows.members.update(joined)
    proved = process_tree.drain_browser_process_marker(
        "browser", timeout=1.0, containment=_a_buried_browser_job()
    )

    assert windows.terminated == list(joined)
    assert proved is True
    assert set(windows.members) == {
        _GATE_LAUNCHER,
        _GATE,
        _CONSOLE,
        _OWNER_LAUNCHER,
        _OWNER,
    } - set(joined)


def test_adopted_windows_job_revalidates_process_membership(
    monkeypatch: pytest.MonkeyPatch,
):
    current = os.getpid()
    (outsider,) = _modelled_pids(1)
    queries = iter([(current, outsider), (current,)])
    terminated: list[int] = []

    class ProcessHandle:
        def Close(self) -> None:
            pass

    class Api:
        @staticmethod
        def OpenProcess(access: int, inherit: bool, process: int) -> ProcessHandle:
            return ProcessHandle()

        @staticmethod
        def TerminateProcess(handle: ProcessHandle, status: int) -> None:
            terminated.append(status)

    class Con:
        PROCESS_TERMINATE = 1
        PROCESS_QUERY_LIMITED_INFORMATION = 2

    class Job:
        JobObjectBasicProcessIdList = 3

        @staticmethod
        def QueryInformationJobObject(handle: int, information: int) -> tuple[int, ...]:
            return next(queries)

        @staticmethod
        def IsProcessInJob(handle: ProcessHandle, job: int) -> bool:
            return False

    monkeypatch.setattr(process_tree, "_IS_WINDOWS", True)
    monkeypatch.setattr(process_tree, "_adopted_windows_job", 123)
    monkeypatch.setattr(process_tree, "_adopted_windows_infrastructure", {})
    monkeypatch.setattr(process_tree, "_live_windows_jobs", [])
    monkeypatch.setattr(
        process_tree, "_windows_modules", lambda: (Api(), Con(), Job(), object())
    )
    monkeypatch.setattr(process_tree.time, "sleep", lambda _seconds: None)

    process_tree.drain_browser_process_marker(
        "browser", containment=_a_buried_browser_job()
    )

    assert terminated == []


class TestWindowsJobObject:
    @_WINDOWS_ONLY
    def test_an_adopted_owner_outlives_the_handoff_and_its_exit_runs_the_job_down(
        self, tmp_path: Path
    ):
        """The owner's adopted handle keeps the Job; its exit is what ends it.

        Two phases, each with its own discriminating failure. Once the frontend
        closes its handoff handle, the owner's retained handle is the last one,
        so the owner and its descendant must still be running: an owner that
        never adopted, or let the handle go, has them killed here instead. Only
        then is the owner released to take the production terminal path, which
        sends nothing itself, and kill-on-close must end the descendant: a Job
        created without it leaves the descendant running. No Job handle stays
        open in this process across either phase.
        """
        script = r"""
import os
import subprocess
import sys
import threading

from linkedin_mcp_server.daemon import owner as daemon_owner
from linkedin_mcp_server.process_tree import WindowsJob

name = sys.argv[1]
WindowsJob.verify_current_process(name)
WindowsJob.adopt_current_process(name)
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(600)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
lines = []
released = threading.Event()


def wait_for_release():
    lines.append(sys.stdin.readline())
    released.set()


threading.Thread(target=wait_for_release, daemon=True).start()
print(os.getpid(), child.pid, flush=True)
if not released.wait(60) or lines != ["exit\n"]:
    os._exit(3)
daemon_owner._exit_hard(None)
"""

        def first_line(stream: Any) -> bytes:
            lines: list[bytes] = []
            reader = threading.Thread(
                target=lambda: lines.append(stream.readline()), daemon=True
            )
            reader.start()
            reader.join(60)
            if not lines:
                pytest.fail("the owner never reported that it had adopted the Job")
            return lines[0]

        job = process_tree.WindowsJob.named("owner-integration")
        nonce = process_tree.release_nonce()
        process = subprocess.Popen(
            process_tree.windows_gate_command(
                [sys.executable, "-c", script, cast(str, job.name)], nonce
            ),
            cwd=_REPO_ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        owner_pid: int | None = None
        descendant_pid: int | None = None
        try:
            job.assign_popen(process)
            assert process.stdin is not None
            process_tree.release_windows_gate(process.stdin, nonce)
            assert process.stdout is not None
            owner_pid, descendant_pid = map(int, first_line(process.stdout).split())

            job.close()
            # Kill-on-close ends the members after the last handle goes, not
            # inside CloseHandle, so a single look could come too early.
            settled = time.monotonic() + 1.0
            while time.monotonic() < settled:
                assert _alive(owner_pid) and _alive(descendant_pid), (
                    "closing the handoff handle ended the adopted owner's Job"
                )
                time.sleep(0.05)

            process.stdin.write(b"exit\n")
            process.stdin.flush()
            # Not the owner's status. The gate is a member of this Job, so the
            # rundown that follows the owner's exit can reach it before it
            # mirrors anything.
            process.wait(timeout=30)
            assert _wait_gone(owner_pid, descendant_pid), (
                "the owner's exit left the Job's members running"
            )
        finally:
            if not job.closed:
                job.terminate()
                process.wait(timeout=30)
                job.release_popen_handle(process)
                job.wait_until_empty(timeout=30)
            if process.stdin is not None:
                with contextlib.suppress(OSError):
                    process.stdin.close()
            if process.poll() is None:
                process.kill()
                process.wait(timeout=30)
            for pid in (owner_pid, descendant_pid):
                if isinstance(pid, int) and _liveness(pid) is not False:
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        check=False,
                    )

    @_WINDOWS_ONLY
    @pytest.mark.parametrize("held_stream", ["stdout", "stderr"])
    def test_normal_gate_exit_drains_descendants_holding_a_stream(
        self, held_stream: str
    ):
        script = r"""
import os
import subprocess
import sys

held = sys.argv[1]
child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(600)"],
    stdin=subprocess.DEVNULL,
    stdout=sys.stdout if held == "stdout" else subprocess.DEVNULL,
    stderr=sys.stderr if held == "stderr" else subprocess.DEVNULL,
)
control = sys.stderr if held == "stdout" else sys.stdout
print(os.getpid(), child.pid, file=control, flush=True)
"""
        job = process_tree.WindowsJob.anonymous()
        nonce = process_tree.release_nonce()
        process = subprocess.Popen(
            process_tree.windows_gate_command(
                [sys.executable, "-c", script, held_stream], nonce
            ),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        target_pid: int | None = None
        descendant_pid: int | None = None
        try:
            job.assign_popen(process)
            assert process.stdin is not None
            process_tree.release_windows_gate(process.stdin, nonce)
            control = process.stderr if held_stream == "stdout" else process.stdout
            held = process.stdout if held_stream == "stdout" else process.stderr
            assert control is not None and held is not None
            target_pid, descendant_pid = map(int, control.readline().split())

            assert process.wait(timeout=30) == 0
            assert _alive(descendant_pid)
            job.terminate()
            job.release_popen_handle(process)
            job.wait_until_empty(timeout=30)
            assert held.read() == b""
            assert _wait_gone(target_pid, descendant_pid)
        finally:
            if not job.closed:
                job.terminate()
                process.wait(timeout=30)
                job.release_popen_handle(process)
                job.wait_until_empty(timeout=30)
            if process.poll() is None:
                process.kill()
                process.wait(timeout=30)
            for pid in (target_pid, descendant_pid):
                if isinstance(pid, int) and _liveness(pid) is not False:
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        check=False,
                    )

    @_WINDOWS_ONLY
    async def test_asyncio_assignment_uses_the_real_popen_handle(self, tmp_path: Path):
        marker = tmp_path / "asyncio-members.txt"
        script = r"""
import os
import subprocess
import sys
import time
from pathlib import Path

child = subprocess.Popen(
    [sys.executable, "-c", "import time; time.sleep(600)"],
    stdin=subprocess.DEVNULL,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
# Through a rename, for the reason given at the detached-group fixture
# above: existence has to imply the whole line. Measured on Windows CI,
# where the reader saw the file between its creation and its content and
# failed unpacking two pids out of nothing.
marker = Path(sys.argv[1])
partial = marker.with_name(marker.name + ".partial")
partial.write_text(f"{os.getpid()} {child.pid}")
partial.replace(marker)
time.sleep(600)
"""
        job = process_tree.WindowsJob.anonymous()
        nonce = process_tree.release_nonce()
        process = await asyncio.create_subprocess_exec(
            *process_tree.windows_gate_command(
                [sys.executable, "-c", script, str(marker)], nonce
            ),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.PIPE,
        )
        from linkedin_mcp_server import bootstrap

        target_pid: int | None = None
        descendant_pid: int | None = None
        managed: bootstrap._InstallerProcess | None = None
        try:
            popen = job.assign_asyncio_process(process)
            wait = bootstrap._capture_windows_process_wait(process, popen)
            managed = bootstrap._InstallerProcess(
                process=process,
                windows_job=job,
                windows_popen=popen,
                windows_wait=wait,
                assigned=True,
            )
            assert getattr(popen, "_handle", None) is not None
            assert process.stdin is not None
            process_tree.release_windows_gate(process.stdin, nonce)
            await process.stdin.drain()

            for _ in range(500):
                if marker.exists():
                    break
                if process.returncode is not None:
                    stderr = (
                        await process.stderr.read()
                        if process.stderr is not None
                        else b""
                    )
                    pytest.fail(
                        "the assigned target exited before creating descendants: "
                        f"stderr={stderr!r}"
                    )
                await asyncio.sleep(0.01)
            else:
                pytest.fail("the assigned target did not create its descendants")
            target_pid, descendant_pid = map(int, marker.read_text().split())

            deadline = asyncio.get_running_loop().time() + 30
            await asyncio.shield(bootstrap._assigned_windows_cleanup(managed, deadline))
            assert _wait_gone(target_pid, descendant_pid)
        finally:
            if managed is not None and managed.assigned:
                deadline = asyncio.get_running_loop().time() + 30
                await asyncio.shield(
                    bootstrap._assigned_windows_cleanup(managed, deadline)
                )
            elif managed is None:
                if process.returncode is None:
                    if process.stdin is not None:
                        process.stdin.close()
                    process.kill()
                    await asyncio.wait_for(process.wait(), timeout=5)
                job.close()
            for pid in (target_pid, descendant_pid):
                if isinstance(pid, int) and _liveness(pid) is not False:
                    subprocess.run(
                        ["taskkill", "/PID", str(pid), "/T", "/F"],
                        check=False,
                    )

    @_WINDOWS_ONLY
    def test_a_compatible_outer_job_allows_the_managed_inner_job(self, tmp_path: Path):
        """Nesting, proved against an outer Job this test owns.

        Every managed Job this server creates is an inner one wherever the host
        already contains the server: a CI runner, a service wrapper, a terminal
        that groups its children. Whether Windows lets the browser and the
        installer keep their own Job in there is not something the code can
        decide, and it is the difference between contained and uncontained.

        This used to ask the runner whether it happened to be in a Job and skip
        when it was not, so the contract was only tested where nobody had
        arranged for it. The outer Job is built here instead: the helper below
        is assigned to it before it is released, so it always runs nested, and
        anything that stops it running nested fails rather than skips.
        """
        script = r"""
import importlib
import os
import subprocess
import sys
import time
from pathlib import Path

from linkedin_mcp_server import process_tree

win32api = importlib.import_module("win32api")
win32job = importlib.import_module("win32job")

print("pid", os.getpid(), flush=True)
# The parent checks this pid against its own outer Job handle and drops the
# file below once it holds, so everything after this point is nested and not
# merely hoping to be.
confirmed = Path(sys.argv[1])
for _ in range(6000):
    if confirmed.exists():
        break
    time.sleep(0.01)
else:
    raise SystemExit("the parent never confirmed the outer Job")
if not win32job.IsProcessInJob(win32api.GetCurrentProcess(), None):
    raise SystemExit("the helper is not contained in any Job")

job = process_tree.WindowsJob.anonymous()
nonce = process_tree.release_nonce()
target = subprocess.Popen(
    process_tree.windows_gate_command(
        [sys.executable, "-c", "import time; time.sleep(600)"], nonce
    ),
    stdin=subprocess.PIPE,
    stdout=subprocess.DEVNULL,
    stderr=subprocess.DEVNULL,
)
assigned = False
try:
    job.assign_popen(target)
    assigned = True
    handle = target._handle
    if not win32job.IsProcessInJob(handle, job.job_handle):
        raise SystemExit("the target did not join the managed inner Job")
    if not win32job.IsProcessInJob(handle, None):
        raise SystemExit("the target left the outer Job on the way in")
    process_tree.release_windows_gate(target.stdin, nonce)
    job.terminate()
    if target.wait(timeout=30) == 0:
        raise SystemExit("the inner Job did not terminate its target")
    job.release_popen_handle(target)
    job.wait_until_empty(timeout=30)
    print("nested inner job drained", flush=True)
finally:
    if not job.closed:
        if assigned:
            job.terminate()
            target.wait(timeout=30)
            job.release_popen_handle(target)
        elif target.poll() is None:
            target.kill()
            target.wait(timeout=5)
        job.close()
"""
        win32api = importlib.import_module("win32api")
        win32con = importlib.import_module("win32con")
        win32job = importlib.import_module("win32job")

        confirmed = tmp_path / "outer-job-confirmed"
        outer = process_tree.WindowsJob.anonymous()
        nonce = process_tree.release_nonce()
        helper = subprocess.Popen(
            process_tree.windows_gate_command(
                [sys.executable, "-c", script, str(confirmed)], nonce
            ),
            cwd=_REPO_ROOT,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        assigned = False
        try:
            outer.assign_popen(helper)
            assigned = True
            assert helper.stdin is not None and helper.stdout is not None
            process_tree.release_windows_gate(helper.stdin, nonce)

            # The gate spawns the helper as its own child, so the helper is in
            # this Job by inheritance rather than by assignment. Confirmed by
            # pid against this Job's handle, because ``IsProcessInJob(_, None)``
            # inside the helper would also answer yes to a Job the runner
            # arranged, which is the ambient condition this test replaced.
            reported = helper.stdout.readline().split()
            assert reported[:1] == [b"pid"], reported
            handle = win32api.OpenProcess(
                win32con.PROCESS_QUERY_LIMITED_INFORMATION, False, int(reported[1])
            )
            try:
                assert win32job.IsProcessInJob(handle, outer.job_handle)
            finally:
                handle.Close()

            confirmed.write_text("go", encoding="ascii")
            stdout, stderr = helper.communicate(timeout=180)
            assert helper.returncode == 0, stderr.decode("utf-8", "replace")
            assert b"nested inner job drained" in stdout
        finally:
            if helper.poll() is None:
                helper.kill()
                helper.wait(timeout=30)
            if not outer.closed:
                if assigned:
                    outer.terminate()
                    outer.release_popen_handle(helper)
                    outer.wait_until_empty(timeout=30)
                else:
                    outer.close()


# --------------------------------------------------------------------------
# Per-launch browser containment
# --------------------------------------------------------------------------


def _fake_patchright(process: Any) -> Any:
    """A ``Playwright`` handle shaped like the one patchright hands out.

    Only ever a convenience for the negative cases below. The shape itself is a
    claim about patchright and is measured against the real driver by
    ``test_the_patchright_driver_process_is_a_popen_this_module_can_assign``.
    """
    return SimpleNamespace(
        _impl_obj=SimpleNamespace(
            _connection=SimpleNamespace(_transport=SimpleNamespace(_proc=process))
        )
    )


def test_a_windows_launch_without_a_job_cannot_prove_its_shutdown(
    monkeypatch: pytest.MonkeyPatch,
):
    """The false proof this containment replaced.

    The Windows drain used to answer from the daemon owner's adopted Job and
    report "empty" whenever there was none. Direct mode never adopts one, and
    direct mode launches browsers: a residual Chromium after a graceful close
    therefore read as a clean shutdown, and the profile was released under it.
    """
    monkeypatch.setattr(process_tree, "_IS_WINDOWS", True)
    monkeypatch.setattr(process_tree, "_adopted_windows_job", None)

    assert (
        process_tree.drain_browser_process_marker("browser", containment=None) is False
    )


class TestTheBrowserLaunchJob:
    """One Job per browser, created before the driver can spawn anything."""

    _modules = staticmethod(TestWindowsJobSetup._modules)
    _patch_modules = staticmethod(TestWindowsJobSetup._patch_modules)

    def _windows(
        self,
        monkeypatch: pytest.MonkeyPatch,
        events: list[tuple[str, Any]],
        handle: _JobHandle,
        *,
        active: Iterator[object] | None = None,
    ) -> None:
        self._patch_modules(monkeypatch, self._modules(events, handle, active=active))
        monkeypatch.setattr(process_tree, "_IS_WINDOWS", True)
        monkeypatch.setattr(process_tree, "_adopted_windows_job", None)
        monkeypatch.setattr(process_tree, "_live_windows_jobs", [])
        monkeypatch.setattr(process_tree, "_retained_windows_jobs", [])

    def test_the_driver_is_assigned_before_it_launches_anything(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        self._windows(monkeypatch, events, handle)
        popen = type("Popen", (), {"_handle": 777})()
        driver = SimpleNamespace(
            _transport=SimpleNamespace(get_extra_info=lambda _name: popen)
        )

        job = process_tree.contain_browser_launch(_fake_patchright(driver))

        assert job is not None and not job.closed
        assert any(event[0] == "assign" and event[1][1] == 777 for event in events), (
            "the driver process never reached the Job"
        )
        # Kill-on-close, so a crash of this process ends the browser rather than
        # leaving it sitting on the profile.
        limits = next(event for event in events if event[0] == "limits")
        configured = cast(dict[str, Any], limits[1][2])
        assert configured["BasicLimitInformation"]["LimitFlags"] == 20

    def test_posix_gets_no_job_at_all(self, monkeypatch: pytest.MonkeyPatch):
        monkeypatch.setattr(process_tree, "_IS_WINDOWS", False)

        assert process_tree.contain_browser_launch(object()) is None

    def test_a_launch_that_cannot_be_contained_closes_the_job_it_opened(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        self._windows(monkeypatch, events, handle)
        driver = SimpleNamespace(
            _transport=SimpleNamespace(get_extra_info=lambda _name: None)
        )

        with pytest.raises(process_tree.ProcessTreeError, match="underlying Popen"):
            process_tree.contain_browser_launch(_fake_patchright(driver))

        assert handle.closed, "the unusable Job handle was leaked"
        assert process_tree._live_windows_jobs == []

    def test_a_driver_that_names_no_process_is_refused(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(process_tree, "_IS_WINDOWS", True)

        with pytest.raises(process_tree.ProcessTreeError, match="no driver process"):
            process_tree._patchright_driver_process(SimpleNamespace())

    def test_the_driver_is_found_in_the_patchright_1_66_layout(self):
        process = object()
        client = SimpleNamespace(_transport=SimpleNamespace(_proc=process))
        stop = SimpleNamespace(__self__=SimpleNamespace(_client=client))
        playwright = SimpleNamespace(stop=stop)

        assert process_tree._patchright_driver_process(playwright) is process

    def test_a_drained_job_is_ended_and_its_handle_released(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        self._windows(monkeypatch, events, handle, active=iter([0]))
        job = process_tree.WindowsJob.anonymous()

        assert (
            process_tree.drain_browser_process_marker("browser", containment=job)
            is True
        )
        assert any(event[0] == "terminate" for event in events)
        assert handle.closed
        assert job.drained

    def test_a_job_that_will_not_empty_keeps_its_handle_and_stays_unproven(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        self._windows(monkeypatch, events, handle, active=repeat(2))
        job = process_tree.WindowsJob.anonymous()

        assert (
            process_tree.drain_browser_process_marker(
                "browser", containment=job, timeout=0.0
            )
            is False
        )
        assert not handle.closed, "containment was released without proof"
        assert not job.drained
        assert job in process_tree._retained_windows_jobs

    def test_a_retry_answers_from_the_buried_jobs_own_verdict(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """A cancel can lose a proved drain's result; the Job cannot be re-asked.

        Once the handle is gone every Job query fails, so a retry that went back
        to the API would report an unproven shutdown and keep a profile that is
        provably free.
        """
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        self._windows(monkeypatch, events, handle, active=iter([0]))
        job = process_tree.WindowsJob.anonymous()
        assert (
            process_tree.drain_browser_process_marker("browser", containment=job)
            is True
        )
        terminations = sum(1 for event in events if event[0] == "terminate")

        assert (
            process_tree.drain_browser_process_marker("browser", containment=job)
            is True
        )
        assert sum(1 for event in events if event[0] == "terminate") == terminations

    def test_an_abandoned_job_never_claims_it_drained(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        events: list[tuple[str, Any]] = []
        handle = _JobHandle()
        self._windows(monkeypatch, events, handle)
        job = process_tree.WindowsJob.anonymous()
        job.close()

        assert (
            process_tree.drain_browser_process_marker("browser", containment=job)
            is False
        )


async def test_the_patchright_driver_process_is_a_popen_this_module_can_assign():
    """The dependency shape the Windows containment is built on, measured.

    Everything above this line reaches into patchright privates
    (``_impl_obj._connection._transport._proc``) and then into asyncio's
    (``_transport.get_extra_info("subprocess")``). A hand-written double for
    either would freeze an assumption rather than check one, so this draws the
    real driver and compares what came back.
    """
    from patchright.async_api import async_playwright

    playwright = await async_playwright().start()
    try:
        process = process_tree._patchright_driver_process(playwright)
        assert isinstance(process, asyncio.subprocess.Process)
        assert process.returncode is None, "the driver was not running"

        transport = getattr(process, "_transport", None)
        assert transport is not None
        popen = transport.get_extra_info("subprocess")
        assert isinstance(popen, subprocess.Popen)
        assert popen.pid == process.pid

        # ``WindowsJob.assign_popen`` reaches for exactly this attribute, and
        # only Windows has it: on POSIX the same ``Popen`` carries no handle,
        # which is why containment there is the environment marker instead.
        assert (getattr(popen, "_handle", None) is not None) is (os.name == "nt")
    finally:
        await playwright.stop()


@_WINDOWS_ONLY
def test_a_real_job_takes_a_grandchild_and_leaves_another_job_alone():
    """Real Windows Jobs: inheritance downwards, isolation sideways.

    The browser case in one shape. A Job assigned to a process it did not create
    still contains what that process spawns afterwards, which is what makes
    assigning the Node driver enough for the Chromium it launches next. And
    terminating that Job reaches nothing in the separate Job the installer runs
    under.
    """
    spawner = (
        "import subprocess, sys, time\n"
        'child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])\n'
        "print(child.pid, flush=True)\n"
        "time.sleep(300)\n"
    )
    browser_job = process_tree.WindowsJob.anonymous()
    installer_job = process_tree.WindowsJob.anonymous()
    parent = subprocess.Popen(
        [sys.executable, "-c", spawner],
        stdout=subprocess.PIPE,
        text=True,
    )
    bystander = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
    try:
        browser_job.assign_popen(parent)
        installer_job.assign_popen(bystander)
        assert parent.stdout is not None
        grandchild = int(parent.stdout.readline().strip())
        assert _alive(grandchild)

        assert (
            process_tree.drain_browser_process_marker(
                "browser", containment=browser_job, timeout=30.0
            )
            is True
        )

        assert _wait_gone(parent.pid, grandchild)
        assert _alive(bystander.pid), "the installer Job was caught in the drain"
    finally:
        for process, job in ((parent, browser_job), (bystander, installer_job)):
            if process.poll() is None:
                process.kill()
            process.wait(timeout=30)
            if not job.closed:
                job.close()


@_WINDOWS_ONLY
async def test_a_real_patchright_driver_is_ended_by_its_own_launch_job():
    from patchright.async_api import async_playwright

    playwright = await async_playwright().start()
    job = process_tree.contain_browser_launch(playwright)
    assert job is not None
    driver = process_tree._patchright_driver_process(playwright).pid
    try:
        assert _alive(driver)

        assert (
            process_tree.drain_browser_process_marker(
                "driver", containment=job, timeout=30.0
            )
            is True
        )

        assert _wait_gone(driver)
    finally:
        if not job.closed:
            job.close()
        try:
            await asyncio.wait_for(playwright.stop(), timeout=10)
        except BaseException:  # noqa: BLE001 - the driver was terminated on purpose
            pass


#: A parent that forks a grandchild into a session of its own and then never
#: waits for it, which is what makes the zombie stick. The grandchild announces
#: itself *after* ``setsid``, so a reader of that line is guaranteed to see it
#: already leading its own process group rather than still sharing its
#: parent's.
_ZOMBIE_HOLDER = (
    "import os, sys, time\n"
    "pid = os.fork()\n"
    "if pid == 0:\n"
    "    os.setsid()\n"
    "    print(os.getpid(), flush=True)\n"
    "    time.sleep(300)\n"
    "    os._exit(0)\n"
    "time.sleep(300)\n"
)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux procfs zombie states"
)
class TestALinuxZombieDoesNotHoldTheLocks:
    """A grandchild nobody will reap must not keep a group wait going.

    ``/proc`` keeps a zombie's PGID and its start time, so every identity check
    in this module still recognises it, and ``waitpid`` cannot collect it when
    its parent is somebody else -- a container's PID 1, or any parent that does
    not reap. Before the run-state check ``_wait_for_process_groups`` never saw
    such a group go: without a deadline it spun here forever, and a browser
    close that passes one could never be confirmed.
    """

    @staticmethod
    def _a_zombie_in_its_own_group() -> tuple[int, str, subprocess.Popen]:
        """An unreapable zombie's pid and start identity, plus the holder to kill."""
        holder = subprocess.Popen(
            [sys.executable, "-c", _ZOMBIE_HOLDER],
            stdout=subprocess.PIPE,
            text=True,
        )
        assert holder.stdout is not None
        zombie = int(holder.stdout.readline().strip())
        identity = process_tree._kernel_start_identity(zombie)
        assert identity is not None
        assert os.getpgid(zombie) == zombie, "the helper is not its own group leader"
        os.kill(zombie, signal.SIGKILL)
        for _ in range(500):
            fields = process_tree._stat_fields(zombie)
            if fields and fields[0] == process_tree._ZOMBIE_STATE:
                return zombie, identity, holder
            time.sleep(0.01)
        holder.kill()
        holder.wait(timeout=10)
        pytest.fail("no zombie was produced")

    @staticmethod
    def _wait_in_a_thread(group: int) -> tuple[threading.Thread, list[bool]]:
        answers: list[bool] = []
        thread = threading.Thread(
            target=lambda: answers.append(
                process_tree._wait_for_process_groups((group,))
            ),
            daemon=True,
        )
        thread.start()
        return thread, answers

    @staticmethod
    def _register(monkeypatch: pytest.MonkeyPatch, zombie: int, identity: str) -> None:
        monkeypatch.setattr(process_tree, "_registered_browser_markers", set())
        monkeypatch.setattr(
            process_tree,
            "_registered_posix_groups",
            {
                zombie: process_tree._PosixGroupRegistration(
                    leader_identity=identity,
                    members={zombie: identity},
                )
            },
        )

    def test_the_group_wait_stops_waiting_for_it(self, monkeypatch: pytest.MonkeyPatch):
        zombie, identity, holder = self._a_zombie_in_its_own_group()
        try:
            self._register(monkeypatch, zombie, identity)

            thread, answers = self._wait_in_a_thread(zombie)
            thread.join(timeout=30)

            assert not thread.is_alive(), "the drain is still waiting for a zombie"
            # True, because the group *is* gone: what is left of it can neither
            # open the profile nor be reaped by this owner.
            assert answers == [True]
        finally:
            holder.kill()
            holder.wait(timeout=10)

    def test_without_the_run_state_check_the_same_zombie_hangs_it(
        self, monkeypatch: pytest.MonkeyPatch
    ):
        """The mutation, run rather than argued.

        Turning the one new check off restores the hang on exactly the setup
        above, which is what makes the test above a test.
        """
        zombie, identity, holder = self._a_zombie_in_its_own_group()
        thread: threading.Thread | None = None
        try:
            self._register(monkeypatch, zombie, identity)
            monkeypatch.setattr(
                process_tree, "_has_exited_unreaped", lambda _pid, _state: False
            )

            thread, answers = self._wait_in_a_thread(zombie)
            thread.join(timeout=2)

            assert thread.is_alive(), "the zombie no longer holds the drain"
            assert answers == []
        finally:
            # Releasing the zombie ends the spinning thread: killing its holder
            # reparents it to init, which reaps it at once.
            holder.kill()
            holder.wait(timeout=10)
            if thread is not None:
                thread.join(timeout=30)


@pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="Linux procfs run states"
)
def test_the_linux_snapshot_reports_a_zombies_run_state():
    """The bulk scan has to carry the state, or every check pays a second read."""
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            (
                "import os, time\n"
                "pid = os.fork()\n"
                "if pid == 0:\n"
                "    os._exit(0)\n"
                "print(pid, flush=True)\n"
                "time.sleep(300)\n"
            ),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        zombie = int(holder.stdout.readline().strip())
        for _ in range(500):
            rows = process_tree._linux_process_rows()
            if rows.get(zombie, (0, 0, None, None))[3] == process_tree._ZOMBIE_STATE:
                break
            time.sleep(0.01)
        else:  # pragma: no cover - the helper failed to leave a zombie
            pytest.fail("the snapshot never reported a zombie state")

        assert process_tree._has_exited_unreaped(zombie, rows[zombie][3])
        assert not process_tree._has_exited_unreaped(holder.pid, rows[holder.pid][3])
    finally:
        holder.kill()
        holder.wait(timeout=10)


@_POSIX_ONLY
def test_a_live_process_is_never_mistaken_for_a_zombie():
    """Only the zombie state is discounted, and only for what it proves.

    A stopped or uninterruptible process can still come back and still holds
    what it opened, so the locks stay. Reading any state but ``Z`` as gone is
    the failure this rules out.
    """
    live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert not process_tree._has_exited_unreaped(live.pid, None)
        for state in ("S", "R", "T", "D", "I"):
            assert not process_tree._has_exited_unreaped(live.pid, state)
        assert process_tree._has_exited_unreaped(live.pid, "Z")
    finally:
        live.kill()
        live.wait(timeout=10)
