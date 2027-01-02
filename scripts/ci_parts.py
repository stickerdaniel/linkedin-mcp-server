"""Require that the parts of the Linux tests ran every test exactly once.

Takes the folder that holds one folder per part, each written by
``pytest --part-record`` (``tests/parts.py``).
"""

from __future__ import annotations

import sys
from collections import Counter
from pathlib import Path


def _ids(path: Path) -> list[str]:
    return path.read_text(encoding="utf-8").split("\n")[:-1]


def problems(parts: list[Path]) -> list[str]:
    collected = {test for part in parts for test in _ids(part / "collected.txt")}
    ran = Counter(test for part in parts for test in _ids(part / "ran.txt"))
    if not collected:
        return ["no test was collected"]
    return [
        *(f"ran in no part: {test}" for test in sorted(collected - ran.keys())),
        *(f"ran {n} times: {test}" for test, n in sorted(ran.items()) if n > 1),
    ]


def main(directory: Path) -> int:
    parts = sorted(path for path in directory.iterdir() if path.is_dir())
    found = problems(parts)
    for problem in found:
        print(problem, file=sys.stderr)
    if found:
        return 1
    counts = [len(_ids(part / "ran.txt")) for part in parts]
    print(f"{sum(counts)} tests ran once each, per part: {counts}")
    return 0


if __name__ == "__main__":
    sys.exit(main(Path(sys.argv[1])))
