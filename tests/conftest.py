"""Fixtures shared by the sandbox tests."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args],
        cwd=repo, check=True, capture_output=True, text=True,
    ).stdout.strip()  # fmt: skip


@pytest.fixture
def repo(tmp_path: Path) -> tuple[str, str]:
    """A repository whose one check fails. Returns its URL and head commit."""
    root = tmp_path / "origin"
    root.mkdir()
    _git(root, "init", "-q")
    (root / "check.sh").write_text("echo checking\nexit 1\n")
    _git(root, "add", ".")
    _git(root, "commit", "-qm", "a failing check")
    return f"file://{root}", _git(root, "rev-parse", "HEAD")
