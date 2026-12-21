"""DChat selection, bounded window splitting and scan result semantics."""

from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone
from time import monotonic, sleep
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from .client import DChatClient, DChatClientError
from .model import (
    DCHAT_SCHEMA_VERSION,
    GROUP_TYPES,
    conversation_id,
    conversation_type,
    latest_activity_at,
    message_key,
    occurred_at,
    scope_for,
    stable_component,
    timestamp_field_types,
)


TIMEZONE = ZoneInfo("Asia/Shanghai")
UTC = timezone.utc
MAX_SOURCE_WINDOW = timedelta(days=30)
MIN_SPLIT_WINDOW = timedelta(seconds=1)
DEFAULT_LIMIT = 500
MAX_MISSING_TIME_DETAILS = 8
SCAN_CONCURRENCY = 3
PROGRESS_INTERVAL_SECONDS = 5
INVENTORY_RETRY_DELAYS = (5, 15)
BACKFILL_WINDOW = timedelta(days=30)
ALL_SKIPPED_WARNING = "all_conversations_skipped"


class DChatError(RuntimeError):
    """Raised for invalid DChat scan input or an unusable inventory."""


def _parse(value: str, field: str) -> datetime:
    text = str(value or "").strip()
    if len(text) == 10:
        try:
            return datetime.combine(date.fromisoformat(text), time.min, tzinfo=TIMEZONE)
        except ValueError as exc:
            raise DChatError(f"{field} 不是有效日期：{value}") from exc
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise DChatError(f"{field} 不是有效 ISO 时间：{value}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise DChatError(f"{field} 必须带时区偏移")
    return parsed


def _local(value: datetime) -> str:
    return value.astimezone(TIMEZONE).isoformat(timespec="seconds")


@dataclass(frozen=True)
class TimeWindow:
    from_utc: datetime
    to_utc: datetime

    @classmethod
    def from_values(cls, from_value: str, to_value: str) -> "TimeWindow":
        start = _parse(from_value, "from").astimezone(UTC)
        end = _parse(to_value, "to").astimezone(UTC)
        if start >= end:
            raise DChatError("DChat 扫描窗口必须满足 from < to")
        return cls(start, end)

    def to_dict(self) -> Dict[str, str]:
        return {"from": _local(self.from_utc), "to": _local(self.to_utc)}

    def query_bounds(self) -> tuple[str, str]:
        return (
            self.from_utc.isoformat(timespec="seconds"),
            self.to_utc.isoformat(timespec="seconds"),
        )


class DChatService:
    """Own one deterministic scan; persistence remains the store's job."""

    def __init__(self, client: DChatClient, project_group_ids: Iterable[str], *, limit: int = DEFAULT_LIMIT):
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 2:
            raise DChatError("limit 必须是大于 1 的整数")
        self.client = client
        self.project_group_ids = {
            str(value).strip() for value in project_group_ids if str(value).strip()
        }
        self.limit = limit

    def _select_conversations(
        self, window: TimeWindow
    ) -> tuple[List[Dict[str, Any]], List[int], int]:
        """Read the inventory and return its rows, the rows to read and the skipped count."""

        try:
            inventory = self.client.list_chats()
        except DChatClientError as exc:
            raise DChatError(f"{exc.kind}：{exc}") from exc
        rows: List[Dict[str, Any]] = []
        jobs: List[int] = []
        skipped_before_window = 0
        for raw_chat in inventory:
            if not isinstance(raw_chat, Mapping):
                continue
            cid = conversation_id(raw_chat)
            if not cid:
                rows.append({
                    "conversation_id": None, "type": conversation_type(raw_chat),
                    "scope": "excluded", "status": "partial",
                    "warnings": ["conversation_id_missing"], "metadata": dict(raw_chat), "messages": [],
                })
                continue
            scope, warnings = scope_for(raw_chat, self.project_group_ids)
            row: Dict[str, Any] = {
                "conversation_id": cid,
                "type": conversation_type(raw_chat),
                "scope": scope,
                "status": "complete",
                "warnings": list(warnings),
                "metadata": dict(raw_chat),
                "messages": [],
                "windows": [],
            }
            if warnings:
                row["status"] = "partial"
            if scope == "collect_body":
                latest = latest_activity_at(raw_chat)
                if latest is not None and latest < window.from_utc:
                    row["windows"].append({
                        **window.to_dict(),
                        "returned": 0,
                        "queried": False,
                        "strategy": "inventory_latest_ts",
                    })
                    skipped_before_window += 1
                    rows.append(row)
                    continue
                jobs.append(len(rows))
            rows.append(row)
        return rows, jobs, skipped_before_window

    def scan(
        self, window: TimeWindow, *, progress: Optional[Callable[[Dict[str, Any]], None]] = None
    ) -> Dict[str, Any]:
        started = monotonic()
        rows, jobs, skipped_before_window = self._select_conversations(window)
        # DChat may serve an inventory it has not refreshed yet.  When that inventory
        # rules out every conversation, nothing was read, so it cannot prove silence.
        for delay in INVENTORY_RETRY_DELAYS:
            if jobs or not skipped_before_window:
                break
            sleep(delay)
            rows, jobs, skipped_before_window = self._select_conversations(window)
        all_skipped = bool(skipped_before_window and not jobs)

        completed = failed_reads = partial_reads = 0
        active: Dict[Any, tuple[int, float]] = {}

        def report_progress() -> None:
            if progress is not None:
                now = monotonic()
                progress({
                    "total": len(jobs), "completed": completed,
                    "failed": failed_reads, "partial": partial_reads,
                    "elapsed_seconds": round(now - started, 1),
                    "running": [
                        {"conversation_id": rows[index]["conversation_id"],
                         "elapsed_seconds": round(now - began, 1)}
                        for index, began in active.values()
                    ],
                })

        pending = iter(jobs)
        pool = ThreadPoolExecutor(max_workers=SCAN_CONCURRENCY)

        def fill_workers() -> None:
            while len(active) < SCAN_CONCURRENCY:
                index = next(pending, None)
                if index is None:
                    break
                began = monotonic()
                future = pool.submit(self._read_conversation, rows[index], window)
                active[future] = (index, began)

        try:
            fill_workers()
            report_progress()
            while active:
                done, _ = wait(active, timeout=PROGRESS_INTERVAL_SECONDS, return_when=FIRST_COMPLETED)
                for future in done:
                    index, _ = active.pop(future)
                    rows[index] = future.result()
                    completed += 1
                    failed_reads += rows[index]["status"] == "failed"
                    partial_reads += rows[index]["status"] == "partial"
                fill_workers()
                report_progress()
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

        total_messages = sum(len(row["messages"]) for row in rows)
        failed = sum(1 for row in rows if row["status"] == "failed")
        partial = sum(1 for row in rows if row["status"] == "partial")
        status = "failed" if all_skipped or (rows and failed == len(rows)) else "partial" if failed or partial else "complete"
        return {
            "schema_version": DCHAT_SCHEMA_VERSION,
            "status": status,
            "window": window.to_dict(),
            "evidence_level": "supporting",
            # A distrusted inventory must not overwrite the stored conversation state.
            "conversations": [] if all_skipped else rows,
            "warnings": [ALL_SKIPPED_WARNING] if all_skipped else [],
            "summary": {
                "conversations_total": len(rows),
                "collect_body": sum(row["scope"] == "collect_body" for row in rows),
                "metadata_only": sum(row["scope"] == "metadata_only" for row in rows),
                "excluded": sum(row["scope"] == "excluded" for row in rows),
                "failed": failed,
                "partial": partial,
                "messages": total_messages,
                "message_observations": total_messages,
                "body_queries": len(jobs),
                "skipped_before_window": skipped_before_window,
            },
        }

    def backfill(self, chat: Mapping[str, Any]) -> Dict[str, Any]:
        """Read the last 30 days of one group, outside any scan window."""

        now = datetime.now(UTC)
        window = TimeWindow(now - BACKFILL_WINDOW, now)
        row = {
            "conversation_id": conversation_id(chat),
            "type": conversation_type(chat),
            "scope": "collect_body",
            "status": "complete",
            "warnings": [],
            "metadata": dict(chat),
            "messages": [],
        }
        return {**self._read_conversation(row, window), "window": window.to_dict()}

    def _read_conversation(self, row: Dict[str, Any], window: TimeWindow) -> Dict[str, Any]:
        # Workers own their result; only the caller aggregates progress and rows.
        result = {**row, "warnings": list(row["warnings"])}
        messages: Dict[str, Dict[str, Any]] = {}
        windows: List[Dict[str, Any]] = []
        warnings: List[str] = []
        try:
            main_messages, main_windows, main_warnings = self._read_window(row["conversation_id"], window)
            for item in main_messages:
                messages[item["message_key"]] = item
            windows.extend(main_windows)
            warnings.extend(main_warnings)
        except DChatClientError as exc:
            result["status"] = "failed" if exc.kind in {"history_forbidden", "conversation_unavailable"} else "partial"
            result["warnings"].append(exc.kind)
            return result
        if row["type"] in GROUP_TYPES:
            try:
                thread_messages, thread_windows, thread_warnings = self._read_thread_window(
                    row["conversation_id"], window
                )
                for item in thread_messages:
                    messages.setdefault(item["message_key"], item)
                windows.extend(thread_windows)
                warnings.extend(thread_warnings)
            except DChatClientError as exc:
                warnings.append(f"threads_{exc.kind}")
        result["messages"] = sorted(
            messages.values(),
            key=lambda item: (item.get("occurred_at") or "", item["message_key"]),
        )
        result["windows"] = windows
        result["warnings"].extend(sorted(set(warnings)))
        if warnings:
            result["status"] = "partial"
        return result

    def _split_windows(self, window: TimeWindow) -> List[tuple[datetime, datetime]]:
        pending: List[tuple[datetime, datetime]] = []
        cursor = window.from_utc
        while cursor < window.to_utc:
            end = min(cursor + MAX_SOURCE_WINDOW, window.to_utc)
            pending.append((cursor, end))
            cursor = end
        return pending

    def _collect_messages(
        self,
        raw_messages: Sequence[Mapping[str, Any]],
        messages: Dict[str, Dict[str, Any]],
        warnings: List[str],
        missing_time_count: int,
    ) -> int:
        for raw in raw_messages:
            key = message_key(raw)
            when = occurred_at(raw)
            if not key:
                warnings.append("message_key_missing")
                continue
            if not when:
                missing_time_count += 1
                if missing_time_count <= MAX_MISSING_TIME_DETAILS:
                    warnings.append(
                        "message_time_missing:"
                        f"message_ref={stable_component(key)[:12]}:"
                        f"timestamp_fields={timestamp_field_types(raw)}"
                    )
            messages[key] = {"message_key": key, "occurred_at": when, "payload": dict(raw)}
        return missing_time_count

    def _read_window(self, cid: str, window: TimeWindow) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
        pending = self._split_windows(window)
        messages: Dict[str, Dict[str, Any]] = {}
        windows: List[Dict[str, Any]] = []
        warnings: List[str] = []
        missing_time_count = 0
        while pending:
            start, end = pending.pop(0)
            start_text, end_text = _local(start), _local(end)
            page = list(self.client.dump_messages(cid, start_text, end_text, self.limit))
            windows.append({"from": start_text, "to": end_text, "returned": len(page)})
            if len(page) >= self.limit:
                if end - start <= MIN_SPLIT_WINDOW:
                    warnings.append("range_truncated")
                    continue
                midpoint = start + (end - start) / 2
                pending[0:0] = [(start, midpoint), (midpoint, end)]
                continue
            missing_time_count = self._collect_messages(page, messages, warnings, missing_time_count)
        if missing_time_count > MAX_MISSING_TIME_DETAILS:
            warnings.append(
                "message_time_missing:"
                f"omitted={missing_time_count - MAX_MISSING_TIME_DETAILS}"
            )
        ordered = sorted(messages.values(), key=lambda item: (item.get("occurred_at") or "", item["message_key"]))
        return ordered, windows, sorted(set(warnings))

    def _read_thread_window(
        self, cid: str, window: TimeWindow
    ) -> tuple[List[Dict[str, Any]], List[Dict[str, Any]], List[str]]:
        pending = self._split_windows(window)
        messages: Dict[str, Dict[str, Any]] = {}
        windows: List[Dict[str, Any]] = []
        warnings: List[str] = []
        missing_time_count = 0
        while pending:
            start, end = pending.pop(0)
            start_text, end_text = _local(start), _local(end)
            threads = list(self.client.dump_thread_messages(cid, start_text, end_text, self.limit))
            batch_messages: List[Mapping[str, Any]] = []
            truncated = False
            for thread in threads:
                thread_msgs = thread.get("messages")
                if not isinstance(thread_msgs, list):
                    warnings.append("threads_unsupported_payload")
                    continue
                valid_msgs = [item for item in thread_msgs if isinstance(item, Mapping)]
                if len(valid_msgs) != len(thread_msgs):
                    warnings.append("threads_unsupported_payload")
                count = thread.get("message_count")
                if len(valid_msgs) >= self.limit or (
                    isinstance(count, int) and not isinstance(count, bool) and count >= self.limit
                ):
                    truncated = True
                batch_messages.extend(valid_msgs)
            windows.append({
                "from": start_text,
                "to": end_text,
                "returned": len(batch_messages),
                "threads": len(threads),
                "strategy": "threads",
            })
            if truncated:
                if end - start <= MIN_SPLIT_WINDOW:
                    warnings.append("threads_range_truncated")
                    continue
                midpoint = start + (end - start) / 2
                pending[0:0] = [(start, midpoint), (midpoint, end)]
                continue
            missing_time_count = self._collect_messages(
                batch_messages, messages, warnings, missing_time_count
            )
        if missing_time_count > MAX_MISSING_TIME_DETAILS:
            warnings.append(
                "message_time_missing:"
                f"omitted={missing_time_count - MAX_MISSING_TIME_DETAILS}"
            )
        ordered = sorted(messages.values(), key=lambda item: (item.get("occurred_at") or "", item["message_key"]))
        return ordered, windows, sorted(set(warnings))
