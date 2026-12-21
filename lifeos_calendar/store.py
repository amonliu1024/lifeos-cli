"""Private calendar evidence stored in unified ``evidence.sqlite``."""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional
from zoneinfo import ZoneInfo

from lifeos_evidence import EvidenceDB, EvidenceDBError, now_iso, parse_epoch_ms

from . import CALENDAR_SCHEMA_VERSION


TIMEZONE = ZoneInfo("Asia/Shanghai")
SERIES_RULES = ("attend", "skip")
INSTANCE_ID = re.compile(r"^CAL-[0-9a-f]{12}$")


class CalendarStoreError(RuntimeError):
    """Raised when private calendar evidence is missing or malformed."""


class CalendarStore:
    """Own calendar events, scan runs, and series/instance attendance rules in ``evidence.sqlite``."""

    def __init__(self, data_dir: os.PathLike[str] | str):
        self.data_dir = Path(data_dir).expanduser()
        self.db = EvidenceDB(self.data_dir)

    # ---- scans & events --------------------------------------------------

    def write_scan(self, result: Mapping[str, Any]) -> Dict[str, Any]:
        if result.get("schema_version") != CALENDAR_SCHEMA_VERSION:
            raise CalendarStoreError(
                f"calendar scan schema_version 必须为 {CALENDAR_SCHEMA_VERSION}"
            )
        if result.get("status") not in {"complete", "partial", "failed"}:
            raise CalendarStoreError("calendar scan status 非法")
        scan_id = (
            "CALSCAN-"
            + datetime.now(TIMEZONE).strftime("%Y%m%dT%H%M%S%z")
            + "-"
            + uuid.uuid4().hex[:8]
        )
        captured_at = now_iso()
        events = [dict(item) for item in (result.get("events") or [])]
        summary = dict(result.get("summary") or {})
        summary.setdefault("events", len(events))
        warnings = list(result.get("warnings") or [])
        window = dict(result["window"])

        try:
            with self.db.connect_write() as conn:
                for event in events:
                    conn.execute(
                        """
                        INSERT INTO calendar_events(
                            instance_id, event_id, series_key, summary,
                            dtstart, dtend, type, attendees_json, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(instance_id) DO UPDATE SET
                            event_id = excluded.event_id,
                            series_key = excluded.series_key,
                            summary = excluded.summary,
                            dtstart = excluded.dtstart,
                            dtend = excluded.dtend,
                            type = excluded.type,
                            attendees_json = excluded.attendees_json,
                            updated_at = excluded.updated_at
                        """,
                        (
                            event["instance_id"],
                            event["event_id"],
                            event.get("series_key"),
                            event.get("summary") or "",
                            event["dtstart"],
                            event["dtend"],
                            event.get("type") or "",
                            json.dumps(event.get("attendees") or [], ensure_ascii=False),
                            captured_at,
                        ),
                    )
                self.db.record_scan_run(
                    conn,
                    scan_id=scan_id,
                    domain="calendar",
                    source="calendar",
                    window_from=window["from"],
                    window_to=window["to"],
                    status=result["status"],
                    captured_at=captured_at,
                    summary=summary,
                    warnings=warnings,
                )
        except EvidenceDBError as exc:
            raise CalendarStoreError(str(exc)) from exc

        return {
            "schema_version": CALENDAR_SCHEMA_VERSION,
            "scan_id": scan_id,
            "captured_at": captured_at,
            "status": result["status"],
            "window": window,
            "evidence_level": "supporting",
            "warnings": warnings,
            "summary": summary,
            "events": events,
        }

    def read_scan(self, scan_id: str) -> Dict[str, Any]:
        try:
            run = self.db.get_scan_run(scan_id, domain="calendar")
        except EvidenceDBError as exc:
            raise CalendarStoreError(str(exc)) from exc
        if run is None:
            raise CalendarStoreError(f"calendar scan 不存在：{scan_id}")
        return run

    def list_scans(
        self, from_value: Optional[str] = None, to_value: Optional[str] = None
    ) -> List[Dict[str, Any]]:
        if (from_value is None) != (to_value is None):
            raise CalendarStoreError("--from 与 --to 必须同时提供")
        try:
            runs = self.db.list_scan_runs(
                domain="calendar",
                window_from=from_value,
                window_to=to_value,
                limit=500,
            )
        except EvidenceDBError as exc:
            raise CalendarStoreError(str(exc)) from exc
        return [
            {
                "scan_id": run["scan_id"],
                "status": run["status"],
                "from_value": run["window"]["from"],
                "to_value": run["window"]["to"],
                "created_at": run["captured_at"],
                "events": int((run.get("summary") or {}).get("events") or 0),
            }
            for run in runs
        ]

    def latest_scan(self, from_value: str, to_value: str) -> Optional[Dict[str, Any]]:
        try:
            return self.db.latest_scan_run(
                domain="calendar", window_from=from_value, window_to=to_value
            )
        except EvidenceDBError as exc:
            raise CalendarStoreError(str(exc)) from exc

    def covering_scan(self, from_value: str, to_value: str) -> Optional[Dict[str, Any]]:
        try:
            return self.db.covering_scan_run(
                domain="calendar", window_from=from_value, window_to=to_value
            )
        except EvidenceDBError as exc:
            raise CalendarStoreError(str(exc)) from exc

    def query_events(self, from_value: str, to_value: str) -> List[Dict[str, Any]]:
        if not self.db.exists():
            return []
        from_ms = parse_epoch_ms(from_value)
        to_ms = parse_epoch_ms(to_value)
        try:
            with self.db.connect_read() as conn:
                rows = conn.execute(
                    "SELECT * FROM calendar_events ORDER BY dtstart, dtend, summary"
                ).fetchall()
        except EvidenceDBError as exc:
            raise CalendarStoreError(str(exc)) from exc
        events: List[Dict[str, Any]] = []
        for row in rows:
            start_ms = parse_epoch_ms(row["dtstart"])
            end_ms = parse_epoch_ms(row["dtend"])
            if end_ms <= from_ms or start_ms >= to_ms:
                continue
            events.append({
                "instance_id": row["instance_id"],
                "event_id": row["event_id"],
                "series_key": row["series_key"],
                "summary": row["summary"],
                "dtstart": row["dtstart"],
                "dtend": row["dtend"],
                "type": row["type"],
                "attendees": json.loads(row["attendees_json"]),
            })
        return events

    # ---- attendance rules ------------------------------------------------

    def _current_rules(self, scope: str) -> Dict[str, Dict[str, Any]]:
        if not self.db.exists():
            return {}
        try:
            with self.db.connect_read() as conn:
                rows = conn.execute(
                    "SELECT target_id, rule, project, title, updated_at FROM calendar_rules WHERE scope = ?",
                    (scope,),
                ).fetchall()
        except EvidenceDBError as exc:
            raise CalendarStoreError(str(exc)) from exc
        return {
            str(row["target_id"]): {
                "rule": row["rule"],
                "project": row["project"] or None,
                "title": row["title"] or "",
                "at": row["updated_at"],
            }
            for row in rows
        }

    @staticmethod
    def _validate_rule(
        rule: Optional[str], project: Optional[str], title: str
    ) -> Dict[str, Any]:
        if rule is not None and rule not in SERIES_RULES:
            raise CalendarStoreError("rule 只能是 attend、skip 或清除")
        project_key = str(project or "").strip() or None
        if project_key and rule != "attend":
            raise CalendarStoreError("只有 attend 才能指定所属项目")
        entry: Dict[str, Any] = {
            "at": now_iso(),
            "rule": rule,
            "title": str(title or "").strip(),
        }
        if project_key:
            entry["project"] = project_key
        return entry

    def _save_rule(
        self, scope: str, target_id: str, entry: Dict[str, Any]
    ) -> None:
        try:
            with self.db.connect_write() as conn:
                if entry["rule"] is None:
                    conn.execute(
                        "DELETE FROM calendar_rules WHERE scope = ? AND target_id = ?",
                        (scope, target_id),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO calendar_rules(scope, target_id, rule, project, title, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?)
                        ON CONFLICT(scope, target_id) DO UPDATE SET
                            rule = excluded.rule,
                            project = excluded.project,
                            title = excluded.title,
                            updated_at = excluded.updated_at
                        """,
                        (
                            scope,
                            target_id,
                            entry["rule"],
                            entry.get("project"),
                            entry["title"],
                            entry["at"],
                        ),
                    )
        except EvidenceDBError as exc:
            raise CalendarStoreError(str(exc)) from exc

    def series_rules(self) -> Dict[str, Dict[str, Any]]:
        return self._current_rules("series")

    def set_series(
        self,
        series_key: str,
        rule: Optional[str],
        title: str = "",
        project: Optional[str] = None,
    ) -> Dict[str, Any]:
        key = str(series_key or "").strip()
        if not key:
            raise CalendarStoreError("series_key 不能为空")
        entry = {"series_key": key, **self._validate_rule(rule, project, title)}
        self._save_rule("series", key, entry)
        return entry

    def attendance(self) -> Dict[str, Dict[str, Any]]:
        return self._current_rules("instance")

    def set_attendance(
        self,
        instance: str,
        rule: Optional[str],
        title: str = "",
        project: Optional[str] = None,
    ) -> Dict[str, Any]:
        key = str(instance or "").strip()
        if not INSTANCE_ID.fullmatch(key):
            raise CalendarStoreError("instance_id 必须形如 CAL- 加 12 位十六进制")
        exists = False
        if self.db.exists():
            try:
                with self.db.connect_read() as conn:
                    exists = (
                        conn.execute(
                            "SELECT 1 FROM calendar_events WHERE instance_id = ?",
                            (key,),
                        ).fetchone()
                        is not None
                    )
            except EvidenceDBError as exc:
                raise CalendarStoreError(str(exc)) from exc
        if not exists:
            raise CalendarStoreError(f"日历里没有这场会议：{key}；先 scan 它所在的日期")
        entry = {"instance_id": key, **self._validate_rule(rule, project, title)}
        self._save_rule("instance", key, entry)
        return entry

    # ---- housekeeping ----------------------------------------------------

    def usage(self) -> Dict[str, Any]:
        scans = 0
        events = 0
        if self.db.exists():
            with self.db.connect_read() as conn:
                scans = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM scan_runs WHERE domain = 'calendar'"
                    ).fetchone()[0]
                )
                events = int(
                    conn.execute("SELECT COUNT(*) FROM calendar_events").fetchone()[0]
                )
        return {
            "bytes": self.db.file_bytes(),
            "scans": scans,
            "events": events,
        }

    def validate(self) -> List[Dict[str, str]]:
        return self.db.validate()
