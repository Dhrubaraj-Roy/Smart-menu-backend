#!/usr/bin/env python3
"""Determine and apply Semantic Version bumps from Git commit history."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from core.versioning import parse_semver, validate_semver

BREAKING_SUBJECT_RE = re.compile(r"^[a-z]+(?:\([^)]+\))?!:", re.IGNORECASE)
FEAT_SUBJECT_RE = re.compile(r"^feat(?:\([^)]+\))?:", re.IGNORECASE)


def bump_semver(version: str, level: str) -> str:
    """Increment a SemVer string according to level ('major', 'minor', or 'patch')."""
    major, minor, patch = parse_semver(version)
    if level == "major":
        return f"{major + 1}.0.0"
    if level == "minor":
        return f"{major}.{minor + 1}.0"
    if level == "patch":
        return f"{major}.{minor}.{patch + 1}"
    raise ValueError(f"Unsupported bump level: {level!r}")


def detect_bump_level(commit_messages: list[str]) -> str:
    """Infer SemVer bump level from Conventional Commit messages; default to 'patch'."""
    level = "patch"
    for message in commit_messages:
        lines = [line.strip() for line in message.splitlines() if line.strip()]
        if not lines:
            continue
        subject = lines[0]
        if BREAKING_SUBJECT_RE.match(subject) or "BREAKING CHANGE:" in message:
            return "major"
        if FEAT_SUBJECT_RE.match(subject):
            level = "minor"
    return level


def _run_git(*args: str, cwd: Path, check: bool = True) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=check,
        capture_output=True,
        text=True,
    )


def _tag_exists(tag: str, cwd: Path) -> bool:
    output = _run_git("tag", "--list", tag, cwd=cwd).stdout.strip()
    return tag in output.splitlines()


def _latest_version_tag(cwd: Path) -> str | None:
    result = _run_git(
        "describe",
        "--tags",
        "--abbrev=0",
        "--match",
        "v[0-9]*",
        "HEAD",
        cwd=cwd,
        check=False,
    )
    if result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _commits_since(tag: str | None, cwd: Path) -> list[str]:
    rev_range = f"{tag}..HEAD" if tag else "HEAD"
    raw = _run_git("log", rev_range, "--format=%B%x1e", cwd=cwd).stdout.strip()
    return [entry.strip() for entry in raw.split("\x1e") if entry.strip()]


def _write_github_output(values: dict[str, str]) -> None:
    output_path = os.getenv("GITHUB_OUTPUT")
    if not output_path:
        return
    with Path(output_path).open("a", encoding="utf-8") as handle:
        for key, value in values.items():
            handle.write(f"{key}={value}\n")


def main() -> int:
    parser = argparse.ArgumentParser(description="Compute and apply backend release version.")
    parser.add_argument(
        "--version-file",
        type=Path,
        default=_REPO_ROOT / "VERSION",
    )
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    repo_root = args.version_file.resolve().parent
    current_version = validate_semver(args.version_file.read_text(encoding="utf-8"))
    current_tag = f"v{current_version}"

    if not _tag_exists(current_tag, repo_root):
        # First release for an explicitly set VERSION (e.g., initial 1.1.0 baseline): tag without bumping.
        next_version = current_version
        bumped = False
    else:
        latest_tag = _latest_version_tag(repo_root)
        commits = _commits_since(latest_tag, repo_root)
        if not commits:
            next_version = current_version
            bumped = False
        else:
            level = detect_bump_level(commits)
            next_version = bump_semver(current_version, level)
            bumped = True
            if not args.dry_run:
                args.version_file.write_text(f"{next_version}\n", encoding="utf-8")

    next_tag = f"v{next_version}"
    _write_github_output(
        {
            "version": next_version,
            "tag": next_tag,
            "bumped": "true" if bumped else "false",
        }
    )
    print(f"version={next_version} tag={next_tag} bumped={bumped}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
