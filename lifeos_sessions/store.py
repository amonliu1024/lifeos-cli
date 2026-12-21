"""Sessions storage backed by unified ``evidence.sqlite`` and contentless FTS."""

from __future__ import annotations

import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from lifeos_evidence import (
    EvidenceDB,
    EvidenceDBError,
    compress_json,
    decompress_json,
    now_iso,
)

from .core import (
    AdapterResult,
    ConversationSlice,
    SessionError,
    TimeWindow,
    TurnOmission,
    canonical_revision,
    parse_iso_datetime,
)
from .semantics import is_program_thread


UTC = timezone.utc
CJK_RE = re.compile(r"([\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff])")
FTS_USER_HEAD = 1_200
FTS_USER_TAIL = 300
FTS_REPLY_CHARS = 600


class StoreError(SessionError):
    """Raised when the sessions store cannot safely read or write data."""


class SessionNotFound(StoreError):
    """Raised when a requested slice does not exist."""


def _epoch(value: str) -> int:
    return int(parse_iso_datetime(value).timestamp() * 1000)


def _iso_from_ms(value: int) -> str:
    return datetime.fromtimestamp(value / 1000.0, tz=UTC).isoformat().replace("+00:00", "Z")


def _fts_normalize(text: str) -> str:
    """Space-separate CJK characters so unicode61 matches arbitrary Chinese substrings."""

    return CJK_RE.sub(r" \1 ", text or "")


def _fts_match_query(raw: str) -> str:
    parts: List[str] = []
    for token in str(raw or "").strip().split():
        norm = " ".join(_fts_normalize(token).split())
        if not norm:
            continue
        escaped = norm.replace('"', '""')
        parts.append(f'"{escaped}"')
    return " AND ".join(parts)


def _clip_text(text: str, head: int, tail: int = 0) -> str:
    if len(text) <= head + tail:
        return text
    return (text[:head] + " " + text[-tail:]) if tail else text[:head]


def compact_slice_payload(payload: Mapping[str, Any]) -> Dict[str, Any]:
    """Strip system-injected block prose and dead evidence_records before storage."""

    compact = dict(payload)
    blocks = compact.get("blocks")
    dropped = 0
    if isinstance(blocks, list):
        kept: List[Any] = []
        for block in blocks:
            if isinstance(block, Mapping) and block.get("origin") == "system_injected":
                dropped += 1
                continue
            kept.append(block)
        compact["blocks"] = kept
    source_meta = dict(compact.get("source_meta") or {})
    source_meta.pop("evidence_records", None)
    if dropped:
        source_meta["system_injected_dropped"] = int(source_meta.get("system_injected_dropped") or 0) + dropped
    compact["source_meta"] = source_meta
    return compact


def fts_fields_from_payload(payload: Mapping[str, Any]) -> Tuple[str, str]:
    """Extract bounded (title, text) for contentless unicode61 FTS."""

    conversation = payload.get("conversation")
    title = str(conversation.get("title") or "") if isinstance(conversation, Mapping) else ""
    parts: List[str] = []
    replies: List[str] = []
    for block in payload.get("blocks") or ():
        if not isinstance(block, Mapping):
            continue
        if block.get("context") or block.get("origin") == "system_injected":
            continue
        text = str(block.get("text") or "").strip()
        if not text:
            continue
        if block.get("author_role") == "self":
            parts.append(_clip_text(text, FTS_USER_HEAD, FTS_USER_TAIL))
        else:
            replies.append(text)
    if replies:
        parts.append(_clip_text(replies[-1], FTS_REPLY_CHARS))
    for delegation in payload.get("delegations") or ():
        if not isinstance(delegation, Mapping):
            continue
        for key in ("task", "result"):
            val = str(delegation.get(key) or "").strip()
            if val:
                parts.append(_clip_text(val, FTS_REPLY_CHARS))
    workspace = str(payload.get("workspace") or "").strip()
    if workspace:
        parts.append(workspace)
    return _fts_normalize(title), _fts_normalize("\n".join(parts))


