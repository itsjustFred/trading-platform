#!/usr/bin/env python3
"""List, and on request remove, git worktrees whose work is finished.

Agent worktrees are rarely removed, and up to 90 of them with copied market data have
filled the disk that the live daemon shares::

    python scripts/agents/prune_worktrees.py            # report only
    python scripts/agents/prune_worktrees.py --apply    # remove what the report calls done

A worktree is done only when *all* of these hold; everything else is kept, with the reason:

- it is neither the main checkout nor locked;
- its commit is on ``origin/main``, or is the exact head of a merged pull request (a
  squash-merged branch never becomes an ancestor of main);
- it has no modified, staged or untracked file;
- it has no ignored file other than caches and installed dependencies, because
  ``git worktree remove`` deletes ignored files such as results under ``data/``;
- no process works in it, and its last commit or checkout is ``--idle-hours`` old (default 24).

Removal goes through ``git worktree remove`` without ``--force``, so git checks again.
Branches are left alone. Anything that cannot be determined counts as a reason to keep.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

#: Ignored paths that a checkout can rebuild; a worktree holding any other one is kept.
REBUILDABLE = frozenset(
    {
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".venv",
        "__pycache__",
        "node_modules",
    }
)
_TIMEOUT = 120


class Unknown(Exception):
    """A question about a worktree that got no reliable answer."""


@dataclass(frozen=True)
class Worktree:
    path: Path
    head: str
    locked: bool


def _run(args: list[str], cwd: Path) -> str:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    try:
        result = subprocess.run(
            args, cwd=cwd, env=env, capture_output=True, text=True, timeout=_TIMEOUT, check=True
        )
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or "").strip().splitlines()
        raise Unknown(f"`{' '.join(args[:3])}` failed: {detail[-1] if detail else exc}") from exc
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise Unknown(f"`{' '.join(args[:3])}` failed: {exc}") from exc
    return result.stdout


def linked_worktrees(repo: Path) -> list[Worktree]:
    """Every worktree of the repo except the main checkout, which git lists first."""
    found = []
    for block in _run(["git", "worktree", "list", "--porcelain", "-z"], repo).split("\0\0"):
        fields = dict(line.partition(" ")[::2] for line in block.split("\0") if line)
        if "worktree" in fields:
            found.append(
                Worktree(Path(fields["worktree"]), fields.get("HEAD", ""), "locked" in fields)
            )
    return found[1:]


def _merged(tree: Worktree) -> bool:
    ancestors = subprocess.run(
        ["git", "merge-base", "--is-ancestor", tree.head, "origin/main"],
        cwd=tree.path,
        capture_output=True,
        timeout=_TIMEOUT,
        check=False,
    )
    if ancestors.returncode == 0:
        return True
    if ancestors.returncode != 1:
        raise Unknown("cannot compare its commit with origin/main")
    try:
        pulls = json.loads(
            _run(["gh", "api", f"repos/{{owner}}/{{repo}}/commits/{tree.head}/pulls"], tree.path)
        )
    except Unknown as exc:
        if "No commit found" in str(exc):
            return False  # never pushed
        raise
    return any(pull["merged_at"] and pull["head"]["sha"] == tree.head for pull in pulls)


def _local_files(tree: Worktree) -> str | None:
    """Why removing the tree would lose a file, or ``None``."""
    status = _run(
        [
            "git", "--no-optional-locks", "status", "--porcelain", "-z", "--no-renames",
            # `matching` names each ignored path; the default folds a directory that
            # holds only a cache into its parent, which then looks like lost work.
            "--ignored=matching",
        ],
        tree.path,
    )
    ignored = []
    for entry in status.split("\0"):
        if not entry:
            continue
        code, path = entry[:2], entry[3:]
        if code != "!!":
            return f"has uncommitted work ({path})"
        if not REBUILDABLE.intersection(Path(path).parts):
            ignored.append(path)
    if ignored:
        return f"has ignored files git cannot restore ({', '.join(sorted(ignored)[:3])})"
    return None


def _busy_directories() -> set[Path]:
    """The working directory of every process of this user."""
    busy = set()
    proc = Path("/proc")
    if not proc.is_dir():
        raise Unknown("cannot see running processes without /proc")
    for entry in proc.iterdir():
        if entry.name.isdigit():
            try:
                busy.add((entry / "cwd").resolve(strict=True))
            except OSError:  # another user's process, or one that just ended
                continue
    return busy


def _idle_hours(tree: Worktree, now: float) -> float:
    """Hours since the last commit or checkout in the tree.

    The index does not count: any `git status`, such as the T3 server's, rewrites it.
    """
    git_dir = Path(_run(["git", "rev-parse", "--absolute-git-dir"], tree.path).strip())
    touched = [
        (git_dir / name).stat().st_mtime
        for name in ("HEAD", "logs/HEAD")
        if (git_dir / name).exists()
    ]
    if not touched:
        raise Unknown("cannot tell when it was last used")
    return (now - max(touched)) / 3600


def reason_to_keep(
    tree: Worktree, *, idle_hours: float, busy: set[Path], now: float
) -> str | None:
    """Why ``tree`` must stay, or ``None`` when it is done."""
    if tree.locked:
        return "is locked"
    if not tree.path.is_dir():
        return "has no directory any more (`git worktree prune` drops the entry)"
    try:
        root = tree.path.resolve()
        if any(directory.is_relative_to(root) for directory in busy):
            return "a process works in it"
        idle = _idle_hours(tree, now)
        if idle < idle_hours:
            return f"last commit or checkout {idle:.0f} h ago"
        lost = _local_files(tree)
        if lost is not None:
            return lost
        if not _merged(tree):
            return "its commit is not merged"
    except Unknown as exc:
        return str(exc)
    return None


def _size_mb(path: Path) -> int:
    total = 0
    for directory, _, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(directory, name)).st_blocks * 512
            except OSError:
                continue
    return total // 1_000_000


def _remove(tree: Worktree, repo: Path, idle_hours: float) -> tuple[str | None, bool]:
    """Remove the tree; else why it stays, and whether that is an error."""
    try:
        # Asked again: work may have started since `main` looked at all worktrees.
        keep = reason_to_keep(
            tree, idle_hours=idle_hours, busy=_busy_directories(), now=time.time()
        )
        if keep is None:
            _run(["git", "worktree", "remove", str(tree.path)], repo)
    except Unknown as exc:
        return str(exc), True
    return keep, False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    parser.add_argument("--apply", action="store_true", help="remove the finished worktrees")
    parser.add_argument("--idle-hours", type=float, default=24.0, help="default: 24")
    args = parser.parse_args(argv)
    if not args.idle_hours >= 0:
        parser.error("--idle-hours must be at least 0")

    repo = Path.cwd()
    failed = False
    try:
        _run(["git", "fetch", "--quiet", "origin", "main"], repo)
        trees = linked_worktrees(repo)
        busy = _busy_directories()
    except Unknown as exc:
        print(f"nothing checked: {exc}", file=sys.stderr)
        return 1
    done_mb = 0
    for tree in trees:
        keep = reason_to_keep(tree, idle_hours=args.idle_hours, busy=busy, now=time.time())
        size = 0
        if keep is None:
            size = _size_mb(tree.path)
            if args.apply:
                keep, error = _remove(tree, repo, args.idle_hours)
                failed = failed or error
        if keep is not None:
            print(f"keep    {tree.path}: {keep}")
            continue
        done_mb += size
        print(f"{'removed' if args.apply else 'done   '} {tree.path}: {size} MB")
    print(f"{done_mb} MB {'freed' if args.apply else 'would be freed; --apply removes them'}")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
