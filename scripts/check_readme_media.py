"""Require before and after screenshots when a pull request changes a README.

Runs in the README media workflow from the trusted base revision. The pull
request's body, its rendering and its files arrive as API data and are never
checked out or executed.
"""

from __future__ import annotations

import argparse
import json
import re
from html.parser import HTMLParser
from pathlib import Path
from typing import Any

INVALID_PR_DATA = "Unable to read current pull request data."
INVALID_FILES_DATA = "Unable to read the pull request's changed files."
INVALID_BODY_HTML = "Unable to read the rendered pull request description."

# The files API lists at most this many files, however many pages are read.
MAX_FILES = 3000
TOO_MANY_FILES = (
    f"This pull request changes more than {MAX_FILES} files, which the files "
    "API cannot list in full. Split it into smaller pull requests."
)
INCOMPLETE_FILES = (
    "The changed files returned for this pull request do not match its "
    "changed_files count. Rerun the check."
)

# Echo a path only when it cannot carry a newline, a workflow command or a
# bidirectional control character; the name comes from the pull request.
_SHOWABLE = re.compile(r"[A-Za-z0-9._/+-]{1,200}")

# A maintainer applies this label when a change to a README leaves the
# rendered page as it was, such as an edit inside an HTML comment.
EXEMPT_LABEL = "no-visual-change"

# Files that readers see as rendered Markdown. GitHub renders every README.md
# under its folder listing. PyPI shows README.md as the project description
# (`readme` in pyproject.toml). Docker Hub shows docs/docker-hub.md (the
# release workflow uploads it). Claude Desktop shows the `long_description`
# of manifest.json, so only that key counts there. The workflow's `paths`
# filter lists the same files.
_README = re.compile(r"(?:.*/)?README\.md")
_DOCKER_HUB = "docs/docker-hub.md"
_MANIFEST = "manifest.json"
_LONG_DESCRIPTION = re.compile(r'[+-]\s*"long_description"\s*:')

_BEFORE = re.compile(r"\bbefore\b", re.IGNORECASE)
_AFTER = re.compile(r"\bafter\b", re.IGNORECASE)


class _Rendered(HTMLParser):
    """Collect the images and the text of GitHub's rendered HTML.

    GitHub's renderer has already dropped HTML comments, escaped code and
    resolved reference images. Alt text counts as text: a dropped file named
    before.png labels itself.
    """

    def __init__(self) -> None:
        super().__init__()
        self.images = 0
        self.text: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "img":
            return
        found = dict(attrs)
        # An image without a source shows nothing, and GitHub renders custom
        # emoji such as :shipit: as <img class="emoji">.
        if not found.get("src") or "emoji" in (found.get("class") or "").split():
            return
        self.images += 1
        self.text.append(found.get("alt") or "")

    def handle_data(self, data: str) -> None:
        self.text.append(data)


class _InputError(Exception):
    pass


