"""Read-only daily context aggregator for ``lab lifeos reports prepare``."""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Optional

from lifeos_calendar.store import CalendarStore
from lifeos_company_time import store as company_time_store
from lifeos_config.core import ConfigError, LifeOSConfig, load_config
from lifeos_dchat.store import DChatStore
from lifeos_git.core import GitEvidenceError
from lifeos_git.repositories import collected_repositories
from lifeos_git.store import GitStore, GitStoreError
from lifeos_projects.catalog import ProjectCatalog, discover_projects
from lifeos_projects.records import project_records
from lifeos_sessions.core import TimeWindow
from lifeos_sessions.store import SessionsStore
from lifeos_work.commands.reporting import _within_window
from lifeos_work.model import is_live

from . import store


RECENT_REPORTS_LOOKBACK_DAYS = 7


def _company_time_summary(data_dir: Path, day: date) -> Dict[str, Any]:
    try:
        records = company_time_store.read_records(data_dir)
    except company_time_store.CompanyTimeError as exc:
        return {
            "recorded": False,
            "started_at": None,
            "ended_at": None,
            "leave": None,
            "error": str(exc),
        }
    record = records.get(day.isoformat())
    if record is None:
        return {
            "recorded": False,
            "started_at": None,
            "ended_at": None,
            "leave": None,
            "error": None,
        }
    return {
        "recorded": True,
        "started_at": record.get("started_at"),
        "ended_at": record.get("ended_at"),
        "leave": record.get("leave"),
        "error": None,
    }


def _recent_settled_reports(
    reports_root: Path,
    before_day: date,
    lookback_days: int = RECENT_REPORTS_LOOKBACK_DAYS,
) -> List[Dict[str, Any]]:
    start = before_day - timedelta(days=lookback_days)
    items: List[Dict[str, Any]] = []
    for row in store.list_reports(reports_root):
        if row.get("error") or row.get("status") not in store.SETTLED_STATUSES:
            continue
        row_day = date.fromisoformat(row["day"])
        if start <= row_day < before_day:
            items.append({
                "day": row["day"],
                "status": row["status"],
                "path": row["path"],
            })
    return items


def _safe_load_config() -> tuple[Optional[LifeOSConfig], Optional[str]]:
    try:
        return load_config(allow_missing=True), None
    except ConfigError as exc:
        return None, str(exc)


def _projects_summary(catalog: Optional[ProjectCatalog]) -> Dict[str, Any]:
    if catalog is None:
        return {"roots": [], "valid_count": 0, "complete": False, "findings": [], "projects": []}
    return {
        "roots": list(catalog.roots),
        "valid_count": len(catalog.projects),
        "complete": catalog.complete,
        "findings": [item.to_dict() for item in catalog.findings],
        "projects": [
            {
                "project_key": item.project_key,
                "name": item.name,
                "scope": item.scope,
                "status": item.status,
            }
            for item in catalog.projects
        ],
    }


def _supporting_scan_ready(latest: Optional[Dict[str, Any]], window_to: datetime) -> bool:
    return bool(
        latest
        and latest.get("status") in {"complete", "partial"}
        and store.scan_covers_day(latest.get("captured_at"), window_to)
    )


def _sessions_readiness(
    data_dir: Path,
    window_from: datetime,
    window_to: datetime,
    config: Optional[LifeOSConfig],
) -> Dict[str, Any]:
    enabled_sources = list(config.session_sources) if config else []
    sessions_store = SessionsStore(data_dir)
    window = TimeWindow.from_values(window_from.isoformat(), window_to.isoformat())
    scans = sessions_store.list_scans(window=window)
    latest = scans[0] if scans else None
    ready = False
    if latest is not None:
        sources = latest.get("sources") or []
        present = {item.get("source") for item in sources}
        no_failed = not any(item.get("status") == "failed" for item in sources)
        covers_enabled = not enabled_sources or set(enabled_sources).issubset(present)
        ready = (
            bool(latest.get("manifest_valid"))
            and latest.get("status") in {"complete", "partial"}
            and no_failed
            and covers_enabled
            and store.scan_covers_day(latest.get("created_at"), window_to)
        )
    return {
        "enabled_sources": enabled_sources,
        "ready": ready,
        "latest_scan": (
            {
                "scan_id": latest["scan_id"],
                "status": latest.get("status"),
                "manifest_valid": latest.get("manifest_valid"),
                "created_at": latest.get("created_at"),
                "sources": latest.get("sources") or [],
            }
            if latest is not None
            else None
        ),
    }


def _git_readiness(
    data_dir: Path,
    window_from: datetime,
    window_to: datetime,
    catalog: Optional[ProjectCatalog],
) -> Dict[str, Any]:
    git_store = GitStore(data_dir)
    error: Optional[str] = None
    repos_total = 0
    if catalog is not None:
        try:
            repos_total = len(collected_repositories(catalog))
        except GitEvidenceError as exc:
            error = str(exc)

    latest: Optional[Dict[str, Any]] = None
    try:
        latest = git_store.latest_scan(window_from.isoformat(), window_to.isoformat())
    except GitStoreError as exc:
        error = str(exc)
    ready = _supporting_scan_ready(latest, window_to)
    return {
        "repos_total": repos_total,
        "ready": ready,
        "error": error,
        "latest_scan": (
            {
                "scan_id": latest["scan_id"],
                "status": latest.get("status"),
                "captured_at": latest.get("captured_at"),
                "summary": latest.get("summary"),
            }
            if latest is not None
            else None
        ),
    }


