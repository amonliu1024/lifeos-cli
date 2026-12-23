"""Read-only projections shared by the Web transport and its tests."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from lifeos_reports import store as report_store
from lifeos_work.config import ENTRY_SYMBOLS, URGENT_WINDOW_DAYS, note_label, status_label
from lifeos_work.model import (
    days_until_due,
    is_kept,
    is_live,
    is_mine,
    logged_on,
    note_versions,
    now,
    owner_name,
    task_current_from,
    task_is_current,
    task_quadrant,
    task_sort_key,
)


def _project_summary(key: str | None, projects: dict[str, dict[str, Any]]) -> dict[str, Any] | None:
    """Fall back to the key itself when the project can no longer be found."""

    if not key:
        return None
    return {"key": key, "name": projects.get(key, {}).get("name") or key}


def _note_progress(entry: dict[str, Any], events: list[dict[str, Any]]) -> dict[str, Any]:
    """Date the current 进展 and list the earlier ones the audit log knows, newest first."""

    kind = entry.get("kind")
    versions = note_versions(entry, events)
    note_at = None
    if versions and entry.get("note") and versions[-1]["note"] == entry.get("note"):
        note_at = versions.pop()["at"]
    return {
        "note_label": note_label(kind, entry.get("status")),
        "note_at": note_at,
        "note_history": [
            {
                "at": version["at"],
                "note": version["note"],
                "status_label": status_label(kind, version["status"]) if version["status_changed"] else None,
            }
            for version in reversed(versions)
        ],
    }


def _entry_projection(
    entry: dict[str, Any],
    projects: dict[str, dict[str, Any]],
    reference_date: date,
    events: list[dict[str, Any]],
) -> dict[str, Any]:
    kind = entry.get("kind")
    current = task_is_current(entry, reference_date)
    current_from = task_current_from(entry)
    mine = kind == "task" and is_mine(entry)
    return {
        "id": entry.get("id"),
        "kind": kind,
        "symbol": ENTRY_SYMBOLS.get(kind),
        "text": entry.get("text"),
        "status": entry.get("status"),
        "status_label": status_label(kind, entry.get("status")),
        "note": entry.get("note"),
        **_note_progress(entry, events),
        "ref": entry.get("ref"),
        "starred": bool(entry.get("starred")),
        "owner": owner_name(entry) if kind == "task" else None,
        "due": entry.get("due"),
        "days_until_due": days_until_due(entry.get("due"), reference_date),
        "context": entry.get("context"),
        "project": _project_summary(entry.get("project"), projects),
        "logged_on": logged_on(entry),
        "created_at": entry.get("created_at"),
        "updated_at": entry.get("updated_at"),
        "live": is_live(entry),
        "kept": is_kept(entry),
        "mine": mine,
        "current": current,
        "current_from": current_from.isoformat() if current_from else None,
        "quadrant": task_quadrant(entry, reference_date) if current else None,
    }


def _report_index(reports_root: Path) -> list[dict[str, Any]]:
    directory = report_store.daily_dir(reports_root)
    if not directory.is_dir():
        return []
    reports: list[dict[str, Any]] = []
    for path in directory.iterdir():
        matched = report_store.DAY_NAME.fullmatch(path.name)
        if not matched or not path.is_file():
            continue
        day_text = matched.group(1)
        try:
            meta, _body = report_store.read_report(path)
            reports.append(
                {
                    "day": day_text,
                    "status": meta.get("status"),
                    "generated_at": meta.get("generated_at"),
                    "recorded_at": meta.get("recorded_at"),
                    "confirmed_at": meta.get("confirmed_at"),
                    "updated_at": meta.get("updated_at"),
                    "readable": True,
                }
            )
        except report_store.ReportError:
            reports.append(
                {
                    "day": day_text,
                    "status": "invalid",
                    "readable": False,
                    "error": "日报无法读取",
                }
            )
    return sorted(reports, key=lambda item: item["day"], reverse=True)


def _due_requests(requests: list[dict[str, Any]], reference_date: date) -> list[dict[str, Any]]:
    return [
        {**request, "days_until_due": days_until_due(request["due"], reference_date)}
        for request in requests
    ]


def build_snapshot(
    current_data: tuple[dict[str, Any], ...],
    reports_root: Path,
    reference_date: date | None = None,
    events: list[dict[str, Any]] | None = None,
    *,
    company_time: dict[str, Any] | None = None,
    records: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build the single browser projection without retaining or writing state.

    ``events`` is the audit log; only each entry's own 进展 versions leave it.
    ``records`` is what ``project_records`` read from the project workspaces.
    """

    projects_data, entries_data = current_data
    records = records or {"requests": [], "progress": [], "projects": []}
    reference_date = reference_date or now().date()
    events_by_entry: dict[str, list[dict[str, Any]]] = {}
    for event in events or []:
        if event.get("entry_id"):
            events_by_entry.setdefault(event["entry_id"], []).append(event)
    projects = {
        item.get("project_key"): item for item in projects_data.get("projects", [])
    }
    raw_entries = entries_data.get("entries", [])
    ranked = sorted(
        (
            entry for entry in raw_entries
            if entry.get("kind") == "task" and is_live(entry)
        ),
        key=lambda entry: task_sort_key(entry, reference_date),
    )
    rank = {entry["id"]: index for index, entry in enumerate(ranked)}
    entries = []
    for entry in raw_entries:
        projected = _entry_projection(entry, projects, reference_date, events_by_entry.get(entry.get("id"), []))
        projected["rank"] = rank.get(entry.get("id"))
        entries.append(projected)
    entries.sort(
        key=lambda item: (item.get("created_at") or "", item.get("id") or ""),
        reverse=True,
    )
    return {
        "updated_at": entries_data.get("updated_at"),
        "reference_date": reference_date.isoformat(),
        "urgent_window_days": URGENT_WINDOW_DAYS,
        "entries": entries,
        "requests": _due_requests(records["requests"], reference_date),
        "progress": records["progress"],
        "projects": records["projects"],
        "reports": _report_index(reports_root),
        "company_time": company_time if company_time is not None else {},
    }


def parse_day(value: str) -> date:
    """Accept only the canonical date spelling used by report filenames."""

    parsed = date.fromisoformat(value)
    if parsed.isoformat() != value:
        raise ValueError("日期必须使用 YYYY-MM-DD")
    return parsed


def _read_report(
    reports_root: Path,
    day_text: str,
) -> tuple[Path, dict[str, str], str]:
    day = parse_day(day_text)
    path = report_store.report_path(reports_root, day)
    meta, body = report_store.read_report(path)
    return path, meta, body


def report_detail(reports_root: Path, day_text: str) -> dict[str, Any]:
    _path, meta, body = _read_report(reports_root, day_text)
    return {
        "day": day_text,
        "status": meta.get("status"),
        "generated_at": meta.get("generated_at"),
        "recorded_at": meta.get("recorded_at"),
        "confirmed_at": meta.get("confirmed_at"),
        "updated_at": meta.get("updated_at"),
        "body": body,
    }


def resolve_openable_report(reports_root: Path, day_text: str) -> Path:
    """Resolve one existing canonical report; no caller-supplied path is accepted."""

    path, _meta, _body = _read_report(reports_root, day_text)
    return path
