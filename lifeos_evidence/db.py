"""Shared SQLite authority for private local evidence domains.

All four local supporting evidence domains (sessions, dchat, git, calendar)
share one WAL-mode SQLite file at ``$LIFEOS_HOME/evidence.sqlite``.  Work,
company-time and reports remain plain-text files outside this database so the
mirror boundary (L-D009) stays physical and obvious.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import sqlite3
import stat
import zlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional
from zoneinfo import ZoneInfo


EVIDENCE_DB_NAME = "evidence.sqlite"
EVIDENCE_SCHEMA_VERSION = 1
TIMEZONE = ZoneInfo("Asia/Shanghai")
DIR_MODE = 0o700
FILE_MODE = 0o600

EXPECTED_TABLES = frozenset(
    (
        "scan_runs",
        "session_turns",
        "session_turns_fts",
        "session_checkpoints",
        "session_omissions",
        "dchat_conversations",
        "dchat_messages",
        "git_commits",
        "calendar_events",
        "calendar_rules",
    )
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS scan_runs (
    scan_id       TEXT PRIMARY KEY,
    domain        TEXT NOT NULL,
    source        TEXT NOT NULL,
    window_from   TEXT NOT NULL,
    window_to     TEXT NOT NULL,
    from_ms       INTEGER NOT NULL,
    to_ms         INTEGER NOT NULL,
    status        TEXT NOT NULL,
    captured_at   TEXT NOT NULL,
    summary_json  TEXT NOT NULL,
    warnings_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scan_runs_lookup
    ON scan_runs(domain, window_from, window_to, captured_at DESC);
CREATE INDEX IF NOT EXISTS idx_scan_runs_domain_time
    ON scan_runs(domain, captured_at DESC, scan_id DESC);

CREATE TABLE IF NOT EXISTS session_turns (
    slice_id              TEXT PRIMARY KEY,
    source                TEXT NOT NULL,
    conversation_id       TEXT NOT NULL,
    title                 TEXT,
    workspace             TEXT,
    started_ms            INTEGER NOT NULL,
    ended_ms              INTEGER NOT NULL,
    turn_completion       TEXT NOT NULL,
    content_completeness  TEXT NOT NULL,
    is_program_thread     INTEGER NOT NULL DEFAULT 0,
    adapter_version       TEXT,
    content_hash          TEXT NOT NULL,
    payload_zlib          BLOB NOT NULL,
    updated_at            TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_session_turns_window
    ON session_turns(ended_ms, started_ms);
CREATE INDEX IF NOT EXISTS idx_session_turns_source
    ON session_turns(source, conversation_id, started_ms);
CREATE INDEX IF NOT EXISTS idx_session_turns_started
    ON session_turns(started_ms DESC, slice_id ASC);

CREATE VIRTUAL TABLE IF NOT EXISTS session_turns_fts USING fts5(
    slice_id UNINDEXED,
    title,
    text,
    content='',
    tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS session_checkpoints (
    source          TEXT PRIMARY KEY,
    checkpoint_json TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS session_omissions (
    omission_id      TEXT PRIMARY KEY,
    source           TEXT NOT NULL,
    conversation_id  TEXT NOT NULL,
    native_unit_kind TEXT NOT NULL,
    native_unit_id   TEXT NOT NULL,
    at_ms            INTEGER NOT NULL,
    reason           TEXT NOT NULL,
    adapter_version  TEXT,
    created_at       TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_session_omissions_time
    ON session_omissions(at_ms DESC, omission_id ASC);

CREATE TABLE IF NOT EXISTS dchat_conversations (
    conversation_id TEXT PRIMARY KEY,
    type            TEXT NOT NULL,
    name            TEXT,
    meta_json       TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dchat_messages (
    message_id      TEXT PRIMARY KEY,
    conversation_id TEXT NOT NULL,
    occurred_at     TEXT NOT NULL,
    sender          TEXT,
    payload_zlib    BLOB NOT NULL,
    observed_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_dchat_messages_time
    ON dchat_messages(occurred_at, conversation_id);
CREATE INDEX IF NOT EXISTS idx_dchat_messages_conv
    ON dchat_messages(conversation_id, occurred_at);

CREATE TABLE IF NOT EXISTS git_commits (
    repo_key        TEXT NOT NULL,
    sha             TEXT NOT NULL,
    project_key     TEXT NOT NULL,
    committed_at    TEXT NOT NULL,
    commit_message  TEXT NOT NULL,
    truncated       INTEGER NOT NULL DEFAULT 0,
    captured_at     TEXT NOT NULL,
    PRIMARY KEY (repo_key, sha)
);
CREATE INDEX IF NOT EXISTS idx_git_commits_time
    ON git_commits(committed_at DESC);
CREATE INDEX IF NOT EXISTS idx_git_commits_project
    ON git_commits(project_key, committed_at DESC);

CREATE TABLE IF NOT EXISTS calendar_events (
    instance_id    TEXT PRIMARY KEY,
    event_id       TEXT NOT NULL,
    series_key     TEXT,
    summary        TEXT NOT NULL,
    dtstart        TEXT NOT NULL,
    dtend          TEXT NOT NULL,
    type           TEXT NOT NULL,
    attendees_json TEXT NOT NULL,
    updated_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_calendar_events_time
    ON calendar_events(dtstart, dtend);

CREATE TABLE IF NOT EXISTS calendar_rules (
    scope      TEXT NOT NULL,
    target_id  TEXT NOT NULL,
    rule       TEXT NOT NULL,
    project    TEXT,
    title      TEXT NOT NULL DEFAULT '',
    updated_at TEXT NOT NULL,
    PRIMARY KEY (scope, target_id)
);
"""


