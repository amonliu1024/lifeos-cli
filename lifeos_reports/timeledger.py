"""Deterministic daily time ledger: one person's minutes per project for one natural day.

Every minute of the Asia/Shanghai day is owned by at most one thing, so parallel
work is never counted twice.  Owners are decided in a fixed order:

1. attended meetings (instance record first, then the series default) claim
   their exact minutes, earlier meetings first;
2. sessions: each message the person sent marks its 15-minute cell, and the
   cell's minutes still free are dealt round-robin over the projects active in
   that cell.  A workspace inside a project group but outside every project
   still counts for that group; only workspaces outside the project roots and
   temporary directories share one anonymous "未映射" bucket;
3. meetings nobody has answered yet take whatever minutes are still free, as
   one low-confidence "未定会议" bucket.

Company time only labels minutes as on or off duty; it never adds or removes
minutes.  The ledger reads session metadata and message timestamps only, never
message text, and carries no wall-clock timestamp, so the same evidence always
renders the same bytes.
"""

from __future__ import annotations

import json
import math
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from lifeos_calendar.evidence import build_index
from lifeos_calendar.store import CalendarStore
from lifeos_company_time.store import Records, read_records
from lifeos_config.core import LifeOSConfig
from lifeos_sessions.projects import ProjectMap, normalize_path
from lifeos_sessions.store import SessionsStore

from . import store
from .prepare import _calendar_readiness, _sessions_readiness


SCHEMA_VERSION = 1
GRID_MINUTES = 15
DAY_MINUTES = 24 * 60
PERSONAL_GROUP = "personal"
CONFIDENCE = ("low", "medium", "high")
CATEGORY_ORDER = ("work", "personal", "unmapped", "meeting_unassigned", "meeting_pending")
FIXED_TITLES = {
    "unmapped": "未映射工作区",
    "meeting_unassigned": "会议（未归项目）",
    "meeting_pending": "未定会议",
}
# (category, project_key, project group): who one minute of the day belongs to.
Bucket = Tuple[str, Optional[str], Optional[str]]


class TimeLedgerError(RuntimeError):
    """Raised when the evidence a ledger needs is missing or not ready."""


def _minute(value: datetime, origin: datetime, rounding: Any) -> int:
    offset = (value - origin).total_seconds() / 60
    return max(0, min(DAY_MINUTES, int(rounding(offset))))


def _parse(value: Any) -> Optional[datetime]:
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _group_of(path: str, roots: Sequence[str]) -> Optional[str]:
    """The top directory under a project root (the project group), or ``None`` outside them."""

    folded = path.casefold()
    for root in roots:
        if folded.startswith(root.casefold() + "/"):
            return path[len(root) + 1:].split("/", 1)[0]
    return None


def _category(group: Optional[str]) -> str:
    return "personal" if group == PERSONAL_GROUP else "work"


def _work_hours(records: Records, day: date, origin: datetime) -> Tuple[Dict[str, Any], Optional[List[bool]]]:
    """On-duty minutes from the company time ledger, or ``None`` when unknown."""

    end_of_day = origin + timedelta(days=1)
    record = records.get(day.isoformat())
    leave = (record or {}).get("leave")
    intervals: List[Tuple[datetime, datetime]] = []
    previous = records.get((day - timedelta(days=1)).isoformat())
    if previous and previous.get("started_at") and previous.get("ended_at"):
        ended = _parse(previous["ended_at"])
        if ended and ended > origin:
            intervals.append((origin, min(ended, end_of_day)))
    if record is None:
        status = "missing"
    elif leave == "full":
        status = "leave"
    elif record.get("started_at") and record.get("ended_at"):
        status = "recorded"
        started, ended = _parse(record["started_at"]), _parse(record["ended_at"])
        if started and ended and ended > started:
            intervals.append((max(started, origin), min(ended, end_of_day)))
    else:
        status = "incomplete"
    on_duty: Optional[List[bool]] = None
    if status in {"recorded", "leave"}:
        on_duty = [False] * DAY_MINUTES
        for started, ended in intervals:
            for minute in range(_minute(started, origin, math.floor), _minute(ended, origin, math.ceil)):
                on_duty[minute] = True
    payload = {
        "status": status,
        "leave": leave,
        "intervals": [
            {"from": started.isoformat(timespec="minutes"), "to": ended.isoformat(timespec="minutes")}
            for started, ended in sorted(intervals)
        ],
        "minutes": sum(on_duty) if on_duty is not None else None,
    }
    return payload, on_duty


