"""Deterministic bounded DChat evidence views backed by ``evidence.sqlite``."""

from __future__ import annotations

import json
from typing import Any, Dict, Optional

from .model import DCHAT_SCHEMA_VERSION
from .store import DChatStore


def build_index(
    store: DChatStore,
    from_value: str,
    to_value: str,
    conversation: Optional[str] = None,
    *,
    source_window: Optional[tuple[str, str]] = None,
    project_rows: Optional[list[Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    rows = store.query_messages(from_value, to_value, conversation, include_payload=False)
    projects: Dict[str, Dict[str, Any]] = {
        row["conversation_id"]: row for row in (project_rows or [])
    }
    scan_window = source_window or (from_value, to_value)
    source_scan = store.covering_scan(*scan_window)
    contexts = store.load_conversations()
    grouped: Dict[str, Dict[str, Any]] = {}

    if source_scan:
        scan_id = source_scan["scan_id"]
        for item in contexts.values():
            cid = item["conversation_id"]
            if item.get("scan_id") != scan_id or item.get("scope") != "collect_body":
                continue
            if conversation and cid != conversation:
                continue
            grouped[cid] = {
                "conversation_id": cid,
                "name": item.get("name"),
                "type": item.get("type"),
                "scope": item.get("scope"),
                "completeness": item.get("status"),
                "warnings": list(item.get("warnings") or []),
                "messages": 0,
                "senders": {},
                "from": None,
                "to": None,
                "project_candidates": (projects.get(cid) or {}).get("projects", []),
                "projects_confirmed": cid in projects,
                "projects_confirmed_at": (projects.get(cid) or {}).get("confirmed_at"),
            }

    for row in rows:
        cid = row["conversation_id"]
        context = contexts.get(cid)
        warnings = list((context or {}).get("warnings") or [])
        if context and context.get("scope") not in {None, "collect_body"}:
            if "body_not_read_in_source_scan" not in warnings:
                warnings.append("body_not_read_in_source_scan")
        bucket = grouped.setdefault(cid, {
            "conversation_id": cid,
            "name": (context or {}).get("name"),
            "messages": 0,
            "senders": {},
            "from": row["occurred_at"],
            "to": row["occurred_at"],
            "project_candidates": (projects.get(cid) or {}).get("projects", []),
            "projects_confirmed": cid in projects,
            "projects_confirmed_at": (projects.get(cid) or {}).get("confirmed_at"),
            "type": (context or {}).get("type"),
            "scope": (context or {}).get("scope") or "historically_collected",
            "completeness": (context or {}).get("status") or "unknown",
            "warnings": warnings or ([] if context else ["source_scan_missing"]),
        })
        bucket["messages"] += 1
        sender = row.get("sender")
        if isinstance(sender, str) and sender.strip():
            sender_name = sender.strip()
            bucket["senders"][sender_name] = bucket["senders"].get(sender_name, 0) + 1
        bucket["from"] = row["occurred_at"] if bucket["from"] is None else min(bucket["from"], row["occurred_at"])
        bucket["to"] = row["occurred_at"] if bucket["to"] is None else max(bucket["to"], row["occurred_at"])

    for bucket in grouped.values():
        bucket["senders"] = dict(
            sorted(bucket["senders"].items(), key=lambda pair: (-pair[1], pair[0]))
        )

    return {
        "schema_version": DCHAT_SCHEMA_VERSION,
        "evidence_level": "supporting",
        "window": {"from": from_value, "to": to_value},
        "conversations": sorted(grouped.values(), key=lambda item: item["conversation_id"]),
        "summary": {"conversations": len(grouped), "messages": len(rows)},
        "source_scan_id": source_scan["scan_id"] if source_scan else None,
        "source_status": source_scan["status"] if source_scan else "unknown",
    }


def build_pack(
    store: DChatStore,
    from_value: str,
    to_value: str,
    conversation: Optional[str],
    max_bytes: int,
    *,
    source_window: Optional[tuple[str, str]] = None,
) -> Dict[str, Any]:
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise ValueError("max_bytes 必须是正整数")
    selected = []
    used = 0
    omitted = 0
    for row in store.query_messages(from_value, to_value, conversation, include_payload=True):
        item = {
            "conversation_id": row["conversation_id"],
            "message_key": row["message_id"],
            "occurred_at": row["occurred_at"],
            "payload": row["payload"],
        }
        size = len(json.dumps(item, ensure_ascii=False, sort_keys=True).encode("utf-8"))
        if used + size > max_bytes:
            omitted += 1
            continue
        selected.append(item)
        used += size

    scan_window = source_window or (from_value, to_value)
    source_scan = store.covering_scan(*scan_window)
    contexts = store.load_conversations()
    source_warnings = {
        warning
        for cid, item in contexts.items()
        if item.get("scope") == "collect_body"
        and (not conversation or cid == conversation)
        and (source_scan is None or item.get("scan_id") == source_scan["scan_id"])
        for warning in item.get("warnings") or []
    }
    selected_conversations = {item["conversation_id"] for item in selected}
    if any(
        (contexts.get(cid) or {}).get("scope") not in {None, "collect_body"}
        for cid in selected_conversations
    ):
        source_warnings.add("body_not_read_in_source_scan")

    return {
        "schema_version": DCHAT_SCHEMA_VERSION,
        "evidence_level": "supporting",
        "window": {"from": from_value, "to": to_value},
        "messages": selected,
        "budget": {"max_bytes": max_bytes, "used_bytes": used, "omitted_messages": omitted},
        "source_scan_id": source_scan["scan_id"] if source_scan else None,
        "source_status": source_scan["status"] if source_scan else "unknown",
        "warnings": (["budget_omitted"] if omitted else []) + sorted(source_warnings),
    }
