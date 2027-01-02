"""CI runs every Linux test in exactly one part, and the check proves it."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

_TESTS = Path(__file__).resolve().parent
_CHECK = _TESTS.parent / "scripts" / "ci_parts.py"

_SUITE = """
import pytest

@pytest.mark.xdist_group("browser_runtime")
@pytest.mark.parametrize("case", range(6))
def test_browser(case):
    pass

@pytest.mark.parametrize("case", ["a b", "c::d", "\\u00fc", "1", "2", "3", "4"])
def test_other(case):
    pass

@pytest.mark.skip
def test_skipped():
    pass

@pytest.mark.documents
def test_document():
    pass
"""


def _record(part: Path, *, collected: list[str], ran: list[str]) -> None:
    part.mkdir(parents=True)
    (part / "collected.txt").write_text("".join(f"{i}\n" for i in collected))
    (part / "ran.txt").write_text("".join(f"{i}\n" for i in ran))


def _check(parts: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_CHECK), str(parts)],
        check=False,
        capture_output=True,
        text=True,
    )


def test_the_parts_share_out_every_selected_test(tmp_path: Path) -> None:
    suite = tmp_path / "suite"
    suite.mkdir()
    (suite / "conftest.py").write_text('pytest_plugins = ("parts",)\n')
    (suite / "pytest.ini").write_text("[pytest]\nmarkers = documents\n")
    (suite / "test_suite.py").write_text(_SUITE, encoding="utf-8")
    parts = tmp_path / "parts"
    for number in (1, 2, 3):
        (parts / str(number)).mkdir(parents=True)
        run = subprocess.run(
            [sys.executable, "-m", "pytest", "-m", "not documents"]
            + ["-n", "2", "--dist", "loadgroup", f"--part={number}/3"]
            + [f"--part-record={parts / str(number)}"],
            cwd=suite,
            env={**os.environ, "PYTHONPATH": str(_TESTS)},
            check=False,
            capture_output=True,
            text=True,
        )
        assert run.returncode == 0, run.stdout + run.stderr

    ran = [(parts / str(n) / "ran.txt").read_text().splitlines() for n in (1, 2, 3)]
    assert sorted(len(part) for part in ran) == [4, 5, 5]
    assert [sum("test_browser" in test for test in part) for part in ran] == [2, 2, 2]
    assert not any("test_document" in test for part in ran for test in part)
    assert _check(parts).returncode == 0


@pytest.mark.parametrize(
    ("ran", "problem"),
    [
        ([["a::1"], ["a::2"]], "ran in no part: a::3"),
        ([["a::1", "a::2"], ["a::2", "a::3"]], "ran 2 times: a::2"),
        ([["a::1", "a::3"]], "ran in no part: a::2"),
    ],
)
def test_a_lost_or_repeated_test_fails_the_check(
    tmp_path: Path, ran: list[list[str]], problem: str
) -> None:
    for number, tests in enumerate(ran):
        _record(tmp_path / str(number), collected=["a::1", "a::2", "a::3"], ran=tests)

    result = _check(tmp_path)

    assert result.returncode == 1
    assert result.stderr.splitlines() == [problem]


def test_a_test_only_one_part_collected_must_run(tmp_path: Path) -> None:
    _record(tmp_path / "1", collected=["a::1"], ran=["a::1"])
    _record(tmp_path / "2", collected=["a::1", "a::2"], ran=[])

    assert _check(tmp_path).stderr.splitlines() == ["ran in no part: a::2"]


def test_no_record_fails_the_check(tmp_path: Path) -> None:
    assert _check(tmp_path).returncode == 1