def _self_messages(
    slices: Sequence[Mapping[str, Any]],
    bucket_of: Any,
    origin: datetime,
) -> Tuple[Dict[int, set], int, int]:
    """Cells touched by the person's own messages, per bucket; delegated threads excluded."""

    cells: Dict[int, set] = {}
    messages = 0
    delegated = 0
    for item in slices:
        thread_source = (item.get("source_meta") or {}).get("thread_source")
        if thread_source not in (None, "", "user"):
            # Sub-agent, reviewer and automation threads speak with a program's
            # voice; their "user" turns are not the person's time.
            delegated += 1
            continue
        bucket = bucket_of(item.get("workspace"))
        for block in item.get("blocks") or []:
            if block.get("origin") != "user" or block.get("context"):
                continue
            moment = _parse(block.get("at"))
            if moment is None:
                continue
            minute = (moment - origin).total_seconds() / 60
            if not 0 <= minute < DAY_MINUTES:
                continue
            cells.setdefault(int(minute) // GRID_MINUTES, set()).add(bucket)
            messages += 1
    return cells, messages, delegated


def _meetings(index: Mapping[str, Any], origin: datetime) -> List[Dict[str, Any]]:
    meetings: List[Dict[str, Any]] = []
    for event in index.get("events") or []:
        started, ended = _parse(event.get("dtstart")), _parse(event.get("dtend"))
        if started is None or ended is None:
            continue
        attendance = event.get("attendance") or {}
        meetings.append({
            "instance_id": event["instance_id"],
            "summary": event.get("summary") or "",
            "from": started.isoformat(timespec="minutes"),
            "to": ended.isoformat(timespec="minutes"),
            "attendance": attendance.get("rule"),
            "attendance_source": attendance.get("source"),
            "project_key": attendance.get("project"),
            "_span": (_minute(started, origin, math.floor), _minute(ended, origin, math.ceil)),
        })
    meetings.sort(key=lambda item: (item["_span"][0], item["instance_id"]))
    return meetings


def _bucket_order(bucket: Bucket) -> Tuple[int, str, str]:
    return (CATEGORY_ORDER.index(bucket[0]), bucket[1] or "", bucket[2] or "")


def build_ledger(
    day: date,
    *,
    slices: Sequence[Mapping[str, Any]],
    calendar_index: Optional[Mapping[str, Any]],
    records: Records,
    project_map: ProjectMap,
    project_roots: Iterable[str],
    inputs: Mapping[str, Any],
) -> Dict[str, Any]:
    """Pure computation over already-read evidence."""

    origin, end_of_day = store.day_window(day)
    roots = [normalize_path(root) for root in project_roots if normalize_path(root)]
    groups = {
        entry["key"]: next((group for group in (_group_of(path, roots) for path in entry["roots"]) if group), None)
        for entry in project_map.projects
    }
    titles = {entry["key"]: entry.get("title") or entry["key"] for entry in project_map.projects}
    warnings: List[str] = []

    def project_bucket(project_key: str) -> Bucket:
        return (_category(groups.get(project_key)), project_key, groups.get(project_key))

    def workspace_bucket(workspace: Any) -> Bucket:
        resolution = project_map.resolve(workspace)
        if resolution.kind == "project":
            return project_bucket(resolution.project_key)
        group = _group_of(normalize_path(workspace), roots) if resolution.kind == "unmapped" else None
        return (_category(group), None, group) if group else ("unmapped", None, None)

    # owner[minute] = (bucket, source, confidence, meeting instance or None)
    owner: List[Optional[Tuple[Bucket, str, str, Optional[str]]]] = [None] * DAY_MINUTES

    meetings = _meetings(calendar_index, origin) if calendar_index is not None else []
    if calendar_index is None:
        warnings.append("calendar_disabled")
    for meeting in meetings:
        if meeting["attendance"] != "attend":
            continue
        project_key = meeting["project_key"]
        if project_key is not None and project_key not in titles:
            warnings.append(f"meeting_project_unknown:{meeting['instance_id']}")
            project_key = None
        bucket = project_bucket(project_key) if project_key else ("meeting_unassigned", None, None)
        confidence = "high" if meeting["attendance_source"] == "instance" else "medium"
        start, end = meeting["_span"]
        for minute in range(start, end):
            if owner[minute] is None:
                owner[minute] = (bucket, "meetings", confidence, meeting["instance_id"])

    cells, messages, delegated = _self_messages(slices, workspace_bucket, origin)
    for cell, active in sorted(cells.items()):
        ordered = sorted(active, key=_bucket_order)
        free = [
            minute
            for minute in range(cell * GRID_MINUTES, (cell + 1) * GRID_MINUTES)
            if owner[minute] is None
        ]
        for position, minute in enumerate(free):
            owner[minute] = (ordered[position % len(ordered)], "sessions", "medium", None)

    for meeting in meetings:
        if meeting["attendance"] is not None:
            continue
        start, end = meeting["_span"]
        for minute in range(start, end):
            if owner[minute] is None:
                owner[minute] = (("meeting_pending", None, None), "meetings", "low", meeting["instance_id"])

    work_hours, on_duty = _work_hours(records, day, origin)
    if on_duty is None:
        warnings.append(f"work_hours_{work_hours['status']}")

    rows: Dict[Bucket, Dict[str, Any]] = {}
    counted: Dict[str, int] = {}
    for minute, claim in enumerate(owner):
        if claim is None:
            continue
        bucket, source, confidence, instance = claim
        category, project_key, group = bucket
        if instance is not None:
            counted[instance] = counted.get(instance, 0) + 1
        if project_key:
            title = titles.get(project_key, project_key)
        else:
            title = f"{group}（未归项目）" if group else FIXED_TITLES[category]
        row = rows.setdefault(bucket, {
            "category": category,
            "project_key": project_key,
            "title": title,
            "group": group,
            "minutes": 0,
            "off_hours_minutes": 0 if on_duty is not None else None,
            "sources": {"sessions": 0, "meetings": 0},
            "confidence": "high",
        })
        row["minutes"] += 1
        row["sources"][source] += 1
        if CONFIDENCE.index(confidence) < CONFIDENCE.index(row["confidence"]):
            row["confidence"] = confidence
        if on_duty is not None and not on_duty[minute]:
            row["off_hours_minutes"] += 1
    projects = sorted(
        rows.values(),
        key=lambda row: (-row["minutes"], *_bucket_order((row["category"], row["project_key"], row["group"]))),
    )
    total = sum(row["minutes"] for row in projects)
    return {
        "schema_version": SCHEMA_VERSION,
        "day": day.isoformat(),
        "window": {"from": origin.isoformat(), "to": end_of_day.isoformat()},
        "grid_minutes": GRID_MINUTES,
        "inputs": {
            **dict(inputs),
            "self_messages": messages,
            "delegated_slices_skipped": delegated,
            "meetings": len(meetings),
        },
        "work_hours": work_hours,
        "total_minutes": total,
        "off_hours_minutes": (
            sum(row["off_hours_minutes"] for row in projects) if on_duty is not None else None
        ),
        "projects": projects,
        "meetings": [
            {
                **{key: value for key, value in meeting.items() if not key.startswith("_")},
                "counted_minutes": counted.get(meeting["instance_id"], 0),
            }
            for meeting in meetings
        ],
        "warnings": sorted(set(warnings)),
    }


def render_ledger(payload: Mapping[str, Any]) -> bytes:
    return (json.dumps(payload, ensure_ascii=False, sort_keys=True, indent=2) + "\n").encode("utf-8")


def compute_time_ledger(data_dir: Path, day: date, config: LifeOSConfig, project_map: ProjectMap) -> Dict[str, Any]:
    """Read the day's ready evidence and compute its ledger; never writes."""

    origin, end_of_day = store.day_window(day)
    from_iso, to_iso = origin.isoformat(), end_of_day.isoformat()
    sessions = _sessions_readiness(data_dir, from_iso, to_iso, config)
    if not sessions["ready"]:
        raise TimeLedgerError(
            f"{day.isoformat()} 的会话扫描未就绪；先运行 lab lifeos sessions scan --from {from_iso} --to {to_iso}"
        )
    calendar_index: Optional[Dict[str, Any]] = None
    calendar_scan_id: Optional[str] = None
    if config.calendar.enabled:
        calendar = _calendar_readiness(data_dir, from_iso, to_iso, config)
        if not calendar["ready"]:
            raise TimeLedgerError(
                f"{day.isoformat()} 的日历扫描未就绪；先运行 lab lifeos calendar scan --from {day.isoformat()} "
                f"--to {(day + timedelta(days=1)).isoformat()}"
            )
        calendar_index = build_index(CalendarStore(data_dir / "calendar"), from_iso, to_iso)
        calendar_scan_id = calendar_index["source_scan_id"]

    sessions_store = SessionsStore(data_dir / "sessions")
    window_ms = (int(origin.timestamp() * 1000), int(end_of_day.timestamp() * 1000))
    metadata = sessions_store.list_slices({"from_ms": window_ms[0], "to_ms": window_ms[1]})
    metadata.sort(key=lambda item: (item["slice_id"], item["revision"]))
    slices = sessions_store.show_many([(item["slice_id"], item["revision"]) for item in metadata])
    return build_ledger(
        day,
        slices=slices,
        calendar_index=calendar_index,
        records=read_records(data_dir),
        project_map=project_map,
        project_roots=config.project_roots,
        inputs={
            "sessions_scan_id": sessions["latest_scan"]["scan_id"],
            "calendar_scan_id": calendar_scan_id,
        },
    )


__all__ = [
    "GRID_MINUTES",
    "SCHEMA_VERSION",
    "TimeLedgerError",
    "build_ledger",
    "compute_time_ledger",
    "render_ledger",
]
