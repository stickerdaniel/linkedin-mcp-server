"""Contract for the root release-skill pointer."""

from pathlib import Path


_ROOT = Path(__file__).resolve().parent.parent
_POINTER = (
    "- To cut a release, read "
    "[.agents/skills/release/SKILL.md](.agents/skills/release/SKILL.md)."
)


def test_root_pointer_loads_the_release_skill():
    instructions = (_ROOT / "AGENTS.md").read_text(encoding="utf-8")

    assert instructions.count(_POINTER) == 1
    assert (_ROOT / ".agents" / "skills" / "release" / "SKILL.md").is_file()
