"""Runs one of several equal parts of the suite, for CI's parallel runners.

``--part=2/3`` keeps every third collected test, starting at the second.
Neighbours go to different parts, so each part gets its share of a slow file. A
new test joins by being collected.

``--part-record=DIRECTORY`` writes the id of every test the whole run selects to
``collected.txt`` and of each test that ran here, skipped ones included, to
``ran.txt``. ``scripts/ci_parts.py`` compares them across the parts.

Pass both with ``=``. Pytest looks for the first ``conftest.py`` before it knows
these options, and takes a separate value that exists as a path for a test
directory. An xdist worker then starts without this plugin, and pytest exits
with 0 after running nothing.
"""

from __future__ import annotations

from pathlib import Path

import pytest


def _part(value: str) -> tuple[int, int]:
    number, _, count = value.partition("/")
    part = int(number), int(count)
    if not 1 <= part[0] <= part[1]:
        raise ValueError(value)
    return part


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption("--part", type=_part, metavar="NUMBER/COUNT")
    parser.addoption("--part-record", type=Path, metavar="DIRECTORY")


def _write(directory: Path, name: str, ids: list[str]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text("".join(f"{i}\n" for i in ids), encoding="utf-8")


# Last, so that `-m` has already removed what this run does not select.
@pytest.hookimpl(trylast=True)
def pytest_collection_modifyitems(
    config: pytest.Config, items: list[pytest.Item]
) -> None:
    record = config.getoption("part_record")
    worker = getattr(config, "workerinput", {"workerid": "gw0"})
    # Every xdist worker collects the same tests, so one of them writes the list.
    if record is not None and worker["workerid"] == "gw0":
        _write(record, "collected.txt", [item.nodeid for item in items])
    part = config.getoption("part")
    if part is None:
        return
    number, count = part
    others = [item for i, item in enumerate(items) if i % count != number - 1]
    config.hook.pytest_deselected(items=others)
    items[:] = items[number - 1 :: count]


class _RanTests:
    def __init__(self, directory: Path) -> None:
        self.directory = directory
        self.ids: list[str] = []

    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if report.when == "teardown":
            self.ids.append(report.nodeid)

    def pytest_sessionfinish(self) -> None:
        _write(self.directory, "ran.txt", self.ids)


def pytest_configure(config: pytest.Config) -> None:
    record = config.getoption("part_record")
    # Under xdist the controller receives every worker's reports.
    if record is not None and not hasattr(config, "workerinput"):
        config.pluginmanager.register(_RanTests(record))
