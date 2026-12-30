"""Contracts for release notes and publication controls."""

from __future__ import annotations

import os
import re
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parent.parent
_WORKFLOW = _REPO_ROOT / ".github" / "workflows" / "release.yml"
_SHOULD_RELEASE = "steps.check.outputs.should-release == 'true'"
_NEW_VERSION = "${{ steps.check.outputs.new-version }}"
_RELEASED_VERSION = "${{ needs.check-version-bump.outputs.new-version }}"
_CAPTAIN = "stickerdaniel/release-captain"


def _workflow() -> dict[str, Any]:
    workflow = yaml.safe_load(_WORKFLOW.read_text(encoding="utf-8"))
    if True in workflow:
        workflow["on"] = workflow.pop(True)
    return workflow


def _step(job: dict[str, Any], name: str) -> dict[str, Any]:
    [step] = [step for step in job["steps"] if step.get("name") == name]
    return step


def test_notes_are_composed_before_anything_is_published() -> None:
    jobs = _workflow()["jobs"]
    check = jobs["check-version-bump"]
    names = [step.get("name") for step in check["steps"]]

    # The author lookup reads pull requests with the job's own token.
    assert check["permissions"] == {"contents": "read", "pull-requests": "read"}
    assert names.index("Check if version was bumped") < names.index(
        "Compose release notes"
    )
    assert jobs["build"]["needs"] == "check-version-bump"
    assert "build" in jobs["publish-pypi"]["needs"]

    compose = _step(check, "Compose release notes")
    assert compose["if"] == _SHOULD_RELEASE
    assert re.fullmatch(rf"{re.escape(_CAPTAIN)}@[0-9a-f]{{40}}", compose["uses"])
    assert compose["with"] == {
        "check": "release-notes",
        "release-version": _NEW_VERSION,
        "release-tag": f"v{_NEW_VERSION}",
        "previous-tag": "auto",
        "changelog": "docs/CHANGELOG.md",
        "install-template": ".github/RELEASE_NOTES_TEMPLATE.md",
        "notes-file": "${{ runner.temp }}/notes.md",
        "notes-artifact": "release-notes",
    }


def test_release_body_comes_from_the_composed_notes() -> None:
    jobs = _workflow()["jobs"]
    release = jobs["create-github-release"]

    assert not any(
        "actions/checkout" in step.get("uses", "") for step in release["steps"]
    )
    downloads = [
        step["with"]["name"]
        for step in release["steps"]
        if "actions/download-artifact" in step.get("uses", "")
    ]
    assert downloads == ["github-release-assets", "release-notes"]
    create = _step(release, "Create GitHub Release")
    # release-captain stores the notes as notes.md, whatever notes-file says.
    assert create["with"]["body_path"] == "notes.md"
    assert create["with"]["generate_release_notes"] is False
    assert "*.mcpb" in create["with"]["files"]


def test_contributors_are_thanked_only_after_the_github_release() -> None:
    thanks = _workflow()["jobs"]["thanks"]

    assert "if" not in thanks
    assert "create-github-release" in thanks["needs"]
    assert thanks["permissions"] == {"contents": "read", "pull-requests": "write"}
    assert thanks["with"] == {
        "tag": f"v{_RELEASED_VERSION}",
        "version": _RELEASED_VERSION,
        "project": "LinkedIn MCP",
        "changelog": "docs/CHANGELOG.md",
    }


def _git_env(home: Path) -> dict[str, str]:
    return {
        "PATH": os.environ["PATH"],
        "HOME": str(home),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": os.devnull,
        "GIT_AUTHOR_NAME": "Release Test",
        "GIT_AUTHOR_EMAIL": "release-test@example.test",
        "GIT_COMMITTER_NAME": "Release Test",
        "GIT_COMMITTER_EMAIL": "release-test@example.test",
    }


def _git(cwd: Path, *args: str, env: dict[str, str]) -> None:
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "-c", "tag.gpgsign=false", *args],
        cwd=cwd,
        env=env,
        check=True,
        capture_output=True,
    )