def _adapter_version(payload: Mapping[str, Any]) -> Optional[str]:
    adapter = payload.get("adapter")
    if isinstance(adapter, Mapping) and adapter.get("version"):
        return str(adapter["version"])
    return None


class SessionsStore:
    """Own session turns, contentless FTS, checkpoints, omissions and scan runs in ``evidence.sqlite``."""

    def __init__(
        self,
        data_dir_or_db: os.PathLike[str] | str,
        *,
        create: bool = False,
        staging: bool = False,
    ):
        del staging
        self.root = Path(data_dir_or_db).expanduser()
        self.db = EvidenceDB(self.root)
        if create:
            self.ensure_initialized()

    def ensure_initialized(self) -> None:
        try:
            self.db.ensure_initialized()
        except EvidenceDBError as exc:
            raise StoreError(str(exc)) from exc

    def finalize_staging(self) -> None:
        return

    @staticmethod
    def _normalise_results(
        results: Mapping[str, AdapterResult] | Sequence[AdapterResult],
    ) -> List[AdapterResult]:
        values = list(results.values()) if isinstance(results, Mapping) else list(results)
        out: List[AdapterResult] = []
        for item in values:
            if isinstance(item, AdapterResult):
                out.append(item)
            elif isinstance(item, Mapping):
                out.append(AdapterResult(**item))
            else:
                raise StoreError("scan result must be AdapterResult")
        return out

    @staticmethod
    def _upsert_turn(
        conn: sqlite3.Connection,
        payload: Mapping[str, Any],
        *,
        updated_at: str,
    ) -> str:
        """Upsert one compacted slice payload and synchronize contentless FTS.

        Returns one of ``'created'``, ``'revised'``, or ``'unchanged'``.
        """

        compact = compact_slice_payload(payload)
        slice_id = str(compact["slice_id"])
        content_hash = str(compact.get("revision") or canonical_revision(compact))
        compact["revision"] = content_hash
        source = str(compact["source"])
        conversation = compact.get("conversation") if isinstance(compact.get("conversation"), Mapping) else {}
        conversation_id = str(conversation.get("id") or "")
        title = str(conversation.get("title")) if conversation.get("title") is not None else None
        workspace = str(compact["workspace"]) if compact.get("workspace") is not None else None
        started_ms = _epoch(str(compact["started_at"]))
        ended_ms = _epoch(str(compact["ended_at"]))
        turn_completion = str(compact.get("turn_completion") or "completed")
        completeness = str(compact.get("content_completeness") or "complete")
        program_flag = 1 if is_program_thread(compact) else 0
        adapter_ver = _adapter_version(compact)
        blob = compress_json(compact)

        existing = conn.execute(
            "SELECT rowid, content_hash, payload_zlib FROM session_turns WHERE slice_id = ?",
            (slice_id,),
        ).fetchone()
        if existing is not None:
            if existing["content_hash"] == content_hash:
                return "unchanged"
            old_rowid = int(existing["rowid"])
            old_payload = decompress_json(existing["payload_zlib"])
            old_title, old_text = fts_fields_from_payload(old_payload)
            conn.execute(
                "INSERT INTO session_turns_fts(session_turns_fts, rowid, slice_id, title, text) "
                "VALUES('delete', ?, ?, ?, ?)",
                (old_rowid, slice_id, old_title, old_text),
            )
            conn.execute(
                """
                UPDATE session_turns SET
                    source = ?, conversation_id = ?, title = ?, workspace = ?,
                    started_ms = ?, ended_ms = ?, turn_completion = ?,
                    content_completeness = ?, is_program_thread = ?,
                    adapter_version = ?, content_hash = ?, payload_zlib = ?,
                    updated_at = ?
                WHERE slice_id = ?
                """,
                (
                    source, conversation_id, title, workspace,
                    started_ms, ended_ms, turn_completion,
                    completeness, program_flag,
                    adapter_ver, content_hash, blob,
                    updated_at, slice_id,
                ),
            )
            new_title, new_text = fts_fields_from_payload(compact)
            conn.execute(
                "INSERT INTO session_turns_fts(rowid, slice_id, title, text) VALUES (?, ?, ?, ?)",
                (old_rowid, slice_id, new_title, new_text),
            )
            return "revised"

        cursor = conn.execute(
            """
            INSERT INTO session_turns(
                slice_id, source, conversation_id, title, workspace,
                started_ms, ended_ms, turn_completion, content_completeness,
                is_program_thread, adapter_version, content_hash,
                payload_zlib, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                slice_id, source, conversation_id, title, workspace,
                started_ms, ended_ms, turn_completion, completeness,
                program_flag, adapter_ver, content_hash, blob, updated_at,
            ),
        )
        new_rowid = int(cursor.lastrowid)
        new_title, new_text = fts_fields_from_payload(compact)
        conn.execute(
            "INSERT INTO session_turns_fts(rowid, slice_id, title, text) VALUES (?, ?, ?, ?)",
            (new_rowid, slice_id, new_title, new_text),
        )
        return "created"

    def commit_scan(
        self,
        scan_id: str,
        results: Mapping[str, AdapterResult] | Sequence[AdapterResult],
        window: Optional[TimeWindow] = None,
        status: str = "complete",
    ) -> Dict[str, Any]:
        normalised = self._normalise_results(results)
        created_at = now_iso()
        if window is None:
            moments: List[int] = []
            for res in normalised:
                for item in res.slices:
                    finalized = item.finalize()
                    moments.extend([_epoch(finalized.started_at), _epoch(finalized.ended_at)])
                for om in res.omissions:
                    moments.append(_epoch(om.finalize().at))
            if moments:
                lo, hi = min(moments), max(moments)
                window = TimeWindow.from_values(_iso_from_ms(lo), _iso_from_ms(hi + 1000))
            else:
                now_ms = int(datetime.now(UTC).timestamp() * 1000)
                window = TimeWindow.from_values(_iso_from_ms(now_ms), _iso_from_ms(now_ms + 1000))

        source_entries: List[Dict[str, Any]] = []
        warnings_all: List[Any] = []
        try:
            with self.db.connect_write() as conn:
                for result in normalised:
                    counts = {
                        "candidate_count": len(result.slices),
                        "duplicate_candidates": 0,
                        "created": 0,
                        "revised": 0,
                        "reused": 0,
                        "omissions": 0,
                        "reused_omissions": 0,
                        "matched": 0,
                    }
                    deduped_slices: Dict[str, ConversationSlice] = {}
                    for raw_slice in result.slices:
                        finalized = raw_slice.finalize()
                        sid = str(finalized.slice_id)
                        existing_candidate = deduped_slices.get(sid)
                        if existing_candidate is not None:
                            if existing_candidate.revision != finalized.revision:
                                raise StoreError(
                                    f"source {result.source} produced conflicting candidates for {sid}"
                                )
                            counts["duplicate_candidates"] += 1
                            continue
                        deduped_slices[sid] = finalized
                    for finalized in deduped_slices.values():
                        outcome = self._upsert_turn(conn, finalized.to_dict(), updated_at=created_at)
                        if outcome == "created":
                            counts["created"] += 1
                        elif outcome == "revised":
                            counts["revised"] += 1
                        else:
                            counts["reused"] += 1

                    seen_reused: set[str] = set()
                    for slice_id in result.reused_slice_ids:
                        if slice_id in seen_reused:
                            continue
                        seen_reused.add(slice_id)
                        row = conn.execute(
                            "SELECT source FROM session_turns WHERE slice_id = ?",
                            (slice_id,),
                        ).fetchone()
                        if row is None:
                            raise StoreError(f"checkpoint reused slice is missing: {slice_id}")
                        if row["source"] != result.source:
                            raise StoreError(f"checkpoint reused slice source mismatch: {slice_id}")
                        counts["reused"] += 1

                    for raw_omission in result.omissions:
                        om = raw_omission.finalize()
                        conn.execute(
                            """
                            INSERT OR REPLACE INTO session_omissions(
                                omission_id, source, conversation_id, native_unit_kind,
                                native_unit_id, at_ms, reason, adapter_version, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                om.omission_id,
                                om.source,
                                om.conversation_id,
                                om.native_unit.get("kind") if isinstance(om.native_unit, Mapping) else "",
                                om.native_unit.get("id") if isinstance(om.native_unit, Mapping) else "",
                                _epoch(om.at),
                                om.reason,
                                str((om.adapter or {}).get("version") or "") or None,
                                created_at,
                            ),
                        )
                        counts["omissions"] += 1

                    seen_reused_om: set[str] = set()
                    for omission_id in result.reused_omission_ids:
                        if omission_id in seen_reused_om:
                            continue
                        seen_reused_om.add(omission_id)
                        row = conn.execute(
                            "SELECT source FROM session_omissions WHERE omission_id = ?",
                            (omission_id,),
                        ).fetchone()
                        if row is None:
                            raise StoreError(f"checkpoint reused omission is missing: {omission_id}")
                        if row["source"] != result.source:
                            raise StoreError(f"checkpoint reused omission source mismatch: {omission_id}")
                        counts["reused_omissions"] += 1

                    counts["matched"] = len(deduped_slices) + len(seen_reused)
                    if result.status != "failed" and result.checkpoint is not None:
                        conn.execute(
                            """
                            INSERT INTO session_checkpoints(source, checkpoint_json, updated_at)
                            VALUES (?, ?, ?)
                            ON CONFLICT(source) DO UPDATE SET
                                checkpoint_json = excluded.checkpoint_json,
                                updated_at = excluded.updated_at
                            """,
                            (
                                result.source,
                                json.dumps(result.checkpoint, ensure_ascii=False, sort_keys=True),
                                created_at,
                            ),
                        )

                    src_summary = {
                        "source": result.source,
                        "status": result.status,
                        "stats": {**dict(result.stats), **counts},
                        "warnings": list(result.warnings),
                    }
                    if result.error:
                        src_summary["error"] = result.error
                    source_entries.append(src_summary)
                    for warning in result.warnings:
                        warnings_all.append({"source": result.source, "warning": warning})

                source_label = ",".join(item["source"] for item in source_entries) or "all"
                self.db.record_scan_run(
                    conn,
                    scan_id=scan_id,
                    domain="sessions",
                    source=source_label,
                    window_from=window.from_iso,
                    window_to=window.to_iso,
                    status=status,
                    captured_at=created_at,
                    summary={"sources": source_entries},
                    warnings=warnings_all,
                )
        except EvidenceDBError as exc:
            raise StoreError(str(exc)) from exc

        return {
            "scan_id": scan_id,
            "window": window.to_dict(),
            "status": status,
            "created_at": created_at,
            "sources": source_entries,
            "manifest_valid": True,
        }

    def load_checkpoint(self, source: str) -> Optional[Dict[str, Any]]:
        if not self.db.exists():
            return None
        try:
            with self.db.connect_read() as conn:
                row = conn.execute(
                    "SELECT checkpoint_json FROM session_checkpoints WHERE source = ?",
                    (source,),
                ).fetchone()
                return json.loads(row["checkpoint_json"]) if row is not None else None
        except (EvidenceDBError, json.JSONDecodeError) as exc:
            raise StoreError(str(exc)) from exc

    def list_scans(
        self,
        *,
        window: Optional[TimeWindow] = None,
        status: Optional[str] = None,
        limit: int = 20,
    ) -> List[Dict[str, Any]]:
        if not self.db.exists():
            return []
        try:
            runs = self.db.list_scan_runs(
                domain="sessions",
                window_from=window.from_iso if window else None,
                window_to=window.to_iso if window else None,
                limit=max(limit * 4, 200) if status else limit,
            )
        except EvidenceDBError as exc:
            raise StoreError(str(exc)) from exc
        result: List[Dict[str, Any]] = []
        for run in runs:
            if status and run["status"] != status:
                continue
            result.append({
                "scan_id": run["scan_id"],
                "window": run["window"],
                "status": run["status"],
                "created_at": run["captured_at"],
                "sources": list((run.get("summary") or {}).get("sources") or []),
                "manifest_valid": True,
            })
            if len(result) >= limit:
                break
        return result

    def current_slice_identities(self, *, full: bool = False) -> List[Dict[str, Any]]:
        del full
        if not self.db.exists():
            return []
        try:
            with self.db.connect_read() as conn:
                rows = conn.execute(
                    """
                    SELECT slice_id, source, conversation_id, started_ms, ended_ms, content_hash
                    FROM session_turns
                    ORDER BY started_ms ASC, slice_id ASC
                    """
                ).fetchall()
        except EvidenceDBError as exc:
            raise StoreError(str(exc)) from exc
        return [
            {
                "slice_id": row["slice_id"],
                "revision": row["content_hash"],
                "source": row["source"],
                "conversation_id": row["conversation_id"],
                "started_ms": int(row["started_ms"]),
                "ended_ms": int(row["ended_ms"]),
            }
            for row in rows
        ]

    def carry_forward_from(
        self,
        active: "SessionsStore",
        scan_id: str,
        source: str,
        rows: Sequence[Mapping[str, Any]],
        omissions: Sequence[TurnOmission],
        *,
        window: TimeWindow,
    ) -> None:
        created_at = now_iso()
        slice_ids = [str(row["slice_id"]) for row in rows]
        payloads: List[Dict[str, Any]] = []
        if slice_ids and active.db.exists():
            with active.db.connect_read() as src_conn:
                for start in range(0, len(slice_ids), 200):
                    batch = slice_ids[start : start + 200]
                    placeholders = ",".join("?" for _ in batch)
                    fetched = src_conn.execute(
                        f"SELECT payload_zlib FROM session_turns WHERE slice_id IN ({placeholders})",
                        batch,
                    ).fetchall()
                    for item in fetched:
                        payloads.append(decompress_json(item["payload_zlib"]))
        with self.db.connect_write() as conn:
            for payload in payloads:
                self._upsert_turn(conn, payload, updated_at=created_at)
            for om in omissions:
                finalized = om.finalize()
                conn.execute(
                    """
                    INSERT OR REPLACE INTO session_omissions(
                        omission_id, source, conversation_id, native_unit_kind,
                        native_unit_id, at_ms, reason, adapter_version, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        finalized.omission_id,
                        finalized.source,
                        finalized.conversation_id,
                        finalized.native_unit.get("kind") if isinstance(finalized.native_unit, Mapping) else "",
                        finalized.native_unit.get("id") if isinstance(finalized.native_unit, Mapping) else "",
                        _epoch(finalized.at),
                        finalized.reason,
                        str((finalized.adapter or {}).get("version") or "") or None,
                        created_at,
                    ),
                )
            self.db.record_scan_run(
                conn,
                scan_id=scan_id,
                domain="sessions",
                source=source,
                window_from=window.from_iso,
                window_to=window.to_iso,
                status="complete",
                captured_at=created_at,
                summary={
                    "sources": [
                        {
                            "source": source,
                            "status": "complete",
                            "stats": {"carried_forward": len(payloads) + len(omissions)},
                            "warnings": [],
                        }
                    ]
                },
                warnings=[],
            )

    def replace_from_staging(self, staging: "SessionsStore") -> Dict[str, Any]:
        """Atomically replace all session tables in ``evidence.sqlite`` from a staging DB."""

        if not staging.db.exists():
            raise StoreError("staging sessions database is missing")
        with staging.db.connect_read() as src:
            turns = src.execute("SELECT * FROM session_turns ORDER BY rowid ASC").fetchall()
            checkpoints = src.execute("SELECT * FROM session_checkpoints").fetchall()
            omissions = src.execute("SELECT * FROM session_omissions").fetchall()
            runs = src.execute("SELECT * FROM scan_runs WHERE domain = 'sessions'").fetchall()

        with self.db.connect_write() as dst:
            dst.execute("DELETE FROM session_turns")
            dst.execute("INSERT INTO session_turns_fts(session_turns_fts) VALUES('delete-all')")
            dst.execute("DELETE FROM session_checkpoints")
            dst.execute("DELETE FROM session_omissions")
            dst.execute("DELETE FROM scan_runs WHERE domain = 'sessions'")

            for row in turns:
                cursor = dst.execute(
                    """
                    INSERT INTO session_turns(
                        slice_id, source, conversation_id, title, workspace,
                        started_ms, ended_ms, turn_completion, content_completeness,
                        is_program_thread, adapter_version, content_hash,
                        payload_zlib, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["slice_id"], row["source"], row["conversation_id"],
                        row["title"], row["workspace"], row["started_ms"], row["ended_ms"],
                        row["turn_completion"], row["content_completeness"],
                        row["is_program_thread"], row["adapter_version"],
                        row["content_hash"], row["payload_zlib"], row["updated_at"],
                    ),
                )
                payload = decompress_json(row["payload_zlib"])
                fts_title, fts_text = fts_fields_from_payload(payload)
                dst.execute(
                    "INSERT INTO session_turns_fts(rowid, slice_id, title, text) VALUES (?, ?, ?, ?)",
                    (int(cursor.lastrowid), row["slice_id"], fts_title, fts_text),
                )

            for row in checkpoints:
                dst.execute(
                    "INSERT INTO session_checkpoints(source, checkpoint_json, updated_at) VALUES (?, ?, ?)",
                    (row["source"], row["checkpoint_json"], row["updated_at"]),
                )
            for row in omissions:
                dst.execute(
                    """
                    INSERT INTO session_omissions(
                        omission_id, source, conversation_id, native_unit_kind,
                        native_unit_id, at_ms, reason, adapter_version, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["omission_id"], row["source"], row["conversation_id"],
                        row["native_unit_kind"], row["native_unit_id"], row["at_ms"],
                        row["reason"], row["adapter_version"], row["created_at"],
                    ),
                )
            for row in runs:
                dst.execute(
                    """
                    INSERT INTO scan_runs(
                        scan_id, domain, source, window_from, window_to,
                        from_ms, to_ms, status, captured_at, summary_json, warnings_json
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        row["scan_id"], row["domain"], row["source"],
                        row["window_from"], row["window_to"], row["from_ms"], row["to_ms"],
                        row["status"], row["captured_at"], row["summary_json"], row["warnings_json"],
                    ),
                )
        return {"turns": len(turns), "omissions": len(omissions), "scans": len(runs)}

    def _build_slice_where(
        self, filters: Mapping[str, Any]
    ) -> Tuple[str, List[str], List[Any]]:
        join = ""
        where: List[str] = []
        params: List[Any] = []
        if filters.get("query"):
            match_expr = _fts_match_query(str(filters["query"]))
            if not match_expr:
                where.append("1 = 0")
            else:
                join = " JOIN session_turns_fts f ON f.rowid = t.rowid"
                where.append("session_turns_fts MATCH ?")
                params.append(match_expr)
        if filters.get("source"):
            where.append("t.source = ?")
            params.append(str(filters["source"]))
        if filters.get("conversation"):
            where.append("t.conversation_id = ?")
            params.append(str(filters["conversation"]))
        if filters.get("workspace"):
            where.append("t.workspace = ?")
            params.append(str(filters["workspace"]))
        if filters.get("content_completeness"):
            where.append("t.content_completeness = ?")
            params.append(str(filters["content_completeness"]))
        if filters.get("adapter_version"):
            where.append("t.adapter_version = ?")
            params.append(str(filters["adapter_version"]))
        if filters.get("from_ms") is not None:
            where.append("t.ended_ms > ?")
            params.append(int(filters["from_ms"]))
        if filters.get("to_ms") is not None:
            where.append("t.started_ms < ?")
            params.append(int(filters["to_ms"]))
        return join, where, params

    def list_slices(
        self, filters: Optional[Mapping[str, Any]] = None, **kwargs: Any
    ) -> List[Dict[str, Any]]:
        if not self.db.exists():
            return []
        merged = {**(dict(filters) if filters else {}), **kwargs}
        if merged.get("scan"):
            run = self.db.get_scan_run(str(merged["scan"]), domain="sessions")
            if run is None:
                return []
            merged.setdefault("from_ms", run["from_ms"])
            merged.setdefault("to_ms", run["to_ms"])
        join, where, params = self._build_slice_where(merged)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        sql = (
            "SELECT t.slice_id, t.source, t.conversation_id, t.title, t.workspace, "
            "t.started_ms, t.ended_ms, t.turn_completion, t.content_completeness, "
            "t.adapter_version, t.content_hash "
            f"FROM session_turns t{join}{clause} "
            "ORDER BY t.started_ms DESC, t.slice_id ASC"
        )
        try:
            with self.db.connect_read() as conn:
                rows = conn.execute(sql, params).fetchall()
        except (EvidenceDBError, sqlite3.OperationalError) as exc:
            raise StoreError(str(exc)) from exc
        return [
            {
                "slice_id": row["slice_id"],
                "revision": row["content_hash"],
                "source": row["source"],
                "conversation_id": row["conversation_id"],
                "conversation": {"id": row["conversation_id"], "title": row["title"]},
                "title": row["title"],
                "workspace": row["workspace"],
                "started_at": _iso_from_ms(int(row["started_ms"])),
                "ended_at": _iso_from_ms(int(row["ended_ms"])),
                "started_ms": int(row["started_ms"]),
                "ended_ms": int(row["ended_ms"]),
                "turn_completion": row["turn_completion"],
                "content_completeness": row["content_completeness"],
                "adapter_version": row["adapter_version"],
            }
            for row in rows
        ]

    def query_slices(
        self,
        window: TimeWindow,
        *,
        sources: Sequence[str] = (),
        conversation: Optional[str] = None,
        workspace: Optional[str] = None,
        query: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """Fetch full decompressed slice payloads for a window in one query."""

        if not self.db.exists():
            return []
        filters: Dict[str, Any] = {"from_ms": window.from_ms, "to_ms": window.to_ms}
        if conversation:
            filters["conversation"] = conversation
        if workspace:
            filters["workspace"] = workspace
        if query:
            filters["query"] = query
        join, where, params = self._build_slice_where(filters)
        if sources:
            placeholders = ",".join("?" for _ in sources)
            where.append(f"t.source IN ({placeholders})")
            params.extend(str(s) for s in sources)
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        sql = (
            f"SELECT t.payload_zlib FROM session_turns t{join}{clause} "
            "ORDER BY t.started_ms ASC, t.slice_id ASC"
        )
        try:
            with self.db.connect_read() as conn:
                rows = conn.execute(sql, params).fetchall()
        except (EvidenceDBError, sqlite3.OperationalError) as exc:
            raise StoreError(str(exc)) from exc
        return [decompress_json(row["payload_zlib"]) for row in rows]

    def list_omissions(
        self, filters: Optional[Mapping[str, Any]] = None, **kwargs: Any
    ) -> List[Dict[str, Any]]:
        if not self.db.exists():
            return []
        merged = {**(dict(filters) if filters else {}), **kwargs}
        where: List[str] = []
        params: List[Any] = []
        if merged.get("source"):
            where.append("source = ?")
            params.append(str(merged["source"]))
        if merged.get("conversation"):
            where.append("conversation_id = ?")
            params.append(str(merged["conversation"]))
        if merged.get("from_ms") is not None:
            where.append("at_ms >= ?")
            params.append(int(merged["from_ms"]))
        if merged.get("to_ms") is not None:
            where.append("at_ms < ?")
            params.append(int(merged["to_ms"]))
        clause = f" WHERE {' AND '.join(where)}" if where else ""
        try:
            with self.db.connect_read() as conn:
                rows = conn.execute(
                    f"SELECT * FROM session_omissions{clause} ORDER BY at_ms DESC, omission_id ASC",
                    params,
                ).fetchall()
        except EvidenceDBError as exc:
            raise StoreError(str(exc)) from exc
        return [
            {
                "schema_version": 1,
                "omission_id": row["omission_id"],
                "source": row["source"],
                "conversation_id": row["conversation_id"],
                "conversation": {"id": row["conversation_id"]},
                "native_unit": {"kind": row["native_unit_kind"], "id": row["native_unit_id"]},
                "at": _iso_from_ms(int(row["at_ms"])),
                "at_ms": int(row["at_ms"]),
                "reason": row["reason"],
                "adapter": {"name": row["source"], "version": row["adapter_version"] or "unknown"},
            }
            for row in rows
        ]

    def show(self, slice_id: str, revision: Optional[str] = None) -> Dict[str, Any]:
        if not self.db.exists():
            raise SessionNotFound(f"slice not found: {slice_id}")
        try:
            with self.db.connect_read() as conn:
                row = conn.execute(
                    "SELECT content_hash, payload_zlib FROM session_turns WHERE slice_id = ?",
                    (slice_id,),
                ).fetchone()
        except EvidenceDBError as exc:
            raise StoreError(str(exc)) from exc
        if row is None or (revision is not None and row["content_hash"] != revision):
            raise SessionNotFound(f"slice not found: {slice_id}")
        return decompress_json(row["payload_zlib"])

    def show_many(self, items: Sequence[Tuple[str, Optional[str]]]) -> List[Dict[str, Any]]:
        if not items:
            return []
        if not self.db.exists():
            raise SessionNotFound(f"slice not found: {items[0][0]}")
        ids = [sid for sid, _rev in items]
        fetched: Dict[str, Tuple[str, bytes]] = {}
        try:
            with self.db.connect_read() as conn:
                for start in range(0, len(ids), 200):
                    batch = ids[start : start + 200]
                    placeholders = ",".join("?" for _ in batch)
                    for row in conn.execute(
                        f"SELECT slice_id, content_hash, payload_zlib FROM session_turns "
                        f"WHERE slice_id IN ({placeholders})",
                        batch,
                    ).fetchall():
                        fetched[str(row["slice_id"])] = (str(row["content_hash"]), row["payload_zlib"])
        except EvidenceDBError as exc:
            raise StoreError(str(exc)) from exc
        result: List[Dict[str, Any]] = []
        for slice_id, revision in items:
            found = fetched.get(slice_id)
            if found is None or (revision is not None and found[0] != revision):
                raise SessionNotFound(f"slice not found: {slice_id}")
            result.append(decompress_json(found[1]))
        return result

    def usage(self) -> Dict[str, Any]:
        total_bytes = self.db.file_bytes()
        slices_info: Dict[str, Any] = {"current": 0, "earliest": None, "latest": None}
        by_source: List[Dict[str, Any]] = []
        omissions = 0
        scans = 0
        if self.db.exists():
            with self.db.connect_read() as conn:
                row = conn.execute(
                    "SELECT COUNT(*), MIN(started_ms), MAX(ended_ms) FROM session_turns"
                ).fetchone()
                count = int(row[0])
                slices_info = {
                    "current": count,
                    "earliest": _iso_from_ms(int(row[1])) if row[1] is not None else None,
                    "latest": _iso_from_ms(int(row[2])) if row[2] is not None else None,
                }
                by_source = [
                    {"source": str(r[0]), "slices": int(r[1])}
                    for r in conn.execute(
                        "SELECT source, COUNT(*) FROM session_turns GROUP BY source ORDER BY source"
                    ).fetchall()
                ]
                omissions = int(conn.execute("SELECT COUNT(*) FROM session_omissions").fetchone()[0])
                scans = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM scan_runs WHERE domain = 'sessions'"
                    ).fetchone()[0]
                )
        return {
            "db_path": str(self.db.path),
            "total_bytes": total_bytes,
            "slices": slices_info,
            "by_source": by_source,
            "omissions": omissions,
            "scans": scans,
        }

    def compact(self) -> Dict[str, Any]:
        try:
            res = self.db.compact()
        except EvidenceDBError as exc:
            raise StoreError(str(exc)) from exc
        return {
            "index_bytes_before": res["bytes_before"],
            "index_bytes_after": res["bytes_after"],
            "reclaimed_bytes": max(0, res["bytes_before"] - res["bytes_after"]),
        }

    def validate(self, scan_id: Optional[str] = None) -> List[str]:
        if not self.db.exists():
            return [f"evidence.sqlite 不存在：{self.db.path}"] if scan_id else []
        errors = [f"{item['scope']}：{item['problem']}" for item in self.db.validate()]
        if scan_id:
            try:
                if self.db.get_scan_run(scan_id, domain="sessions") is None:
                    errors.append(f"scan 不存在：{scan_id}")
            except EvidenceDBError as exc:
                errors.append(str(exc))
        return errors