class EvidenceDBError(RuntimeError):
    """Raised when the unified evidence database cannot be read or initialized."""


def now_iso() -> str:
    return datetime.now(TIMEZONE).isoformat(timespec="microseconds")


def parse_epoch_ms(value: str) -> int:
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    parsed = datetime.fromisoformat(text)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=TIMEZONE)
    return int(parsed.astimezone(timezone.utc).timestamp() * 1000)


def compress_json(value: Any) -> bytes:
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return zlib.compress(raw, level=6)


def decompress_json(blob: bytes) -> Any:
    return json.loads(zlib.decompress(blob).decode("utf-8"))


def resolve_evidence_db_path(data_dir_or_db: os.PathLike[str] | str) -> Path:
    path = Path(data_dir_or_db).expanduser()
    if path.suffix in {".sqlite", ".sqlite3"}:
        return path
    return path / EVIDENCE_DB_NAME


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _chmod_private_files(db_path: Path) -> None:
    for candidate in (
        db_path,
        Path(f"{db_path}-wal"),
        Path(f"{db_path}-shm"),
    ):
        if candidate.exists():
            os.chmod(candidate, FILE_MODE)


def _row_to_scan_run(row: sqlite3.Row) -> Dict[str, Any]:
    return {
        "scan_id": row["scan_id"],
        "domain": row["domain"],
        "source": row["source"],
        "window": {"from": row["window_from"], "to": row["window_to"]},
        "from_ms": row["from_ms"],
        "to_ms": row["to_ms"],
        "status": row["status"],
        "captured_at": row["captured_at"],
        "summary": json.loads(row["summary_json"]),
        "warnings": json.loads(row["warnings_json"]),
    }


