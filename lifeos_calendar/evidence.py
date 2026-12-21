"""Bounded read views over archived calendar events in ``evidence.sqlite``."""

from __future__ import annotations

from collections import defaultdict
from typing import Any, Dict, List, Mapping, Optional

from .store import CalendarStore


def effective_attendance(
    event: Mapping[str, Any],
    instances: Mapping[str, Mapping[str, Any]],
    series: Mapping[str, Mapping[str, Any]],
) -> Dict[str, Optional[str]]:
    """One meeting's attendance: its own record first, then its series default."""

    for source, rule in (
        ("instance", instances.get(event.get("instance_id") or "")),
        ("series", series.get(event.get("series_key") or "")),
    ):
        if rule:
            return {"rule": rule["rule"], "source": source, "project": rule.get("project")}
    return {"rule": None, "source": None, "project": None}


def build_index(store: CalendarStore, from_value: str, to_value: str) -> Dict[str, Any]:
    """Query calendar events directly across any time window."""

    scan = store.covering_scan(from_value, to_value)
    raw_events = store.query_events(from_value, to_value)
    rules = store.series_rules()
    instances = store.attendance()

    events: List[Dict[str, Any]] = []
    for item in raw_events:
        event = dict(item)
        rule = rules.get(event.get("series_key") or "")
        event["series_rule"] = rule["rule"] if rule else None
        event["attendance"] = effective_attendance(event, instances, rules)
        events.append(event)

    by_span: Dict[tuple[str, str], List[str]] = defaultdict(list)
    for event in events:
        by_span[(event["dtstart"], event["dtend"])].append(event["instance_id"])
    for event in events:
        siblings = by_span[(event["dtstart"], event["dtend"])]
        event["overlaps"] = [item for item in siblings if item != event["instance_id"]]
    events.sort(key=lambda item: (item["dtstart"], item["dtend"], item["summary"]))

    return {
        "schema_version": 1,
        "evidence_level": "supporting",
        "window": {"from": from_value, "to": to_value},
        "source_scan_id": scan["scan_id"] if scan else None,
        "source_status": scan["status"] if scan else "unknown",
        "warnings": list(scan.get("warnings") or []) if scan else [],
        "events": events,
        "summary": {
            "events": len(events),
            "attend": sum(1 for item in events if item["attendance"]["rule"] == "attend"),
            "skip": sum(1 for item in events if item["attendance"]["rule"] == "skip"),
            "unlisted": sum(1 for item in events if item["attendance"]["rule"] is None),
        },
    }