def _read_json(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        raise _InputError from None


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _load_files(path: Path) -> list[dict[str, Any]]:
    """Flatten ``gh api --paginate --slurp`` output: a list of pages."""
    data = _read_json(path)
    if not isinstance(data, list) or any(not isinstance(page, list) for page in data):
        raise _InputError
    files = [entry for page in data for entry in page]
    for entry in files:
        if not isinstance(entry, dict):
            raise _InputError
        if not isinstance(entry.get("filename"), str):
            raise _InputError
        if not isinstance(entry.get("status"), str):
            raise _InputError
        patch = entry.get("patch")
        if patch is not None and not isinstance(patch, str):
            raise _InputError
    return files


def _inventory_error(changed_files: int, files: list[dict[str, Any]]) -> str | None:
    """Refuse a file list that cannot be the whole pull request.

    Pagination does not lift the API's ceiling, and a lost or repeated page
    still parses, so an exempt title would otherwise pass unseen files.
    """
    if changed_files > MAX_FILES:
        return TOO_MANY_FILES
    names = [entry["filename"] for entry in files]
    if len(set(names)) != len(names) or len(names) != changed_files:
        return INCOMPLETE_FILES
    return None


def _shown(path: str) -> str:
    return path if _SHOWABLE.fullmatch(path) else "a file with an unsafe name"


def _load_pr(path: Path) -> tuple[int, bool]:
    """Return the changed file count and whether the PR is exempt."""
    data = _read_json(path)
    if not isinstance(data, dict):
        raise _InputError
    changed_files = data.get("changed_files")
    labels = data.get("labels")
    if not _is_int(changed_files) or changed_files < 0:
        raise _InputError
    if not isinstance(labels, list) or any(
        not isinstance(label, dict) or not isinstance(label.get("name"), str)
        for label in labels
    ):
        raise _InputError
    exempt = any(label["name"] == EXEMPT_LABEL for label in labels)
    return changed_files, exempt


def _is_rendered_page(path: Any) -> bool:
    return isinstance(path, str) and (
        _README.fullmatch(path) is not None or path == _DOCKER_HUB
    )


def rendered_files(files: list[dict[str, Any]]) -> list[str]:
    """The changed files whose rendered output readers see.

    A rename counts by either name, so moving a README away still shows.
    """
    found: list[str] = []
    for entry in files:
        path = entry["filename"]
        if _is_rendered_page(path) or _is_rendered_page(entry.get("previous_filename")):
            found.append(path)
        elif path == _MANIFEST:
            # Without a patch (a diff too large for the API) the change cannot
            # be ruled out, so it counts.
            patch = entry.get("patch")
            if patch is None or any(
                _LONG_DESCRIPTION.match(line) for line in patch.splitlines()
            ):
                found.append(path)
    return found


def has_comparison(body_html: str) -> bool:
    """Whether the rendered description shows two images and names before and after."""
    rendered = _Rendered()
    rendered.feed(body_html)
    rendered.close()
    text = " ".join(rendered.text)
    return (
        rendered.images >= 2
        and _BEFORE.search(text) is not None
        and _AFTER.search(text) is not None
    )


def check(
    body_html: str, files: list[dict[str, Any]], *, exempt: bool = False
) -> list[str]:
    """Return one diagnostic per problem, or an empty list."""
    changed = rendered_files(files)
    if not changed or exempt or has_comparison(body_html):
        return []
    names = ", ".join(_shown(path) for path in changed)
    message = (
        f"This pull request changes {names}, which readers see rendered. "
        "Add a before and an after screenshot of every changed section to "
        "the PR description."
    )
    if _MANIFEST in changed:
        message += (
            " For manifest.json, show the long_description rendered as "
            "Markdown, not the JSON source."
        )
    message += (
        " docs/pr-media.md in this repository explains how to capture and "
        "upload them. "
        f"A maintainer adds the {EXEMPT_LABEL} label when the rendered page "
        "does not change."
    )
    return [message]


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pr-json", type=Path, required=True)
    parser.add_argument("--files-json", type=Path, required=True)
    parser.add_argument(
        "--body-html",
        type=Path,
        required=True,
        help="The description as GitHub's Markdown API renders it.",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    try:
        changed_files, exempt = _load_pr(args.pr_json)
    except _InputError:
        print(f"::error::{INVALID_PR_DATA}")
        return 1
    try:
        files = _load_files(args.files_json)
        if any(
            not isinstance(entry.get("previous_filename", ""), str) for entry in files
        ):
            raise _InputError
    except _InputError:
        print(f"::error::{INVALID_FILES_DATA}")
        return 1
    inventory_error = _inventory_error(changed_files, files)
    if inventory_error is not None:
        print(f"::error::{inventory_error}")
        return 1
    try:
        body_html = args.body_html.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        print(f"::error::{INVALID_BODY_HTML}")
        return 1

    errors = check(body_html, files, exempt=exempt)
    for error in errors:
        print(f"::error::{error}")
    return 1 if errors else 0


if __name__ == "__main__":
    raise SystemExit(main())