class EvidenceDB:
    """Own connection lifecycle, schema, locking and scan_runs for ``evidence.sqlite``."""

    def __init__(self, data_dir_or_db: os.PathLike[str] | str):
        self.path = resolve_evidence_db_path(data_dir_or_db)
        self.data_dir = self.path.parent
        self.lock_path = self.data_dir / ".state" / "locks" / "evidence.lock"

    def exists(self) -> bool:
        return self.path.is_file()

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        for directory in (self.data_dir, self.lock_path.parent.parent, self.lock_path.parent):
            directory.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
            os.chmod(directory, DIR_MODE)
        self.lock_path.touch(exist_ok=True, mode=FILE_MODE)
        os.chmod(self.lock_path, FILE_MODE)
        with self.lock_path.open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _open_write(self) -> sqlite3.Connection:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=15.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 15000")
        connection.execute("PRAGMA journal_mode = WAL")
        connection.execute("PRAGMA synchronous = NORMAL")
        connection.executescript(SCHEMA_SQL)
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version == 0:
            connection.execute(f"PRAGMA user_version = {EVIDENCE_SCHEMA_VERSION}")
        elif version != EVIDENCE_SCHEMA_VERSION:
            connection.close()
            raise EvidenceDBError(
                f"evidence.sqlite schema 版本不支持：{version}（期望 {EVIDENCE_SCHEMA_VERSION}）"
            )
        connection.commit()
        _chmod_private_files(self.path)
        return connection

    def ensure_initialized(self) -> Path:
        with self.locked():
            connection = self._open_write()
            connection.close()
            _chmod_private_files(self.path)
        return self.path

    @contextlib.contextmanager
    def connect_write(self) -> Iterator[sqlite3.Connection]:
        with self.locked():
            connection = self._open_write()
            try:
                yield connection
                connection.commit()
            except Exception:
                connection.rollback()
                raise
            finally:
                connection.close()
                _chmod_private_files(self.path)

    @contextlib.contextmanager
    def connect_read(self) -> Iterator[sqlite3.Connection]:
        if not self.exists():
            raise EvidenceDBError(f"evidence.sqlite 不存在：{self.path}")
        try:
            connection = sqlite3.connect(
                f"file:{self.path}?mode=ro",
                uri=True,
                timeout=15.0,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA busy_timeout = 15000")
            try:
                yield connection
            finally:
                connection.close()
        except sqlite3.DatabaseError as exc:
            raise EvidenceDBError(f"evidence.sqlite 不可读：{exc}") from exc

    # ---- scan_runs -------------------------------------------------------

    def record_scan_run(
        self,
        connection: sqlite3.Connection,
        *,
        scan_id: str,
        domain: str,
        source: str,
        window_from: str,
        window_to: str,
        status: str,
        captured_at: Optional[str] = None,
        summary: Optional[Mapping[str, Any]] = None,
        warnings: Optional[List[Any]] = None,
    ) -> Dict[str, Any]:
        ts = captured_at or now_iso()
        from_ms = parse_epoch_ms(window_from)
        to_ms = parse_epoch_ms(window_to)
        summary_dict = dict(summary or {})
        warning_list = list(warnings or [])
        connection.execute(
            """
            INSERT OR REPLACE INTO scan_runs(
                scan_id, domain, source, window_from, window_to,
                from_ms, to_ms, status, captured_at, summary_json, warnings_json
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                scan_id,
                domain,
                source,
                window_from,
                window_to,
                from_ms,
                to_ms,
                status,
                ts,
                json.dumps(summary_dict, ensure_ascii=False, sort_keys=True),
                json.dumps(warning_list, ensure_ascii=False),
            ),
        )
        return {
            "scan_id": scan_id,
            "domain": domain,
            "source": source,
            "window": {"from": window_from, "to": window_to},
            "from_ms": from_ms,
            "to_ms": to_ms,
            "status": status,
            "captured_at": ts,
            "summary": summary_dict,
            "warnings": warning_list,
        }

    def get_scan_run(
        self, scan_id: str, *, domain: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        if not self.exists():
            return None
        query = "SELECT * FROM scan_runs WHERE scan_id = ?"
        params: List[Any] = [scan_id]
        if domain:
            query += " AND domain = ?"
            params.append(domain)
        with self.connect_read() as connection:
            row = connection.execute(query, params).fetchone()
            return _row_to_scan_run(row) if row is not None else None

    def list_scan_runs(
        self,
        *,
        domain: str,
        window_from: Optional[str] = None,
        window_to: Optional[str] = None,
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        if not self.exists():
            return []
        query = "SELECT * FROM scan_runs WHERE domain = ?"
        params: List[Any] = [domain]
        if window_from is not None and window_to is not None:
            query += " AND from_ms = ? AND to_ms = ?"
            params.extend([parse_epoch_ms(window_from), parse_epoch_ms(window_to)])
        query += " ORDER BY captured_at DESC, scan_id DESC LIMIT ?"
        params.append(int(limit))
        with self.connect_read() as connection:
            return [_row_to_scan_run(row) for row in connection.execute(query, params)]

    def latest_scan_run(
        self,
        *,
        domain: str,
        window_from: str,
        window_to: str,
    ) -> Optional[Dict[str, Any]]:
        rows = self.list_scan_runs(
            domain=domain,
            window_from=window_from,
            window_to=window_to,
            limit=1,
        )
        return rows[0] if rows else None

    def covering_scan_run(
        self,
        *,
        domain: str,
        window_from: str,
        window_to: str,
    ) -> Optional[Dict[str, Any]]:
        if not self.exists():
            return None
        from_ms = parse_epoch_ms(window_from)
        to_ms = parse_epoch_ms(window_to)
        with self.connect_read() as connection:
            row = connection.execute(
                """
                SELECT * FROM scan_runs
                WHERE domain = ? AND from_ms <= ? AND to_ms >= ?
                ORDER BY captured_at DESC, scan_id DESC
                LIMIT 1
                """,
                (domain, from_ms, to_ms),
            ).fetchone()
            return _row_to_scan_run(row) if row is not None else None

    # ---- housekeeping ----------------------------------------------------

    def file_bytes(self) -> int:
        total = 0
        for candidate in (
            self.path,
            Path(f"{self.path}-wal"),
            Path(f"{self.path}-shm"),
        ):
            if candidate.is_file():
                total += candidate.stat().st_size
        return total

    def validate(self) -> List[Dict[str, str]]:
        findings: List[Dict[str, str]] = []
        if not self.exists():
            return findings
        if _mode(self.path) != FILE_MODE:
            findings.append({
                "scope": str(self.path),
                "problem": f"文件权限应为 {oct(FILE_MODE)}",
            })
        try:
            with self.connect_read() as connection:
                version = int(connection.execute("PRAGMA user_version").fetchone()[0])
                if version != EVIDENCE_SCHEMA_VERSION:
                    findings.append({
                        "scope": "schema",
                        "problem": f"user_version 应为 {EVIDENCE_SCHEMA_VERSION}，实际 {version}",
                    })
                integrity = [
                    str(row[0])
                    for row in connection.execute("PRAGMA integrity_check").fetchall()
                ]
                if integrity != ["ok"]:
                    findings.append({
                        "scope": "integrity",
                        "problem": "；".join(integrity[:5]),
                    })
                existing_tables = {
                    str(row[0])
                    for row in connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'"
                    ).fetchall()
                }
                missing = sorted(EXPECTED_TABLES - existing_tables)
                if missing:
                    findings.append({
                        "scope": "tables",
                        "problem": f"缺少表：{', '.join(missing)}",
                    })
        except (EvidenceDBError, sqlite3.DatabaseError) as exc:
            findings.append({"scope": "sqlite", "problem": str(exc)})
        return findings

    def compact(self) -> Dict[str, Any]:
        if not self.exists():
            return {"compacted": False, "bytes_before": 0, "bytes_after": 0}
        before = self.file_bytes()
        with self.locked():
            connection = self._open_write()
            try:
                connection.execute(
                    "INSERT INTO session_turns_fts(session_turns_fts) VALUES('optimize')"
                )
                connection.commit()
                connection.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                connection.execute("VACUUM")
                connection.commit()
            finally:
                connection.close()
                _chmod_private_files(self.path)
        after = self.file_bytes()
        return {"compacted": True, "bytes_before": before, "bytes_after": after}
