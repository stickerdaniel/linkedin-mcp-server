"""Contract for the root pointers to disclosed agent instructions."""

from pathlib import Path

import pytest


_ROOT = Path(__file__).resolve().parent.parent


@pytest.mark.documents
@pytest.mark.parametrize(
    ("pointer", "target"),
    [
        (
            "- Before you push a PR branch, open or merge a PR, or wait for or "
            "answer a PR review, read "
            "[.agents/pull-requests.md](.agents/pull-requests.md).",
            ".agents/pull-requests.md",
        ),
        (
            "For a live workspace check, use the commands in section 3 of "
            "[.agents/skills/2-repro-issue/SKILL.md]"
            "(.agents/skills/2-repro-issue/SKILL.md), with `--log-level DEBUG`.",
            ".agents/skills/2-repro-issue/SKILL.md",
        ),
    ],
)
def test_root_pointer_loads_the_disclosed_instructions(pointer: str, target: str):
    instructions = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")

    assert instructions.count(pointer) == 1
    assert (_ROOT / target).is_file()
