"""The committed changelog text stays within the fragment length limit.

release-captain measures the changelog again after the release pull request is
merged, which stops the release. Highlights and hand edits of the changelog
reach that check unmeasured, so this checks them in the pull request.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CHANGELOG = _REPO_ROOT / "docs/CHANGELOG.md"
_HIGHLIGHTS = _REPO_ROOT / ".github/release-highlights.md"

# The limit release-captain has for a fragment and for a changelog entry.
MAX_FRAGMENT_CHARS = 90

_VERSION = re.compile(r"## (\S+) \(")
# The link release-captain appends, and the credit a release body may carry.
_TRAILING_LINK = re.compile(
    r" \(\[#[0-9]+\]\([^)]*\)(?: by @[A-Za-z0-9-]+(?:\[bot\])?)?\)$"
)


def _bullets(changelog: str) -> list[tuple[str, str]]:
    """Every top-level bullet, as (version, joined text)."""
    bullets: list[tuple[str, list[str]]] = []
    version = "an unversioned section"
    in_bullet = False
    for line in changelog.splitlines():
        heading = _VERSION.match(line)
        if heading:
            version = heading[1]
        if line.startswith("- "):
            bullets.append((version, [line[2:]]))
            in_bullet = True
        elif in_bullet and line[:1].isspace() and line.strip():
            bullets[-1][1].append(line)
        else:
            in_bullet = False
    return [
        (version, " ".join(line.strip() for line in lines).strip())
        for version, lines in bullets
    ]


def _too_long(entries: list[tuple[str, str]]) -> list[str]:
    return [
        f"{where}: {len(text)} characters: {text}"
        for where, text in entries
        if len(text) > MAX_FRAGMENT_CHARS
    ]


@pytest.mark.documents
def test_every_changelog_bullet_is_within_the_limit() -> None:
    changelog = _CHANGELOG.read_text(encoding="utf-8")
    bullets = [
        (f"CHANGELOG.md {version}", _TRAILING_LINK.sub("", text))
        for version, text in _bullets(changelog)
    ]

    # A parser that finds nothing would pass any changelog.
    assert bullets
    if _HIGHLIGHTS.is_file():
        bullets += [
            (_HIGHLIGHTS.name, _TRAILING_LINK.sub("", text))
            for _, text in _bullets(_HIGHLIGHTS.read_text(encoding="utf-8"))
        ]
    assert not _too_long(bullets), (
        f"CHANGELOG.md bullets longer than {MAX_FRAGMENT_CHARS} characters, "
        "without their pull request link:\n" + "\n".join(_too_long(bullets))
    )
