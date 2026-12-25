"""What a local git clone says about the candidates of a verdict (research R4). For the reader only:
no score uses it.

Read-only: plumbing commands that write nothing, with a commit id that is checked to be one, and
without a shell. It never fetches.
"""

import os
import re
import subprocess
from pathlib import Path
from typing import Any

from app.redact import redact

TIMEOUT_S = 5
_COMMIT = re.compile(r"[0-9a-f]{7,40}")


class GitError(RuntimeError):
    """The folder is not a git clone that can be read."""


def add_commits(candidates: list[dict[str, Any]], repo: Path) -> None:
    """Gives each candidate `commits`: those of its version (the app's repository) and revision
    (the gitops one) that this clone has."""
    if _git(repo, "rev-parse", "--git-dir") is None:
        raise GitError(f"{repo}: not a git repository")
    known: dict[str, dict[str, Any] | None] = {}
    for candidate in candidates:
        candidate["commits"] = []
        for name in ("version", "revision"):
            value = candidate[name]
            if not _COMMIT.fullmatch(value):
                continue
            if value not in known:
                known[value] = _commit(repo, value)
            if known[value] is not None:
                candidate["commits"].append({"matched": name, **known[value]})


def _commit(repo: Path, name: str) -> dict[str, Any] | None:
    commit = _git(repo, "rev-parse", "--verify", "--quiet", f"{name}^{{commit}}")
    if commit is None:
        return None
    commit = commit.strip()
    subject = _git(repo, "log", "-1", "--no-show-signature", "--format=%s", commit)
    # A merge is compared with the branch it went into. -z: one NUL after each name.
    files = _git(
        repo,
        *("diff-tree", "-r", "-z", "--root", "-m", "--first-parent", "--no-commit-id"),
        *("--name-only", "--no-renames", commit),
    )
    if subject is None or files is None:
        return None
    return {
        "commit": commit,
        "subject": redact(subject.strip()),
        "changed_files": files.count("\0"),
    }


def _git(repo: Path, *args: str) -> str | None:
    """The command's output, or None if it failed."""
    # GIT_DIR and its like would point git at another repository than the one asked for.
    env = {name: value for name, value in os.environ.items() if not name.startswith("GIT_")}
    env |= {"GIT_OPTIONAL_LOCKS": "0", "GIT_NO_LAZY_FETCH": "1", "GIT_TERMINAL_PROMPT": "0"}
    try:
        done = subprocess.run(  # noqa: S603
            ["git", "-C", str(repo), "--no-pager", *args],  # noqa: S607
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=TIMEOUT_S,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise GitError(f"git cannot be used: {type(exc).__name__}") from exc
    return done.stdout.decode(errors="replace") if done.returncode == 0 else None
