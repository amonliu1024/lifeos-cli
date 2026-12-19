"""Private calendar evidence: immutable event snapshots, scan manifests, attendance rules."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import json
import os
import re
import stat
import tempfile
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional
from zoneinfo import ZoneInfo

from . import CALENDAR_SCHEMA_VERSION


TIMEZONE = ZoneInfo("Asia/Shanghai")
DIR_MODE = 0o700
FILE_MODE = 0o600
IGNORED_RUNTIME_NAMES = {".DS_Store"}
SERIES_RULES = ("attend", "skip")
INSTANCE_ID = re.compile(r"^CAL-[0-9a-f]{12}$")


class CalendarStoreError(RuntimeError):
    """Raised when private calendar evidence is missing or malformed."""


def _now_iso() -> str:
    return datetime.now(TIMEZONE).isoformat(timespec="microseconds")


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def canonical_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")


def content_hash(value: Any) -> str:
    return "sha256:" + hashlib.sha256(canonical_bytes(value)).hexdigest()


def _managed_files(root: Path) -> List[Path]:
    if not root.exists():
        return []
    return [path for path in root.rglob("*") if path.is_file() and path.name not in IGNORED_RUNTIME_NAMES]


class CalendarStore:
    """Own scan manifests, content-addressed event snapshots and the two attendance logs.

    Both logs are append-only and the last entry per key wins: ``series.jsonl``
    holds the default for a recurring series, ``attendance.jsonl`` one meeting
    instance; an instance entry overrides its series default.
    """

    def __init__(self, root: os.PathLike[str] | str):
        self.root = Path(root).expanduser()
        self.scans_dir = self.root / "scans"
        self.events_dir = self.root / "events"
        self.series_path = self.root / "series.jsonl"
        self.attendance_path = self.root / "attendance.jsonl"
        self.lock_path = self.root.parent / ".lifeos-calendar.lock"

    @contextlib.contextmanager
    def locked(self) -> Iterator[None]:
        self.root.parent.mkdir(parents=True, exist_ok=True)
        self.lock_path.touch(exist_ok=True, mode=FILE_MODE)
        os.chmod(self.lock_path, FILE_MODE)
        with self.lock_path.open("a+b") as handle:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

    def _ensure_layout(self) -> None:
        for path in (self.root, self.scans_dir, self.events_dir):
            path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
            os.chmod(path, DIR_MODE)

    def _atomic_json(self, path: Path, payload: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
        os.chmod(path.parent, DIR_MODE)
        descriptor, temporary = tempfile.mkstemp(prefix=f".{path.name}.", dir=str(path.parent))
        try:
            with os.fdopen(descriptor, "wb") as handle:
                handle.write(canonical_bytes(payload) + b"\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, FILE_MODE)
            os.replace(temporary, path)
            os.chmod(path, FILE_MODE)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    # ---- scans -----------------------------------------------------------

    def write_scan(self, result: Mapping[str, Any]) -> Dict[str, Any]:
        if result.get("schema_version") != CALENDAR_SCHEMA_VERSION:
            raise CalendarStoreError(f"calendar scan schema_version 必须为 {CALENDAR_SCHEMA_VERSION}")
        if result.get("status") not in {"complete", "partial", "failed"}:
            raise CalendarStoreError("calendar scan status 非法")
        scan_id = "CALSCAN-" + datetime.now(TIMEZONE).strftime("%Y%m%dT%H%M%S%z") + "-" + uuid.uuid4().hex[:8]
        captured_at = _now_iso()
        manifest: Dict[str, Any] = {
            "schema_version": CALENDAR_SCHEMA_VERSION,
            "scan_id": scan_id,
            "captured_at": captured_at,
            "status": result["status"],
            "window": dict(result["window"]),
            "evidence_level": "supporting",
            "warnings": list(result.get("warnings") or []),
            "summary": dict(result.get("summary") or {}),
            "event_refs": [],
        }
        with self.locked():
            self._ensure_layout()
            for event in result.get("events") or []:
                payload = dict(event)
                revision = content_hash(payload)
                relative = Path("events") / payload["instance_id"] / (revision.removeprefix("sha256:") + ".json")
                path = self.root / relative
                if not path.exists():
                    self._atomic_json(path, {
                        "schema_version": CALENDAR_SCHEMA_VERSION,
                        "revision": revision,
                        "observed_at": captured_at,
                        "event": payload,
                    })
                manifest["event_refs"].append({
                    "instance_id": payload["instance_id"],
                    "revision": revision,
                    "path": str(relative),
                })
            self._atomic_json(self.scans_dir / f"{scan_id}.json", manifest)
        return manifest

    def _manifest_paths(self) -> List[Path]:
        if not self.scans_dir.is_dir():
            return []
        return sorted(path for path in self.scans_dir.glob("CALSCAN-*.json") if path.is_file())

    def read_scan(self, scan_id: str) -> Dict[str, Any]:
        path = self.scans_dir / f"{scan_id}.json"
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CalendarStoreError(f"calendar scan 不可读：{scan_id}（{exc}）") from exc
        if not isinstance(payload, dict) or payload.get("scan_id") != scan_id:
            raise CalendarStoreError(f"calendar scan 内容非法：{scan_id}")
        if payload.get("schema_version") != CALENDAR_SCHEMA_VERSION:
            raise CalendarStoreError(f"calendar scan schema_version 必须为 {CALENDAR_SCHEMA_VERSION}：{scan_id}")
        return payload

    def list_scans(self, from_value: Optional[str] = None, to_value: Optional[str] = None) -> List[Dict[str, Any]]:
        if (from_value is None) != (to_value is None):
            raise CalendarStoreError("--from 与 --to 必须同时提供")
        rows: List[Dict[str, Any]] = []
        for path in self._manifest_paths():
            try:
                manifest = self.read_scan(path.stem)
            except CalendarStoreError:
                continue
            window = manifest.get("window") or {}
            if from_value is not None and (window.get("from") != from_value or window.get("to") != to_value):
                continue
            rows.append({
                "scan_id": manifest["scan_id"],
                "status": manifest.get("status"),
                "from_value": window.get("from"),
                "to_value": window.get("to"),
                "created_at": manifest.get("captured_at"),
                "events": len(manifest.get("event_refs") or []),
            })
        rows.sort(key=lambda row: (row["created_at"] or "", row["scan_id"]), reverse=True)
        return rows

    def latest_scan(self, from_value: str, to_value: str) -> Optional[Dict[str, Any]]:
        rows = self.list_scans(from_value, to_value)
        return self.read_scan(rows[0]["scan_id"]) if rows else None

    def read_event(self, relative_path: str) -> Dict[str, Any]:
        path = self.root / relative_path
        if self.root.resolve() not in path.resolve().parents:
            raise CalendarStoreError(f"calendar event 路径越界：{relative_path}")
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise CalendarStoreError(f"calendar event 不可读：{relative_path}（{exc}）") from exc
        if not isinstance(payload, dict) or payload.get("schema_version") != CALENDAR_SCHEMA_VERSION:
            raise CalendarStoreError(f"calendar event schema_version 必须为 {CALENDAR_SCHEMA_VERSION}：{relative_path}")
        return payload

    # ---- attendance rules ------------------------------------------------

    def _log_entries(self, path: Path, key: str) -> List[Dict[str, Any]]:
        if not path.is_file():
            return []
        entries: List[Dict[str, Any]] = []
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError as exc:
                raise CalendarStoreError(f"{path.name} 第 {number} 行不是 JSON：{exc}") from exc
            if not isinstance(item, dict) or not item.get(key):
                raise CalendarStoreError(f"{path.name} 第 {number} 行缺少 {key}")
            entries.append(item)
        return entries

    def _current_rules(self, path: Path, key: str) -> Dict[str, Dict[str, Any]]:
        """Current rule per key: the last logged entry wins; a cleared rule disappears."""

        current: Dict[str, Dict[str, Any]] = {}
        for item in self._log_entries(path, key):
            identity = str(item[key])
            if item.get("rule") in SERIES_RULES:
                current[identity] = {
                    "rule": item["rule"],
                    "project": item.get("project") or None,
                    "title": item.get("title") or "",
                    "at": item.get("at"),
                }
            else:
                current.pop(identity, None)
        return current

    def _append_rule(self, path: Path, entry: Dict[str, Any]) -> None:
        with self.locked():
            self._ensure_layout()
            path.touch(exist_ok=True, mode=FILE_MODE)
            os.chmod(path, FILE_MODE)
            with path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(entry, ensure_ascii=False, sort_keys=True) + "\n")
                handle.flush()
                os.fsync(handle.fileno())

    @staticmethod
    def _rule_entry(rule: Optional[str], project: Optional[str], title: str) -> Dict[str, Any]:
        if rule is not None and rule not in SERIES_RULES:
            raise CalendarStoreError("rule 只能是 attend、skip 或清除")
        project_key = str(project or "").strip() or None
        if project_key and rule != "attend":
            raise CalendarStoreError("只有 attend 才能指定所属项目")
        entry: Dict[str, Any] = {"at": _now_iso(), "rule": rule, "title": str(title or "").strip()}
        if project_key:
            entry["project"] = project_key
        return entry

    def series_rules(self) -> Dict[str, Dict[str, Any]]:
        return self._current_rules(self.series_path, "series_key")

    def set_series(
        self, series_key: str, rule: Optional[str], title: str = "", project: Optional[str] = None,
    ) -> Dict[str, Any]:
        key = str(series_key or "").strip()
        if not key:
            raise CalendarStoreError("series_key 不能为空")
        entry = {"series_key": key, **self._rule_entry(rule, project, title)}
        self._append_rule(self.series_path, entry)
        return entry

    def attendance(self) -> Dict[str, Dict[str, Any]]:
        return self._current_rules(self.attendance_path, "instance_id")

    def set_attendance(
        self, instance: str, rule: Optional[str], title: str = "", project: Optional[str] = None,
    ) -> Dict[str, Any]:
        key = str(instance or "").strip()
        if not INSTANCE_ID.fullmatch(key):
            raise CalendarStoreError("instance_id 必须形如 CAL- 加 12 位十六进制")
        if not (self.events_dir / key).is_dir():
            raise CalendarStoreError(f"日历里没有这场会议：{key}；先 scan 它所在的日期")
        entry = {"instance_id": key, **self._rule_entry(rule, project, title)}
        self._append_rule(self.attendance_path, entry)
        return entry

    # ---- housekeeping ----------------------------------------------------

    def usage(self) -> Dict[str, Any]:
        files = _managed_files(self.root)
        return {
            "bytes": sum(path.stat().st_size for path in files),
            "files": len(files),
            "scans": len(self._manifest_paths()),
            "events": sum(1 for path in files if path.parent.parent == self.events_dir),
        }

    def validate(self) -> List[Dict[str, str]]:
        findings: List[Dict[str, str]] = []
        if not self.root.exists():
            return findings
        for path in (self.root, self.scans_dir, self.events_dir):
            if path.exists() and _mode(path) != DIR_MODE:
                findings.append({"scope": str(path), "problem": "目录权限应为 0o700"})
        for path in _managed_files(self.root):
            if _mode(path) != FILE_MODE:
                findings.append({"scope": str(path), "problem": "文件权限应为 0o600"})
        referenced: set[str] = set()
        for manifest_path in self._manifest_paths():
            try:
                manifest = self.read_scan(manifest_path.stem)
            except CalendarStoreError as exc:
                findings.append({"scope": manifest_path.name, "problem": str(exc)})
                continue
            for ref in manifest.get("event_refs") or []:
                if not isinstance(ref, dict) or not isinstance(ref.get("path"), str):
                    findings.append({"scope": manifest["scan_id"], "problem": "event ref 结构非法"})
                    continue
                referenced.add(str((self.root / ref["path"]).resolve()))
                try:
                    envelope = self.read_event(ref["path"])
                except CalendarStoreError as exc:
                    findings.append({"scope": ref.get("instance_id", "?"), "problem": str(exc)})
                    continue
                if content_hash(envelope.get("event")) != ref.get("revision") or envelope.get("revision") != ref.get("revision"):
                    findings.append({"scope": ref.get("instance_id", "?"), "problem": "event revision hash 不匹配"})
        if self.events_dir.is_dir():
            for path in self.events_dir.rglob("*.json"):
                if str(path.resolve()) not in referenced:
                    findings.append({"scope": str(path), "problem": "孤儿 event 快照"})
        for scope, read in (("series", self.series_rules), ("attendance", self.attendance)):
            try:
                read()
            except CalendarStoreError as exc:
                findings.append({"scope": scope, "problem": str(exc)})
        return findings
