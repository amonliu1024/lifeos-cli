"""Deterministic discovery and checkpointing for Codex rollout JSONL."""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional

from .core import AdapterResult, adapter_cache_generation
from .evidence import is_zstd_name, zstd_available
from .responses import (
    SourceProfile,
    build_session_document,
    normalize_sessions,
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


@dataclass
class _FileRead:
    path: Path
    locator: str
    records: List[Mapping[str, Any]]
    complete_offset: int
    last_hash: Optional[str]
    min_timestamp_ms: Optional[int]
    max_timestamp_ms: Optional[int]
    thread_ids: List[str]
    incomplete_tail: bool
    malformed: bool
    tail_offset: Optional[int]


# A rollout cannot hold events of a window it ended before or started after.
# Its modification time is the last event time truncated to the second, and
# its file name carries the start time in the machine's local zone (both
# observed on the local corpus, local zones at most 8 h from UTC).  A day of
# margin absorbs any zone and clock adjustment, at the cost of a few reads.
_WINDOW_MARGIN_MS = 24 * 60 * 60 * 1000
_NAMED_START = re.compile(r"rollout-(\d{4})-(\d{2})-(\d{2})T(\d{2})-(\d{2})-(\d{2})-")


def _named_start_ms(path: Path) -> Optional[int]:
    match = _NAMED_START.match(path.name)
    if match is None:
        return None
    try:
        started = datetime(*(int(part) for part in match.groups()), tzinfo=timezone.utc)
    except ValueError:
        return None
    return int(started.timestamp() * 1000)


def _outside_window(path: Path, stat: os.stat_result, from_ms: int, to_ms: int) -> bool:
    if stat.st_mtime_ns // 1_000_000 < from_ms - _WINDOW_MARGIN_MS:
        return True
    started = _named_start_ms(path)
    return started is not None and started - _WINDOW_MARGIN_MS >= to_ms


def _relative_locator(root: Path, path: Path) -> str:
    """Stable identity of one rollout, whether or not Codex has compressed it.

    Codex compresses a finished ``rollout-*.jsonl`` in place into
    ``rollout-*.jsonl.zst``; the locator keeps naming the uncompressed file so
    checkpoints and evidence references survive the compression.
    """
    locator = relative_locator(root, path)
    return locator[: -len(".zst")] if locator.endswith(".jsonl.zst") else locator


# Pure noise records that can contain tens of megabytes (e.g. ``compacted``
# snapshots or ``reasoning`` traces) and are never read beyond counting noise.
# ``task_started`` is deliberately excluded because it carries ``turn_id``.
_SLIM_NOISE_TYPES = frozenset(
    {
        "compacted",
        "compaction",
        "context_compacted",
        "reasoning",
        "agent_reasoning",
        "token_count",
        "token_usage_record",
        "world_state",
        "thread_settings_applied",
        "sub_agent_activity",
        "rate_limits",
    }
)
_MEDIA_BLOCK_TYPES = frozenset({"input_image", "image", "image_url", "audio", "video", "file"})
_TOOL_OUTPUT_TYPES = frozenset(
    {
        "custom_tool_call_output",
        "function_call_output",
        "tool_result",
        "tool_output",
        "exec_command_output",
        "exec_command_end",
        "shell_output",
        "command_execution_output",
    }
)
_TRACKED_COMPLETED_ITEMS = frozenset({"CommandExecution", "FileChange", "McpToolCall"})
_SLIM_TEXT_LIMIT = 16_384
_SLIM_EDGE_CHARS = 4_096
_FAST_SKIP_MIN_BYTES = 65_536
_FAST_COMPACTED_TYPE_RE = re.compile(rb'"type"\s*:\s*"(compacted|compaction|context_compacted)"')
_FAST_TIMESTAMP_RE = re.compile(rb'"timestamp"\s*:\s*"([^"]+)"')


def _fast_skip_codex_line(stripped: bytes) -> Optional[Mapping[str, Any]]:
    """Skip JSON-decoding multi-megabyte ``compacted`` snapshot lines."""

    if len(stripped) < _FAST_SKIP_MIN_BYTES:
        return None
    head = stripped[:512]
    payload_pos = head.find(b'"payload"')
    header = head if payload_pos < 0 else head[:payload_pos]
    type_match = _FAST_COMPACTED_TYPE_RE.search(header)
    if type_match is None:
        return None
    ts_match = _FAST_TIMESTAMP_RE.search(header)
    record_type = type_match.group(1).decode("ascii")
    out: Dict[str, Any] = {
        "type": record_type,
        "payload": {"type": record_type, "trimmed_bytes": len(stripped)},
    }
    if ts_match is not None:
        out["timestamp"] = ts_match.group(1).decode("ascii", errors="ignore")
    return out


def _slim_large_str(text: str) -> str:
    if len(text) <= _SLIM_TEXT_LIMIT:
        return text
    stripped = text.lstrip()
    if stripped.startswith("{"):
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, Mapping):
            slimmed = _slim_mapping_blobs(parsed)
            return json.dumps(slimmed, ensure_ascii=False, separators=(",", ":"))
    return text[:_SLIM_EDGE_CHARS] + "\n...[trimmed]...\n" + text[-_SLIM_EDGE_CHARS:]


