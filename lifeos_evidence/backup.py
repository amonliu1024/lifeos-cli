"""Verified local snapshots of ``evidence.sqlite``.

Sessions sources rotate away, so the database is the only copy of older
conversations.  Snapshots stay on this machine, like the database itself.
"""

from __future__ import annotations

import os
import re
import sqlite3
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from .db import DIR_MODE, FILE_MODE, TIMEZONE, EvidenceDB, EvidenceDBError


SNAPSHOT_NAME = re.compile(r"evidence-(\d{8}T\d{6})\.sqlite")
KEEP_LATEST = 2
COUNTED_TABLES = ("session_turns", "dchat_messages")


def _snapshots(directory: Path) -> List[Path]:
    if not directory.is_dir():
        return []
    return sorted(path for path in directory.iterdir() if SNAPSHOT_NAME.fullmatch(path.name))


def _taken_at(path: Path) -> datetime:
    match = SNAPSHOT_NAME.fullmatch(path.name)
    assert match is not None
    return datetime.strptime(match.group(1), "%Y%m%dT%H%M%S").replace(tzinfo=TIMEZONE)


def _counts(path: Path) -> Dict[str, int]:
    connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        return {
            table: int(connection.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
            for table in COUNTED_TABLES
        }
    finally:
        connection.close()


def _copy_verified(db: EvidenceDB, target: Path) -> None:
    os.close(os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY, FILE_MODE))
    connection = sqlite3.connect(target)
    try:
        with db.locked(), db.connect_read() as source:
            source.backup(connection)
        # 切回单文件模式：WAL 里没有剩余内容，恢复时只需这一个文件。
        mode = connection.execute("PRAGMA journal_mode = DELETE").fetchone()[0]
        if mode != "delete":
            raise EvidenceDBError(f"备份不能收成单个文件（journal_mode={mode}）")
        result = [str(row[0]) for row in connection.execute("PRAGMA integrity_check")]
    finally:
        connection.close()
    if result != ["ok"]:
        raise EvidenceDBError(f"备份未通过完整性检查：{'；'.join(result[:3])}")


def _removable(directory: Path) -> List[Path]:
    """Return snapshots outside the latest ones and the fullest ones.

    Keeping the fullest copy means a database that silently lost history cannot
    rotate the last good snapshot away.
    """

    snapshots = _snapshots(directory)
    counts: Dict[Path, Dict[str, int]] = {}
    for path in snapshots:
        try:
            counts[path] = _counts(path)
        except sqlite3.DatabaseError:
            continue
    keep = set(snapshots[-KEEP_LATEST:])
    for table in COUNTED_TABLES:
        if counts:
            keep.add(max(counts, key=lambda path: (counts[path][table], path.name)))
    return [path for path in counts if path not in keep]


def create_backup(
    data_dir: Path, directory: Path, *, if_older_days: Optional[int] = None
) -> Dict[str, Any]:
    """Snapshot the evidence database, verify it, then rotate older snapshots."""

    db = EvidenceDB(data_dir)
    if not db.exists():
        raise EvidenceDBError(f"evidence.sqlite 不存在：{db.path}")
    now = datetime.now(TIMEZONE)
    existing = _snapshots(directory)
    if if_older_days is not None and existing:
        latest = existing[-1]
        if now - _taken_at(latest) < timedelta(days=if_older_days):
            return {"created": False, "path": str(latest), "removed": [], "fewer_than": None}

    directory.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    target = directory / f"evidence-{now:%Y%m%dT%H%M%S}.sqlite"
    partial = target.with_suffix(".partial")
    try:
        _copy_verified(db, partial)
        os.replace(partial, target)
    except (OSError, sqlite3.DatabaseError) as exc:
        raise EvidenceDBError(f"备份没有完成，原有备份未动：{exc}") from exc
    finally:
        for suffix in ("", "-wal", "-shm", "-journal"):
            Path(f"{partial}{suffix}").unlink(missing_ok=True)

    counts = _counts(target)
    fuller = next(
        (
            path
            for path in reversed(_snapshots(directory))
            if path != target and _is_fuller(path, counts)
        ),
        None,
    )
    removed = _removable(directory)
    for path in removed:
        path.unlink()
    return {
        "created": True,
        "path": str(target),
        "bytes": target.stat().st_size,
        **counts,
        "removed": [str(path) for path in removed],
        "fewer_than": str(fuller) if fuller else None,
    }


def _is_fuller(path: Path, counts: Dict[str, int]) -> bool:
    try:
        other = _counts(path)
    except sqlite3.DatabaseError:
        return False
    return any(other[table] > counts[table] for table in COUNTED_TABLES)


__all__ = ["create_backup"]
