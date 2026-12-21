"""Private DChat evidence stored in unified ``evidence.sqlite``."""

from __future__ import annotations

import json
import os
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from zoneinfo import ZoneInfo

from lifeos_evidence import (
    EvidenceDB,
    EvidenceDBError,
    compress_json,
    decompress_json,
    now_iso,
)

from .model import DCHAT_SCHEMA_VERSION


TIMEZONE = ZoneInfo("Asia/Shanghai")


class DChatStoreError(RuntimeError):
    """Raised when private DChat evidence is missing or malformed."""


def _extract_sender(payload: Mapping[str, Any]) -> Optional[str]:
    for key in ("sender_name", "sender", "from_name", "author", "from"):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, Mapping):
            name = value.get("name") or value.get("display_name") or value.get("id")
            if isinstance(name, str) and name.strip():
                return name.strip()
    return None


def _extract_name(metadata: Mapping[str, Any]) -> Optional[str]:
    for key in ("name", "title", "display_name", "nick"):
        value = metadata.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


class DChatStore:
    """Own DChat conversations, compressed messages and scan runs in ``evidence.sqlite``."""

    def __init__(self, data_dir: os.PathLike[str] | str):
        self.data_dir = Path(data_dir).expanduser()
        self.db = EvidenceDB(self.data_dir)

    def write_scan(self, result: Mapping[str, Any]) -> Dict[str, Any]:
        if result.get("schema_version") != DCHAT_SCHEMA_VERSION:
            raise DChatStoreError(
                f"DChat scan schema_version 必须为 {DCHAT_SCHEMA_VERSION}"
            )
        if result.get("status") not in {"complete", "partial", "failed"}:
            raise DChatStoreError("DChat scan status 非法")
        scan_id = (
            "DCHATSCAN-"
            + datetime.now(TIMEZONE).strftime("%Y%m%dT%H%M%S%z")
            + "-"
            + uuid.uuid4().hex[:8]
        )
        observed_at = now_iso()
        window = dict(result["window"])
        summary = dict(result.get("summary") or {})
        conversations_out: List[Dict[str, Any]] = []
        source_warnings = list(result.get("warnings") or [])
        scan_warnings: List[str] = list(source_warnings)

        try:
            with self.db.connect_write() as conn:
                for conversation in result.get("conversations") or []:
                    written = self._write_conversation(conn, conversation, scan_id, observed_at)
                    if written is None:
                        continue
                    scan_warnings.extend(
                        f"{written['conversation_id']}: {warning}" for warning in written["warnings"]
                    )
                    conversations_out.append(written)
                self.db.record_scan_run(
                    conn,
                    scan_id=scan_id,
                    domain="dchat",
                    source="dchat",
                    window_from=window["from"],
                    window_to=window["to"],
                    status=result["status"],
                    captured_at=observed_at,
                    summary=summary,
                    warnings=scan_warnings,
                )
        except EvidenceDBError as exc:
            raise DChatStoreError(str(exc)) from exc

        return {
            "schema_version": DCHAT_SCHEMA_VERSION,
            "scan_id": scan_id,
            "captured_at": observed_at,
            "status": result["status"],
            "window": window,
            "evidence_level": "supporting",
            "conversations": conversations_out,
            "warnings": source_warnings,
            "summary": summary,
        }

    def write_backfill(self, conversation: Mapping[str, Any]) -> Dict[str, Any]:
        """Store one group's history without a scan run.

        A scan run claims that every conversation in its window was read, which a
        single-group backfill cannot claim.
        """

        cid = str(conversation["conversation_id"])
        backfill_id = "DCHATBACKFILL-" + uuid.uuid4().hex[:8]

        def stored(conn: Any) -> int:
            return int(conn.execute(
                "SELECT COUNT(*) FROM dchat_messages WHERE conversation_id = ?", (cid,)
            ).fetchone()[0])

        try:
            with self.db.connect_write() as conn:
                before = stored(conn)
                written = self._write_conversation(conn, conversation, backfill_id, now_iso())
                added = stored(conn) - before
        except EvidenceDBError as exc:
            raise DChatStoreError(str(exc)) from exc
        return {
            "status": written["status"],
            "window": dict(conversation["window"]),
            "messages": written["messages"],
            "added": added,
            "warnings": written["warnings"],
        }

    @staticmethod
    def _write_conversation(
        conn: Any, conversation: Mapping[str, Any], run_id: str, observed_at: str
    ) -> Optional[Dict[str, Any]]:
        cid = conversation.get("conversation_id")
        if not cid:
            return None
        cid_str = str(cid)
        metadata = dict(conversation.get("metadata") or {})
        conv_type = str(conversation.get("type") or "")
        scope = str(conversation.get("scope") or "")
        conv_status = str(conversation.get("status") or "")
        conv_warnings = list(conversation.get("warnings") or [])
        meta_blob = {
            "metadata": metadata,
            "scope": scope,
            "status": conv_status,
            "warnings": conv_warnings,
            "scan_id": run_id,
        }
        conn.execute(
            """
            INSERT INTO dchat_conversations(
                conversation_id, type, name, meta_json, updated_at
            ) VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(conversation_id) DO UPDATE SET
                type = excluded.type,
                name = COALESCE(excluded.name, dchat_conversations.name),
                meta_json = excluded.meta_json,
                updated_at = excluded.updated_at
            """,
            (
                cid_str,
                conv_type,
                _extract_name(metadata),
                json.dumps(meta_blob, ensure_ascii=False, sort_keys=True),
                observed_at,
            ),
        )
        message_count = 0
        for item in conversation.get("messages") or []:
            key = str(item["message_key"])
            payload = item["payload"]
            occurred_at = str(item.get("occurred_at") or "")
            sender = _extract_sender(payload) if isinstance(payload, Mapping) else None
            conn.execute(
                """
                INSERT INTO dchat_messages(
                    message_id, conversation_id, occurred_at,
                    sender, payload_zlib, observed_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(message_id) DO UPDATE SET
                    conversation_id = excluded.conversation_id,
                    occurred_at = excluded.occurred_at,
                    sender = excluded.sender,
                    payload_zlib = excluded.payload_zlib,
                    observed_at = excluded.observed_at
                """,
                (
                    key,
                    cid_str,
                    occurred_at,
                    sender,
                    compress_json(payload),
                    observed_at,
                ),
            )
            message_count += 1
        return {
            "conversation_id": cid_str,
            "type": conv_type,
            "scope": scope,
            "status": conv_status,
            "warnings": conv_warnings,
            "messages": message_count,
        }

    def read_scan(self, scan_id: str) -> Dict[str, Any]:
        try:
            run = self.db.get_scan_run(scan_id, domain="dchat")
        except EvidenceDBError as exc:
            raise DChatStoreError(str(exc)) from exc
        if run is None:
            raise DChatStoreError(f"DChat scan 不存在：{scan_id}")
        return run

    def list_scans(
        self, from_value: Optional[str] = None, to_value: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        if (from_value is None) != (to_value is None):
            raise DChatStoreError("--from 与 --to 必须同时提供")
        try:
            runs = self.db.list_scan_runs(
                domain="dchat",
                window_from=from_value,
                window_to=to_value,
                limit=500,
            )
        except EvidenceDBError as exc:
            raise DChatStoreError(str(exc)) from exc
        return [
            {
                "scan_id": run["scan_id"],
                "from_value": run["window"]["from"],
                "to_value": run["window"]["to"],
                "status": run["status"],
                "created_at": run["captured_at"],
                "summary": run["summary"],
            }
            for run in runs
        ]

    def latest_scan(self, from_value: str, to_value: str) -> Optional[Dict[str, Any]]:
        try:
            return self.db.latest_scan_run(
                domain="dchat", window_from=from_value, window_to=to_value
            )
        except EvidenceDBError as exc:
            raise DChatStoreError(str(exc)) from exc

    def covering_scan(self, from_value: str, to_value: str) -> Optional[Dict[str, Any]]:
        try:
            return self.db.covering_scan_run(
                domain="dchat", window_from=from_value, window_to=to_value
            )
        except EvidenceDBError as exc:
            raise DChatStoreError(str(exc)) from exc

    def load_conversations(self) -> Dict[str, Dict[str, Any]]:
        if not self.db.exists():
            return {}
        try:
            with self.db.connect_read() as conn:
                rows = conn.execute("SELECT * FROM dchat_conversations").fetchall()
        except EvidenceDBError as exc:
            raise DChatStoreError(str(exc)) from exc
        result: Dict[str, Dict[str, Any]] = {}
        for row in rows:
            meta = json.loads(row["meta_json"]) if row["meta_json"] else {}
            result[str(row["conversation_id"])] = {
                "conversation_id": str(row["conversation_id"]),
                "type": row["type"],
                "name": row["name"],
                "scope": meta.get("scope"),
                "status": meta.get("status"),
                "warnings": list(meta.get("warnings") or []),
                "scan_id": meta.get("scan_id"),
                "updated_at": row["updated_at"],
            }
        return result

    def query_messages(
        self,
        from_value: str,
        to_value: str,
        conversation: Optional[str] = None,
        *,
        include_payload: bool = False,
    ) -> List[Dict[str, Any]]:
        if not self.db.exists():
            return []
        columns = (
            "message_id, conversation_id, occurred_at, sender, payload_zlib, observed_at"
            if include_payload
            else "message_id, conversation_id, occurred_at, sender, observed_at"
        )
        query = f"SELECT {columns} FROM dchat_messages WHERE occurred_at >= ? AND occurred_at < ?"
        values: List[Any] = [from_value, to_value]
        if conversation:
            query += " AND conversation_id = ?"
            values.append(conversation)
        query += " ORDER BY occurred_at, conversation_id, message_id"
        try:
            with self.db.connect_read() as conn:
                rows = conn.execute(query, values).fetchall()
        except EvidenceDBError as exc:
            raise DChatStoreError(str(exc)) from exc
        result: List[Dict[str, Any]] = []
        for row in rows:
            item: Dict[str, Any] = {
                "message_id": row["message_id"],
                "conversation_id": row["conversation_id"],
                "occurred_at": row["occurred_at"],
                "sender": row["sender"],
                "observed_at": row["observed_at"],
            }
            if include_payload:
                item["payload"] = decompress_json(row["payload_zlib"])
            result.append(item)
        return result

    def usage(self) -> Dict[str, Any]:
        messages = 0
        conversations = 0
        scans = 0
        if self.db.exists():
            with self.db.connect_read() as conn:
                messages = int(conn.execute("SELECT COUNT(*) FROM dchat_messages").fetchone()[0])
                conversations = int(
                    conn.execute("SELECT COUNT(*) FROM dchat_conversations").fetchone()[0]
                )
                scans = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM scan_runs WHERE domain = 'dchat'"
                    ).fetchone()[0]
                )
        return {
            "bytes": self.db.file_bytes(),
            "messages": messages,
            "conversations": conversations,
            "scans": scans,
        }

    def validate(self, known_projects: Optional[set[str]] = None) -> List[Dict[str, str]]:
        del known_projects
        return self.db.validate()