def _slim_content_blocks(value: Any) -> Any:
    if isinstance(value, str):
        return _slim_large_str(value)
    if not isinstance(value, list):
        return value
    out: List[Any] = []
    for block in value:
        if isinstance(block, Mapping):
            btype = str(block.get("type") or "").lower()
            if btype in _MEDIA_BLOCK_TYPES:
                out.append({"type": block.get("type")})
                continue
            if any(isinstance(v, str) and len(v) > _SLIM_TEXT_LIMIT for v in block.values()):
                out.append({k: _slim_large_str(v) if isinstance(v, str) else v for k, v in block.items()})
                continue
        out.append(block)
    return out


def _slim_mapping_blobs(mapping: Mapping[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for key, value in mapping.items():
        if key == "changes" and isinstance(value, list):
            # FileChange diffs can be tens of megabytes; only path & kind are read.
            slim_changes: List[Any] = []
            for change in value:
                if isinstance(change, Mapping):
                    slim_change = {k: v for k, v in change.items() if k != "diff"}
                    slim_changes.append(slim_change)
                else:
                    slim_changes.append(change)
            out[key] = slim_changes
        elif isinstance(value, str) and len(value) > _SLIM_TEXT_LIMIT:
            out[key] = _slim_large_str(value)
        elif isinstance(value, list) and key in {"content", "output", "result"}:
            out[key] = _slim_content_blocks(value)
        elif isinstance(value, Mapping) and key in {"output", "result", "details", "metadata", "arguments"}:
            out[key] = _slim_mapping_blobs(value)
        else:
            out[key] = value
    return out


def _codex_needs_evidence(decoded: Mapping[str, Any]) -> bool:
    outer = str(decoded.get("type") or "").lower()
    if outer in _SLIM_NOISE_TYPES:
        return False
    payload = decoded.get("payload")
    inner = str(payload.get("type") or "").lower() if isinstance(payload, Mapping) else ""
    if inner in _SLIM_NOISE_TYPES:
        return False
    if inner == "item_completed" and isinstance(payload, Mapping):
        item = payload.get("item")
        if not isinstance(item, Mapping) or str(item.get("type") or "") not in _TRACKED_COMPLETED_ITEMS:
            return False
    return True


def _slim_codex_record(decoded: Mapping[str, Any]) -> Mapping[str, Any]:
    """Drop multi-megabyte noise/media/stdout blobs during streaming read.

    Evidence offsets and SHA-256 digests are computed from the untouched raw
    line before slimming, so ``sessions show --evidence-ref`` stays exact.
    """

    outer = str(decoded.get("type") or "").lower()
    payload = decoded.get("payload")
    inner = str(payload.get("type") or "").lower() if isinstance(payload, Mapping) else ""
    if outer in _SLIM_NOISE_TYPES or inner in _SLIM_NOISE_TYPES:
        slim: Dict[str, Any] = {"timestamp": decoded.get("timestamp"), "type": decoded.get("type")}
        if decoded.get("id") is not None:
            slim["id"] = decoded["id"]
        if isinstance(payload, Mapping):
            slim_pl: Dict[str, Any] = {}
            for keep_key in ("type", "id", "turn_id"):
                if payload.get(keep_key) is not None:
                    slim_pl[keep_key] = payload[keep_key]
            if slim_pl:
                slim["payload"] = slim_pl
        return slim
    if not isinstance(payload, Mapping):
        return decoded
    if inner == "item_completed":
        item = payload.get("item")
        item_type = str(item.get("type") or "") if isinstance(item, Mapping) else ""
        if item_type not in _TRACKED_COMPLETED_ITEMS:
            slim_item_stub: Dict[str, Any] = {"type": item_type}
            if isinstance(item, Mapping) and item.get("id") is not None:
                slim_item_stub["id"] = item["id"]
            slim_payload: Dict[str, Any] = {"type": "item_completed", "item": slim_item_stub}
            if payload.get("turn_id") is not None:
                slim_payload["turn_id"] = payload.get("turn_id")
            if payload.get("id") is not None:
                slim_payload["id"] = payload.get("id")
            return {"timestamp": decoded.get("timestamp"), "type": decoded.get("type"), "payload": slim_payload}
        slim_item = _slim_mapping_blobs(item)  # type: ignore[arg-type]
        return {**decoded, "payload": {**payload, "item": slim_item}}
    if inner == "message" and isinstance(payload.get("content"), list):
        content = payload["content"]
        if any(
            isinstance(block, Mapping) and str(block.get("type") or "").lower() in _MEDIA_BLOCK_TYPES
            for block in content
        ):
            return {**decoded, "payload": {**payload, "content": _slim_content_blocks(content)}}
    if inner in _TOOL_OUTPUT_TYPES or outer in _TOOL_OUTPUT_TYPES:
        return {**decoded, "payload": _slim_mapping_blobs(payload)}
    return decoded


def _read_jsonl(path: Path, root: Path) -> _FileRead:
    locator = _relative_locator(root, path)
    scanned = read_jsonl_records(
        path,
        locator,
        allow_zstd=True,
        slim_record=_slim_codex_record,
        evidence_filter=_codex_needs_evidence,
        fast_skip_line=_fast_skip_codex_line,
    )
    thread_ids: List[str] = []
    for decoded in scanned.records:
        thread = thread_from_record(decoded, payload_of(decoded), "")
        if thread and thread not in thread_ids:
            thread_ids.append(thread)
    return _FileRead(
        path=path,
        locator=locator,
        records=scanned.records,
        complete_offset=scanned.complete_offset,
        last_hash=scanned.last_hash,
        min_timestamp_ms=scanned.min_timestamp_ms,
        max_timestamp_ms=scanned.max_timestamp_ms,
        thread_ids=thread_ids,
        incomplete_tail=scanned.incomplete_tail,
        malformed=scanned.malformed,
        tail_offset=scanned.tail_offset,
    )


class CodexAdapter:
    """Read active and archived Codex files and delegate turn parsing."""

    name = "codex"
    # Bumped only for Codex-specific parsing changes. Shared extraction and
    # Slice Schema revisions enter the composed checkpoint generation below.
    adapter_version = "3"
    source_format = "codex-responses-jsonl"

    @property
    def cache_generation(self) -> str:
        return adapter_cache_generation(self.name, self.adapter_version)

    def __init__(self, root: Optional[os.PathLike[str] | str] = None):
        self.root = Path(root).expanduser() if root is not None else Path.home() / ".codex"

    def _files(self) -> List[Path]:
        paths: List[Path] = []
        for base_name in ("sessions", "archived_sessions"):
            base = self.root / base_name
            if not base.exists():
                continue
            # Uncompressed first: while both forms exist, the plain file wins.
            paths.extend(path for path in base.rglob("rollout-*.jsonl") if path.is_file())
            paths.extend(path for path in base.rglob("rollout-*.jsonl.zst") if path.is_file())
        unique: Dict[str, Path] = {}
        seen: set[str] = set()
        for path in paths:
            try:
                key = str(path.resolve())
            except OSError:
                key = str(path)
            locator = _relative_locator(self.root, path)
            if key in seen or locator in unique:
                continue
            seen.add(key)
            unique[locator] = path
        return [unique[locator] for locator in sorted(unique)]

    def scan(self, request: Any) -> AdapterResult:
        bounds, invalid = validate_scan_window(
            request,
            self.name,
            message="Codex scan requires a UTC TimeWindow with from_ms and to_ms",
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
                checkpoint=previous_checkpoint,
                error={
                    "code": "source_unavailable",
                    "source": self.name,
                    "message": "Codex sessions directory is unavailable",
                },
                stats={"files_examined": 0, "records_examined": 0, "slices": 0},
            )

        includes = [str(value) for value in request.includes]
        global_warnings: List[str] = []
        file_reads: List[_FileRead] = []
        skipped_files = 0
        all_paths = self._files()
        compressed_unread = 0
        if not zstd_available():
            compressed_unread = sum(1 for path in all_paths if is_zstd_name(path.name))
            if compressed_unread:
                # Not silently zero: the scan says how many sessions it could not open.
                all_paths = [path for path in all_paths if not is_zstd_name(path.name)]
                global_warnings.append(f"compressed_unreadable:zstd_missing:{compressed_unread}")

        file_map = {_relative_locator(self.root, path): path for path in all_paths}
        expected_scope = {"from_ms": from_ms, "to_ms": to_ms, "includes": sorted(includes)}
        reused = try_reuse_checkpoint(
            previous_checkpoint=previous_checkpoint,
            source=self.name,
            adapter_version=self.adapter_version,
            cache_generation=self.cache_generation,
            expected_scope=expected_scope,
            file_paths=file_map,
            extra_stats={
                "records_deduplicated": 0,
                "known_noise_records": 0,
                "compressed_unread": compressed_unread,
            },
        )
        if reused is not None:
            return reused

        previous_files = previous_checkpoint.get("files", {})
        if not isinstance(previous_files, Mapping) or previous_checkpoint.get("cache_generation") != self.cache_generation:
            previous_files = {}

        checkpoint_files: Dict[str, Dict[str, Any]] = {}
        for locator, path in file_map.items():
            previous_entry = previous_files.get(locator)
            if isinstance(previous_entry, Mapping) and can_skip_unchanged_file(
                path, previous_entry, from_ms, to_ms
            ):
                checkpoint_files[locator] = dict(previous_entry)
                skipped_files += 1
                continue
            try:
                before = path.stat()
            except OSError as exc:
                global_warnings.append(f"stat_error:{locator}:{type(exc).__name__}")
                continue
            if _outside_window(path, before, from_ms, to_ms):
                checkpoint_files[locator] = {
                    "locator": locator,
                    "size": before.st_size,
                    "mtime_ns": before.st_mtime_ns,
                    "ctime_ns": before.st_ctime_ns,
                    "inode": before.st_ino,
                    "unread_outside_window": True,
                }
                skipped_files += 1
                continue
            try:
                read = _read_jsonl(path, self.root)
                entry_stats = stat_fields(path)
            except OSError as exc:
                global_warnings.append(f"read_error:{locator}:{type(exc).__name__}")
                continue
            file_reads.append(read)
            file_entry: Dict[str, Any] = {
                "locator": read.locator,
                **entry_stats,
                "threads": read.thread_ids,
                "last_complete_offset": read.complete_offset,
                "last_complete_record_hash": read.last_hash,
                "first_event_ms": read.min_timestamp_ms,
                "last_event_ms": read.max_timestamp_ms,
                "incomplete_tail": read.incomplete_tail,
                "malformed": read.malformed,
            }
            if read.incomplete_tail:
                file_entry["incomplete_tail_offset"] = read.tail_offset
                global_warnings.append(f"incomplete_tail:{read.locator}")
            if read.malformed:
                global_warnings.append(f"malformed_record:{read.locator}")
            checkpoint_files[read.locator] = file_entry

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
                context_only_turn_prefixes=("external-import-turn-",),
            ),
            includes=includes,
        )
        global_warnings.extend(normalized.warnings)
        slices = list(normalized.slices)
        omissions = list(normalized.omissions)
        status = "complete"
        if global_warnings or any(item.get("content_completeness") != "complete" for item in slices):
            status = "partial"
        if not slices and any(item.startswith("read_error:") for item in global_warnings):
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
                value.startswith(("read_error:", "stat_error:")) for value in dedup_warnings
            ),
        )
        return AdapterResult(
            source=self.name,
            status=status,
            slices=slices,
            omissions=omissions,
            checkpoint=checkpoint,
            warnings=dedup_warnings,
            stats={
                "files_examined": len(all_paths),
                "files_read": len(file_reads),
                "files_skipped": skipped_files,
                "compressed_unread": compressed_unread,
                **normalized.stats,
                "slices": len(slices),
                "active_files": sum(
                    1 for locator in file_map if not locator.startswith("archived_sessions/")
                ),
                "archived_files": sum(
                    1 for locator in file_map if locator.startswith("archived_sessions/")
                ),
            },
        )


__all__ = ["CodexAdapter"]