def _rev_parse(repo: Path, ref: str) -> str:
    return subprocess.run(
        ["git", "rev-parse", ref],
        cwd=repo,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


@pytest.mark.parametrize(
    ("tagged", "highlights", "message"),
    [
        (True, False, None),
        (False, False, "::error::Found no tag v4.25.0."),
        (True, True, "::error::.github/release-highlights.md is not in this release."),
    ],
    ids=["complete", "previous-version-unpublished", "late-highlights"],
)
def test_release_stops_when_entries_would_be_lost(
    tmp_path: Path, tagged: bool, highlights: bool, message: str | None
) -> None:
    """Run the workflow's own step on a commit that bumps 4.25.0 to 4.26.0."""
    check = _workflow()["jobs"]["check-version-bump"]
    step = _step(check, "Check nothing is left behind")
    assert step["if"] == _SHOULD_RELEASE
    names = [step.get("name") for step in check["steps"]]
    assert names.index(step["name"]) < names.index("Compose release notes")

    env = _git_env(tmp_path)
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "--quiet", str(origin), env=env)
    repo = tmp_path / "repo"
    (repo / ".github").mkdir(parents=True)
    _git(repo, "init", "--quiet", "--initial-branch=main", env=env)
    _git(repo, "remote", "add", "origin", str(origin), env=env)
    for version in ("4.25.0", "4.26.0"):
        (repo / "pyproject.toml").write_text(
            f'[project]\nname = "demo"\nversion = "{version}"\n', encoding="utf-8"
        )
        _git(repo, "add", ".", env=env)
        _git(repo, "commit", "--quiet", "-m", version, env=env)
    if tagged:
        _git(repo, "push", "--quiet", "origin", "HEAD~1:refs/tags/v4.25.0", env=env)
    if highlights:
        (repo / ".github/release-highlights.md").write_text("- Late.\n", "utf-8")

    result = subprocess.run(
        ["bash", "-e"],
        input=step["run"],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert result.returncode == (0 if message is None else 1), result.stderr
    assert (message or "refs/tags/v4.25.0") in result.stdout


@pytest.mark.parametrize(
    ("existing", "returncode", "message", "tagged"),
    [
        (None, 0, "Created and pushed tag v4.26.1 at {released}", "released"),
        ("lightweight", 0, "Tag v4.26.1 already points at {released}", "released"),
        ("annotated", 0, "Tag v4.26.1 already points at {released}", "released"),
        (
            "elsewhere",
            1,
            "::error::Tag v4.26.1 points at {other}, not {released}",
            "other",
        ),
    ],
    ids=["new", "lightweight", "annotated", "elsewhere"],
)
def test_tag_step_tags_only_the_released_commit(
    tmp_path: Path,
    existing: str | None,
    returncode: int,
    message: str,
    tagged: str,
) -> None:
    """Run the workflow's own tag step against a local origin."""
    job = _workflow()["jobs"]["tag"]
    assert job["env"]["VERSION"] == (
        "${{ needs.check-version-bump.outputs.new-version }}"
    )
    step = _step(job, "Create release tag")
    env = _git_env(tmp_path)
    origin = tmp_path / "origin.git"
    _git(tmp_path, "init", "--bare", "--quiet", str(origin), env=env)
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--quiet", "--initial-branch=main", env=env)
    _git(repo, "remote", "add", "origin", str(origin), env=env)
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", "Earlier", env=env)
    _git(repo, "commit", "--quiet", "--allow-empty", "-m", "Release", env=env)
    _git(repo, "push", "--quiet", "origin", "main", env=env)
    shas = {"released": _rev_parse(repo, "HEAD"), "other": _rev_parse(repo, "HEAD~1")}
    if existing is not None:
        target = shas["other" if existing == "elsewhere" else "released"]
        annotation = ["-a", "-m", "v4.26.1"] if existing == "annotated" else []
        _git(repo, "tag", *annotation, "v4.26.1", target, env=env)
        _git(repo, "push", "--quiet", "origin", "refs/tags/v4.26.1", env=env)
        # A fresh checkout holds no tags.
        _git(repo, "tag", "-d", "v4.26.1", env=env)

    result = subprocess.run(
        # What Actions runs for a step without an explicit shell.
        ["bash", "-e"],
        input=step["run"],
        cwd=repo,
        env={**env, "VERSION": "4.26.1", "GITHUB_SHA": shas["released"]},
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )

    assert result.returncode == returncode, result.stdout + result.stderr
    assert message.format(**shas) in result.stdout
    assert _rev_parse(origin, "refs/tags/v4.26.1^{commit}") == shas[tagged]
