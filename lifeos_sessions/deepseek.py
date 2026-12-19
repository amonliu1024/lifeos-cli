"""Deterministic discovery and checkpointing for DeepSeek harness session logs.

Sessions live under ``~/.dsh/sessions`` as one directory per session named
``session-<uuid>`` containing a single ``session.jsonl.zstd`` file.  Each line
is one event record with ``type``, ``seq``, ``time`` (epoch milliseconds) and
a ``data`` payload.  File discovery, partial-tail handling, checkpointing and
turn normalization reuse the shared machinery in ``scan_io.py`` and
``responses.py``.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .core import AdapterResult, adapter_cache_generation, canonical_json
from .evidence import zstd_available
from .responses import (
    SourceProfile,
    build_session_document,
    clean_text,
    iso_from_ms,
    normalize_sessions,
    parse_timestamp,
    payload_of,
    thread_from_record,
)
from .scan_io import (
    can_skip_unchanged_file,
    checkpoint_payload,
    read_jsonl_records,
    relative_locator,
    stat_fields,
    try_reuse_checkpoint,
    validate_scan_window,
)


# Event types that are pure harness protocol or streaming internals: they
# never carry evidence and only inflate the noise counts if classified
# individually.
_DEEPSEEK_NOISE_TYPES = frozenset(
    {
        # Session bootstrap and policy declarations.
        "permission/preset",
        "sandbox/mode",
        "approval/policy",
        "request/header",
        "request/context",
        # Streaming fragments; the assembled messages are read instead.
        "assistant/chunk",
        "text-chunks",
        "reasoning-chunks",
        "tool-call-chunks",
        # Inbox bookkeeping duplicated by user/message and assistant/message.
        "agent/inbox/spliced",
        # Derived title events; the title is kept as conversation metadata.
        "session/title-llm-request",
    }
)
_WRITE_TOOLS = frozenset({
    "write", "edit", "write_file", "edit_file", "create_file",
    "apply_patch", "patch", "multiedit", "str_replace_editor",
})
_ABORT_END_REASONS = frozenset({
    "cancelled", "canceled", "aborted", "interrupted",
    "user_cancelled", "user_canceled", "user_aborted",
})


@dataclass
class _FileRead:
    path: Path
    locator: str
    records: List[Mapping[str, Any]]
    last_hash: Optional[str]
    min_timestamp_ms: Optional[int]
    max_timestamp_ms: Optional[int]
    thread_ids: List[str]
    incomplete_tail: bool
    malformed: bool
    dropped_noise: int = 0


def _deepseek_timestamp(record: Mapping[str, Any]) -> Optional[int]:
    raw = record.get("time") if "time" in record else record.get("timestamp")
    if raw is None:
        raw = record.get("createdAt")
    return parse_timestamp(raw)


def _changed_targets_from_tool(name: Any, arguments: Any) -> List[str]:
    tool_name = str(name or "").strip().lower()
    if tool_name not in _WRITE_TOOLS:
        return []
    parsed = arguments
    if isinstance(parsed, str) and parsed.lstrip().startswith("{"):
        try:
            parsed = json.loads(parsed)
        except (TypeError, ValueError):
            return []
    if not isinstance(parsed, Mapping):
        return []
    targets: List[str] = []
    for key in ("file_path", "path", "file", "filename", "target"):
        value = clean_text(parsed.get(key))
        if value and value not in targets:
            targets.append(value)
    return targets


def _project_record(record: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """Project one .dsh event onto the Responses-shaped record contract.

    Known streaming/protocol noise is dropped early so large sessions stay
    fast, while any *unknown* event type is forwarded so ``normalize_sessions``
    reports format drift instead of silently discarding it.
    """

    outer_type = str(record.get("type", "")).strip()
    if outer_type in _DEEPSEEK_NOISE_TYPES:
        return None
    data = record.get("data")
    payload: Dict[str, Any] = dict(data) if isinstance(data, Mapping) else {}
    timestamp = iso_from_ms(_deepseek_timestamp(record))
    turn = payload.get("turn", record.get("turn"))
    if isinstance(turn, int) or (isinstance(turn, str) and turn.isdigit()):
        turn = f"turn-{turn}"
    elif turn is not None:
        turn = str(turn)

    if outer_type == "session":
        return {
            "timestamp": timestamp,
            "type": "session_meta",
            "payload": {"id": record.get("id"), "cwd": record.get("cwd")},
        }
    if outer_type == "session/title":
        title = payload.get("title")
        if not isinstance(title, str) or not title.strip():
            return None
        return {
            "timestamp": timestamp,
            "type": "event_msg",
            "payload": {"type": "thread_name_updated", "thread_name": title},
        }
    if outer_type == "user/message":
        payload_out: Dict[str, Any] = {
            "role": "user",
            "content": payload.get("content"),
        }
        if payload.get("id") is not None:
            payload_out["id"] = payload["id"]
        if turn is not None:
            payload_out["turn_id"] = turn
        return {"timestamp": timestamp, "type": "message", "payload": payload_out}
    if outer_type == "assistant/message":
        message = payload.get("message")
        content = message.get("content") if isinstance(message, Mapping) else payload.get("content")
        # Keep only spoken text; reasoning and tool-call blocks are summarised
        # from the dedicated tool events instead of quoted here.
        if isinstance(content, list):
            content = [
                item
                for item in content
                if isinstance(item, Mapping) and item.get("type") in {"text", "output_text"}
            ]
        if not content:
            return None
        payload_out = {"role": "assistant", "content": content, "phase": "final"}
        source = payload.get("source") if isinstance(payload.get("source"), Mapping) else {}
        if isinstance(message, Mapping) and message.get("id") is not None:
            payload_out["id"] = message["id"]
        if source.get("model") is not None:
            payload_out["model"] = source["model"]
        if turn is not None:
            payload_out["turn_id"] = turn
        return {"timestamp": timestamp, "type": "message", "payload": payload_out}
    if outer_type in {"tool/call", "tool/result"}:
        payload_out = {"type": "tool_call" if outer_type == "tool/call" else "tool_result_output"}
        if turn is not None:
            payload_out["turn_id"] = turn
        if payload.get("callId") is not None:
            payload_out["call_id"] = payload["callId"]
        message = payload.get("message") if "message" in payload else payload
        if isinstance(message, Mapping):
            if message.get("name") is not None:
                payload_out["name"] = message["name"]
            arguments = message.get("arguments")
            if isinstance(arguments, str):
                payload_out["input"] = arguments
            elif arguments is not None:
                payload_out["input"] = canonical_json(arguments)
            if outer_type == "tool/call":
                changed = _changed_targets_from_tool(message.get("name"), arguments)
                if changed:
                    payload_out["changed_targets"] = changed
            if message.get("id") is not None:
                payload_out["id"] = message["id"]
                if outer_type == "tool/call":
                    payload_out.setdefault("call_id", message["id"])
            if isinstance(message.get("source"), Mapping) and message["source"].get("callId") is not None:
                payload_out["call_id"] = message["source"]["callId"]
            if "callId" in payload:
                payload_out["call_id"] = payload["callId"]
            if outer_type == "tool/result":
                payload_out["type"] = "tool_result_output"
                blocks = message.get("content")
                if isinstance(blocks, list):
                    texts = []
                    failed = False
                    for block in blocks:
                        if not isinstance(block, Mapping):
                            continue
                        if block.get("isError"):
                            failed = True
                        for part in block.get("content") or []:
                            if isinstance(part, Mapping) and part.get("type") == "text":
                                texts.append(clean_text(part.get("text")))
                    payload_out["isError"] = failed
                    if texts:
                        payload_out["message"] = "\n".join(texts)
                        payload_out["output"] = [{"type": "text", "text": text} for text in texts]
        return {"timestamp": timestamp, "type": "response_item", "payload": payload_out}
    if outer_type in {"turn/start", "turn/end"}:
        if outer_type == "turn/end":
            reason = payload.get("reason")
            kind = str(reason.get("kind") if isinstance(reason, Mapping) else reason or "").strip().lower()
            if kind in _ABORT_END_REASONS:
                abort_payload: Dict[str, Any] = {"type": "turn_aborted", "reason": kind}
                if turn is not None:
                    abort_payload["turn_id"] = turn
                return {"timestamp": timestamp, "type": "event_msg", "payload": abort_payload}
            payload_out = {"type": "turn_context", "turn_id": turn}
            if kind:
                payload_out["turn_end_reason"] = kind
            return {"timestamp": timestamp, "type": "turn_context", "payload": payload_out}
        return {"timestamp": timestamp, "type": "turn_context", "payload": {"type": "turn_context", "turn_id": turn}}
    # Preserve unknown event types so ``normalize_sessions`` surfaces format drift.
    unknown_payload: Dict[str, Any] = {"type": outer_type or "deepseek_unknown"}
    if turn is not None:
        unknown_payload["turn_id"] = turn
    return {"timestamp": timestamp, "type": outer_type or "deepseek_unknown", "payload": unknown_payload}


class DeepseekAdapter:
    """Read DeepSeek harness session archives and delegate turn parsing."""

    name = "deepseek"
    adapter_version = "2"
    source_format = "deepseek-dsh-session-jsonl-zstd"

    @property
    def cache_generation(self) -> str:
        return adapter_cache_generation(self.name, self.adapter_version)

    def __init__(self, root: Optional[os.PathLike[str] | str] = None):
        self.root = Path(root).expanduser() if root is not None else Path.home() / ".dsh" / "sessions"

    def _files(self) -> List[Path]:
        if not self.root.is_dir():
            return []
        paths = [
            path
            for path in self.root.rglob("session.jsonl.zstd")
            if path.is_file()
        ]
        unique: Dict[str, Path] = {}
        for path in paths:
            try:
                key = str(path.resolve())
            except OSError:
                key = str(path)
            unique.setdefault(key, path)
        return sorted(unique.values(), key=lambda path: relative_locator(self.root, path))

    def _read(self, path: Path, locator: str, warnings: List[str]) -> Optional[_FileRead]:
        try:
            scanned = read_jsonl_records(
                path,
                locator,
                timestamp_fn=_deepseek_timestamp,
                allow_zstd=True,
            )
        except (OSError, ValueError) as exc:
            warnings.append(f"read_error:{locator}:{type(exc).__name__}")
            return None
        if not scanned.records:
            warnings.append(f"malformed_record:{locator}")
            return _FileRead(
                path=path,
                locator=locator,
                records=[],
                last_hash=None,
                min_timestamp_ms=None,
                max_timestamp_ms=None,
                thread_ids=[],
                incomplete_tail=False,
                malformed=True,
            )
        projected: List[Mapping[str, Any]] = []
        dropped_noise = 0
        thread_ids: List[str] = []
        for record in scanned.records:
            if str(record.get("type", "")).strip() in _DEEPSEEK_NOISE_TYPES:
                dropped_noise += 1
                continue
            projected_record = _project_record(record)
            if projected_record is None:
                continue
            entry = {**projected_record, "_evidence_record": record["_evidence_record"]}
            projected.append(entry)
            thread = thread_from_record(entry, payload_of(entry), "")
            if thread and thread not in thread_ids:
                thread_ids.append(thread)
        if scanned.malformed:
            warnings.append(f"malformed_record:{locator}")
        if scanned.incomplete_tail:
            warnings.append(f"incomplete_tail:{locator}")
        return _FileRead(
            path=path,
            locator=locator,
            records=projected,
            last_hash=scanned.last_hash,
            min_timestamp_ms=scanned.min_timestamp_ms,
            max_timestamp_ms=scanned.max_timestamp_ms,
            thread_ids=thread_ids,
            incomplete_tail=scanned.incomplete_tail,
            malformed=scanned.malformed,
            dropped_noise=dropped_noise,
        )

    def _checkpoint_entry(self, read: _FileRead) -> Dict[str, Any]:
        return {
            "locator": read.locator,
            **stat_fields(read.path),
            "threads": read.thread_ids,
            "last_hash": read.last_hash,
            "first_event_ms": read.min_timestamp_ms,
            "last_event_ms": read.max_timestamp_ms,
            "incomplete_tail": read.incomplete_tail,
            "malformed": read.malformed,
        }

    def scan(self, request: Any) -> AdapterResult:
        bounds, invalid = validate_scan_window(
            request,
            self.name,
            message="DeepSeek scan requires a UTC TimeWindow with from_ms and to_ms",
        )
        if invalid is not None or bounds is None:
            return invalid  # type: ignore[return-value]
        from_ms, to_ms = bounds
        previous_checkpoint = getattr(request, "checkpoint", None)
        previous_checkpoint = previous_checkpoint if isinstance(previous_checkpoint, Mapping) else {}
        if not self.root.exists() or not self.root.is_dir():
            return AdapterResult(
                source=self.name,
                status="failed",
                checkpoint=previous_checkpoint or None,
                error={
                    "code": "source_unavailable",
                    "source": self.name,
                    "message": "DeepSeek sessions directory is unavailable",
                },
                stats={"files_examined": 0, "records_examined": 0, "slices": 0},
            )

        includes = [str(value) for value in request.includes]
        global_warnings: List[str] = []
        all_paths = self._files()
        if all_paths and not zstd_available():
            return AdapterResult(
                source=self.name,
                status="failed",
                checkpoint=previous_checkpoint or None,
                error={
                    "code": "zstd_missing",
                    "source": self.name,
                    "message": "zstd CLI is required to read DeepSeek sessions",
                },
                stats={"files_examined": len(all_paths), "records_examined": 0, "slices": 0},
            )

        file_map = {relative_locator(self.root, path): path for path in all_paths}
        expected_scope = {"from_ms": from_ms, "to_ms": to_ms, "includes": sorted(includes)}
        reused = try_reuse_checkpoint(
            previous_checkpoint=previous_checkpoint,
            source=self.name,
            adapter_version=self.adapter_version,
            cache_generation=self.cache_generation,
            expected_scope=expected_scope,
            file_paths=file_map,
            extra_stats={"records_deduplicated": 0, "known_noise_records": 0},
        )
        if reused is not None:
            return reused

        previous_files = previous_checkpoint.get("files", {})
        if not isinstance(previous_files, Mapping) or previous_checkpoint.get("cache_generation") != self.cache_generation:
            previous_files = {}

        checkpoint_files: Dict[str, Dict[str, Any]] = {}
        file_reads: List[_FileRead] = []
        skipped_files = 0
        files_read = 0
        dropped_noise_total = 0
        for locator, path in file_map.items():
            previous_entry = previous_files.get(locator)
            if isinstance(previous_entry, Mapping) and can_skip_unchanged_file(
                path, previous_entry, from_ms, to_ms
            ):
                checkpoint_files[locator] = dict(previous_entry)
                skipped_files += 1
                continue
            read = self._read(path, locator, global_warnings)
            if read is None:
                continue
            try:
                checkpoint_files[locator] = self._checkpoint_entry(read)
            except OSError as exc:
                global_warnings.append(f"stat_error:{locator}:{type(exc).__name__}")
                continue
            files_read += 1
            dropped_noise_total += read.dropped_noise
            if (
                read.min_timestamp_ms is not None
                and read.max_timestamp_ms is not None
                and (read.max_timestamp_ms < from_ms or read.min_timestamp_ms >= to_ms)
            ):
                continue
            file_reads.append(read)

        documents = [
            build_session_document(
                source=self.name,
                locator=read.locator,
                records=read.records,
                incomplete_tail=read.incomplete_tail,
                malformed=read.malformed,
            )
            for read in file_reads
        ]
        normalized = normalize_sessions(
            documents,
            request.window,
            SourceProfile(
                self.name,
                self.adapter_version,
                extra_noise_types=_DEEPSEEK_NOISE_TYPES,
                include_incomplete_tail_warning=True,
            ),
            includes=includes,
        )
        global_warnings.extend(normalized.warnings)
        slices = list(normalized.slices)
        omissions = list(normalized.omissions)
        status = "complete"
        if global_warnings or any(item.get("content_completeness") != "complete" for item in slices):
            status = "partial"
        if not slices and any(value.startswith("read_error:") for value in global_warnings):
            status = "failed"
        dedup_warnings = list(dict.fromkeys(global_warnings))
        checkpoint = checkpoint_payload(
            source=self.name,
            adapter_version=self.adapter_version,
            cache_generation=self.cache_generation,
            files=checkpoint_files,
            scope=expected_scope,
            status=status,
            slices=slices,
            omissions=omissions,
            warnings=dedup_warnings,
            cacheable=not any(
                value.startswith(("read_error:", "stat_error:", "incomplete_tail:", "malformed_record:"))
                for value in dedup_warnings
            ),
        )
        stats = {
            "files_examined": len(all_paths),
            "files_read": files_read,
            "files_skipped": skipped_files,
            **normalized.stats,
            "slices": len(slices),
        }
        stats["known_noise_records"] = int(stats.get("known_noise_records", 0)) + dropped_noise_total
        return AdapterResult(
            source=self.name,
            status=status,
            slices=slices,
            omissions=omissions,
            checkpoint=checkpoint,
            warnings=dedup_warnings,
            stats=stats,
        )


__all__ = ["DeepseekAdapter"]
