"""Read-only view of everyone's commits, taken from freshly fetched checkouts.

Colleagues' commits are not archived: the repositories already hold them, so a
progress check reads them live and says how current each repository is.
"""

from __future__ import annotations

import os
import signal
import subprocess
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from .core import (
    GIT_TIMEOUT_SECONDS,
    MAX_ERROR_CHARS,
    TIMEZONE,
    GitCommandError,
    GitEvidenceError,
    GitWindow,
    Repository,
    read_commits,
    read_head,
    run_git,
    verify_repository_root,
)


FETCH_TIMEOUT_SECONDS = 60
FETCH_WORKERS = 4


def _fetch(root: Path) -> None:
    """Update remote-tracking refs without ever waiting for a password prompt."""

    process = subprocess.Popen(
        ["git", "-C", str(root), "fetch", "--quiet"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        start_new_session=True,
    )
    try:
        _stdout, stderr = process.communicate(timeout=FETCH_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        os.killpg(process.pid, signal.SIGKILL)
        process.communicate()
        raise GitEvidenceError(f"拉取超时（{FETCH_TIMEOUT_SECONDS} 秒）") from exc
    if process.returncode != 0:
        raise GitCommandError(["fetch"], process.returncode, stderr)


def _fetch_record(root: Path) -> Path:
    return root / run_git(root, ["rev-parse", "--git-path", "FETCH_HEAD"]).strip()


def _last_fetched_at(record: Path) -> Optional[str]:
    """Git empties FETCH_HEAD when a fetch fails, so an empty one dates nothing."""

    try:
        status = record.stat()
    except FileNotFoundError:
        return None
    if not status.st_size:
        return None
    return datetime.fromtimestamp(status.st_mtime, TIMEZONE).isoformat(timespec="seconds")


def _fetch_keeping_record(root: Path, record: Path) -> None:
    """Fetch, putting the previous FETCH_HEAD back on failure so its date survives."""

    previous = (record.read_bytes(), record.stat()) if record.exists() else None
    try:
        _fetch(root)
    except GitEvidenceError:
        if previous:
            content, status = previous
            record.write_bytes(content)
            os.utime(record, ns=(status.st_atime_ns, status.st_mtime_ns))
        raise


def _read_repository(repository: Repository, window: GitWindow, fetch: bool) -> Dict[str, Any]:
    root = Path(repository.root)
    row: Dict[str, Any] = {
        "repo_key": repository.key,
        "root": repository.root,
        "project_key": repository.project_key,
        "freshness": "unreadable",
        "updated_to": None,
        "error": None,
        "commits": [],
    }
    try:
        verify_repository_root(root)
        record = _fetch_record(root)
        row["updated_to"] = _last_fetched_at(record)
        if not run_git(root, ["remote"]).strip():
            row["freshness"] = "local_only"
        elif not fetch:
            row["freshness"] = "not_fetched"
        else:
            try:
                _fetch_keeping_record(root, record)
                row["freshness"] = "fetched"
                row["updated_to"] = datetime.now(TIMEZONE).isoformat(timespec="seconds")
            except GitEvidenceError as exc:
                row["freshness"] = "fetch_failed"
                row["error"] = str(exc)[:MAX_ERROR_CHARS]
        refs = ["--branches", "--remotes"]
        if read_head(root) is not None:
            refs.insert(0, "HEAD")
        row["commits"] = read_commits(root, window, refs)
    except (GitEvidenceError, OSError) as exc:
        row["freshness"] = "unreadable"
        row["error"] = str(exc)[:MAX_ERROR_CHARS]
    return row


def _merged_commits(rows: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """One row per commit; two checkouts of one remote share the same history."""

    commits: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        for commit in row["commits"]:
            merged = commits.setdefault(commit["sha"], {**commit, "repositories": []})
            merged["repositories"].append(row["repo_key"])
    return sorted(commits.values(), key=lambda item: (item["committed_at"], item["sha"]))


def _authors(commits: Sequence[Dict[str, Any]]) -> List[Dict[str, Any]]:
    authors: Dict[str, Dict[str, Any]] = {}
    for commit in commits:
        item = authors.setdefault(commit["author_email"].casefold(), {
            "author": commit["author"],
            "author_email": commit["author_email"],
            "commits": 0,
            "repositories": set(),
        })
        item["commits"] += 1
        item["repositories"].update(commit["repositories"])
        item["last_committed_at"] = commit["committed_at"]
    return [
        {**item, "repositories": sorted(item["repositories"])}
        for item in sorted(authors.values(), key=lambda value: (-value["commits"], value["author"]))
    ]


def read_activity(
    repositories: Sequence[Repository], window: GitWindow, *, fetch: bool = True
) -> Dict[str, Any]:
    with ThreadPoolExecutor(max_workers=FETCH_WORKERS) as pool:
        rows = list(pool.map(lambda item: _read_repository(item, window, fetch), repositories))
    problems = [row for row in rows if row["freshness"] in {"fetch_failed", "unreadable"}]
    commits = _merged_commits(rows)
    return {
        "schema_version": 1,
        "complete": not problems,
        "window": window.to_dict(),
        "repositories": [
            {**{key: value for key, value in row.items() if key != "commits"},
             "commits": len(row["commits"])}
            for row in rows
        ],
        "authors": _authors(commits),
        "commits": commits,
        "summary": {
            "repos_total": len(rows),
            "repos_failed": len(problems),
            "commits": len(commits),
        },
    }


__all__ = ["read_activity"]