def _dchat_readiness(
    data_dir: Path,
    window_from: datetime,
    window_to: datetime,
    config: Optional[LifeOSConfig],
) -> Dict[str, Any]:
    enabled = bool(config and config.dchat.enabled)
    configured = bool(enabled and config and config.dchat.dws_wrapper)
    latest = DChatStore(data_dir).latest_scan(
        window_from.isoformat(), window_to.isoformat()
    ) if enabled else None
    ready = _supporting_scan_ready(latest, window_to)
    return {
        "enabled": enabled,
        "configured": configured,
        "ready": ready,
        "latest_scan": (
            {
                "scan_id": latest["scan_id"],
                "status": latest.get("status"),
                "captured_at": latest.get("captured_at"),
                "summary": latest.get("summary"),
            }
            if latest is not None
            else None
        ),
    }


def _calendar_readiness(
    data_dir: Path,
    window_from: datetime,
    window_to: datetime,
    config: Optional[LifeOSConfig],
) -> Dict[str, Any]:
    enabled = bool(config and config.calendar.enabled)
    latest = CalendarStore(data_dir).latest_scan(
        window_from.isoformat(), window_to.isoformat()
    ) if enabled else None
    ready = _supporting_scan_ready(latest, window_to)
    return {
        "enabled": enabled,
        "ready": ready,
        "latest_scan": (
            {
                "scan_id": latest["scan_id"],
                "status": latest.get("status"),
                "captured_at": latest.get("captured_at"),
                "summary": latest.get("summary"),
            }
            if latest is not None
            else None
        ),
    }


def _work_summary(data_dir: Path, window_from: Any, window_to: Any) -> Dict[str, Any]:
    entries_path = data_dir / "work" / "entries.json"
    events_path = data_dir / "work" / "events.jsonl"
    if not entries_path.is_file():
        return {
            "initialized": False,
            "window_events": [],
            "same_day_entries": [],
            "live_tasks_count": 0,
        }

    entries_data = json.loads(entries_path.read_text(encoding="utf-8"))
    entries = entries_data.get("entries") or []
    same_day_entries: List[Dict[str, Any]] = []
    live_tasks_count = 0
    for item in entries:
        if item.get("kind") == "task" and is_live(item):
            live_tasks_count += 1
        if _within_window({"occurred_at": item.get("created_at")}, window_from, window_to):
            same_day_entries.append({
                "id": item.get("id"),
                "kind": item.get("kind"),
                "text": item.get("text"),
                "project": item.get("project"),
                "status": item.get("status"),
                "note": item.get("note"),
                "context": item.get("context"),
                "created_at": item.get("created_at"),
            })

    window_events: List[Dict[str, Any]] = []
    if events_path.is_file():
        for line in events_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            event = json.loads(line)
            if _within_window(event, window_from, window_to):
                window_events.append({
                    "event_id": event.get("event_id"),
                    "kind": event.get("kind"),
                    "entry_id": event.get("entry_id"),
                    "project": event.get("project"),
                    "summary": event.get("summary"),
                    "occurred_at": event.get("occurred_at"),
                })

    return {
        "initialized": True,
        "window_events": window_events,
        "same_day_entries": same_day_entries,
        "live_tasks_count": live_tasks_count,
    }


def prepare_daily_context(data_dir: Path, day: date) -> Dict[str, Any]:
    """Assemble read-only report status, source readiness, previous report and Work summary."""

    reports_root = data_dir / "reports"
    window_from, window_to = store.day_window(day)

    report_file = store.report_path(reports_root, day)
    report_info: Dict[str, Any] = {
        "path": str(report_file),
        "exists": report_file.exists(),
        "status": None,
        "generated_at": None,
        "recorded_at": None,
        "confirmed_at": None,
        "updated_at": None,
        "superseded": [str(item) for item in store.superseded_paths(reports_root, day)],
    }
    if report_file.exists():
        try:
            meta, _body = store.read_report(report_file)
            report_info["status"] = meta.get("status")
            report_info["generated_at"] = meta.get("generated_at")
            report_info["recorded_at"] = meta.get("recorded_at")
            report_info["confirmed_at"] = meta.get("confirmed_at")
            report_info["updated_at"] = meta.get("updated_at")
        except store.ReportError as exc:
            report_info["error"] = str(exc)

    config, config_error = _safe_load_config()
    catalog = discover_projects(config) if config else None
    previous = store.previous_report(reports_root, day)
    as_of = datetime.now(store.TIMEZONE).date()
    records = (
        project_records(catalog, reference_date=as_of)
        if catalog is not None
        else {"as_of": as_of.isoformat(), "requests": [], "progress": [], "projects": []}
    )

    return {
        "day": day.isoformat(),
        "window": {"from": window_from.isoformat(), "to": window_to.isoformat()},
        "config_error": config_error,
        "report": report_info,
        "previous_report": previous,
        "recent_reports": _recent_settled_reports(reports_root, day),
        "unsettled": store.unsettled_days(reports_root, day),
        "company_time": _company_time_summary(data_dir, day),
        "projects": _projects_summary(catalog),
        "project_records": records,
        "sources": {
            "sessions": _sessions_readiness(data_dir, window_from, window_to, config),
            "git": _git_readiness(data_dir, window_from, window_to, catalog),
            "dchat": _dchat_readiness(data_dir, window_from, window_to, config),
            "calendar": _calendar_readiness(data_dir, window_from, window_to, config),
        },
        "work": _work_summary(data_dir, window_from, window_to),
    }


__all__ = ["prepare_daily_context"]
