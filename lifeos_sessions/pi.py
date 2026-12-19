"""Pi Coding Agent source adapter.

Pi stores one tree-shaped JSONL file per session under
``~/.pi/agent/sessions``.  This adapter owns only source discovery, tree
relations and projection onto the shared Responses-shaped normalizer.  It
never imports Pi, invokes its CLI or reads credentials and settings.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .core import AdapterResult, adapter_cache_generation
from .responses import (
    SourceProfile,
    build_session_document,
    clean_text,
    iso_from_ms,
    normalize_sessions,
    parse_timestamp,
)
from .scan_io import (
    can_skip_unchanged_file,
    checkpoint_payload,
    read_jsonl_records,
    relative_locator,
    sha256_canonical,
    stat_fields,
    try_reuse_checkpoint,
    validate_scan_window,
)


ADAPTER_NAME = "pi"
ADAPTER_VERSION = "2"
SOURCE_FORMAT = "pi-session-jsonl-v2-v3"
_SUPPORTED_SESSION_VERSIONS = {2, 3}
_NOISE_TYPES = frozenset(
    {
        "branch_summary",
        "compaction",
        "custom",
        "custom_message",
        "label",
        "model_change",
        "pi_custom_message",
        "session_info",
        "thinking_level_change",
    }
)
_TOOL_TYPES = frozenset({"pi_bash_execution", "pi_tool_call", "pi_tool_result"})
_TERMINAL_COMPLETE_REASONS = {"stop", "end_turn", "stop_sequence"}
_TERMINAL_PARTIAL_REASONS = {"length", "max_tokens", "error"}
_INTERMEDIATE_REASONS = {"", "toolUse", "tool_use"}


@dataclass
class _FileRead:
    path: Path
    locator: str
    records: List[Mapping[str, Any]]
    projected: List[Mapping[str, Any]]
    last_hash: Optional[str]
    min_timestamp_ms: Optional[int]
    max_timestamp_ms: Optional[int]
    incomplete_tail: bool
    malformed: bool
    projection_warnings: List[str]
    turn_warnings: Dict[str, List[str]]
    turn_quality_flags: Dict[str, List[str]] = field(default_factory=dict)
    turn_partial: set[str] = field(default_factory=set)
    pruned_branches: int = 0


def _text_blocks(value: Any) -> List[Mapping[str, str]]:
    if isinstance(value, str):
        text = clean_text(value)
        return [{"type": "text", "text": text}] if text else []
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        return []
    result: List[Mapping[str, str]] = []
    for item in value:
        if not isinstance(item, Mapping) or str(item.get("type", "")) != "text":
            continue
        text = clean_text(item.get("text"))
        if text:
            result.append({"type": "text", "text": text})
    return result


def _has_image_block(value: Any) -> bool:
    return bool(
        isinstance(value, Sequence)
        and not isinstance(value, (str, bytes, bytearray))
        and any(
            isinstance(item, Mapping) and str(item.get("type") or "") == "image"
            for item in value
        )
    )


def _entry_timestamp(record: Mapping[str, Any]) -> Optional[int]:
    value = parse_timestamp(record.get("timestamp"))
    if value is not None:
        return value
    message = record.get("message")
    if isinstance(message, Mapping):
        return parse_timestamp(message.get("timestamp"))
    return None


def _message_role(record: Mapping[str, Any]) -> str:
    message = record.get("message")
    if not isinstance(message, Mapping):
        return ""
    return str(message.get("role") or "").strip()


def _changed_targets(tool_name: str, arguments: Any) -> List[str]:
    """Project only Pi built-in write targets, never edit bodies."""

    if tool_name.lower() not in {"edit", "write", "write_file", "edit_file", "multiedit"} or not isinstance(arguments, Mapping):
        return []
    path = clean_text(arguments.get("path") or arguments.get("file_path"))
    return [path] if path else []


def _active_branch_ids(
    entries: Sequence[Mapping[str, Any]],
    by_id: Mapping[str, Mapping[str, Any]],
    turn_for: Any,
) -> Tuple[set[str], int]:
    """Keep entries on the active leaf lineage (plus same-turn branch_summary links).

    Rolled-back or abandoned user branches in Pi's ``/tree`` history are not
    ancestors of the active leaf and are excluded so rolled-back prompts and
    errors do not reappear as active turns.
    """

    if not entries:
        return set(), 0
    leaf = entries[-1]
    kept: set[str] = set()
    queue: List[str] = [clean_text(leaf.get("id"))]
    # Walk parentId back to root; when a branch_summary on the active lineage
    # summarises a retry under the *same* user turn, keep that branch's tool
    # evidence as well.
    while queue:
        current_id = queue.pop()
        if not current_id or current_id in kept:
            continue
        node = by_id.get(current_id)
        if node is None:
            continue
        kept.add(current_id)
        parent_id = clean_text(node.get("parentId"))
        if parent_id and parent_id in by_id and parent_id not in kept:
            queue.append(parent_id)
        if str(node.get("type") or "").strip() == "branch_summary":
            from_id = clean_text(node.get("fromId"))
            if from_id and from_id in by_id and from_id not in kept:
                if turn_for(node) and turn_for(node) == turn_for(by_id[from_id]):
                    queue.append(from_id)

    pruned_users = sum(
        1
        for entry in entries
        if entry.get("type") == "message"
        and _message_role(entry) == "user"
        and clean_text(entry.get("id")) not in kept
    )
    return kept, pruned_users


def _project_records(
    records: Sequence[Mapping[str, Any]], locator: str
) -> Tuple[List[Mapping[str, Any]], List[str], Dict[str, List[str]], Dict[str, List[str]], set[str], int]:
    warnings: List[str] = []
    turn_warnings: Dict[str, List[str]] = {}
    turn_quality_flags: Dict[str, List[str]] = {}
    turn_partial: set[str] = set()
    terminal_reasons: Dict[str, str] = {}
    header = next((item for item in records if item.get("type") == "session"), None)
    if header is None:
        warnings.append(f"missing_session_header:{locator}")
        session_id = f"file-{sha256_canonical(locator)[:24]}"
        workspace = None
    else:
        session_id = clean_text(header.get("id")) or f"file-{sha256_canonical(locator)[:24]}"
        workspace = clean_text(header.get("cwd")) or None
        version = header.get("version")
        if version not in _SUPPORTED_SESSION_VERSIONS:
            warnings.append(f"unsupported_session_version:{locator}:{version}")

    entries: List[Mapping[str, Any]] = []
    by_id: Dict[str, Mapping[str, Any]] = {}
    for record in records:
        if record.get("type") == "session":
            continue
        entry_id = clean_text(record.get("id"))
        if not entry_id:
            warnings.append(f"missing_entry_id:{locator}")
            continue
        if entry_id in by_id:
            warnings.append(f"duplicate_entry_id:{locator}:{entry_id}")
            continue
        by_id[entry_id] = record
        entries.append(record)

    turn_cache: Dict[str, Optional[str]] = {}
    relation_warning_keys: set[str] = set()

    def turn_for(entry: Mapping[str, Any]) -> Optional[str]:
        entry_id = clean_text(entry.get("id"))
        if entry_id in turn_cache:
            return turn_cache[entry_id]
        current = entry
        visited: set[str] = set()
        path: List[str] = []
        resolved: Optional[str] = None
        while True:
            current_id = clean_text(current.get("id"))
            if not current_id:
                break
            if current_id in turn_cache:
                resolved = turn_cache[current_id]
                break
            if current_id in visited:
                key = f"parent_cycle:{locator}:{current_id}"
                if key not in relation_warning_keys:
                    warnings.append(key)
                    relation_warning_keys.add(key)
                break
            visited.add(current_id)
            path.append(current_id)
            if current.get("type") == "message" and _message_role(current) == "user":
                resolved = current_id
                break
            parent_id = clean_text(current.get("parentId"))
            if not parent_id:
                break
            parent = by_id.get(parent_id)
            if parent is None:
                key = f"missing_parent:{locator}:{current_id}:{parent_id}"
                if key not in relation_warning_keys:
                    warnings.append(key)
                    relation_warning_keys.add(key)
                break
            current = parent
        for value in path:
            turn_cache[value] = resolved
        return resolved

    active_ids, pruned_branches = _active_branch_ids(entries, by_id, turn_for)
    # Keep session_info title updates regardless of branch position, and prune
    # abandoned message branches.
    active_entries = [
        entry
        for entry in entries
        if str(entry.get("type") or "").strip() == "session_info"
        or clean_text(entry.get("id")) in active_ids
    ]

    projected: List[Mapping[str, Any]] = [
        {
            "timestamp": iso_from_ms(_entry_timestamp(header or {})),
            "type": "session_meta",
            "payload": {
                "id": session_id,
                "session_id": session_id,
                "cwd": workspace,
            },
        }
    ]

    for record in active_entries:
        entry_type = str(record.get("type") or "").strip()
        entry_id = clean_text(record.get("id"))
        timestamp = iso_from_ms(_entry_timestamp(record))
        turn_id = turn_for(record)
        base_payload: Dict[str, Any] = {}
        if turn_id:
            base_payload["turn_id"] = turn_id

        if entry_type == "session_info":
            name = clean_text(record.get("name"))
            if name:
                projected.append(
                    {
                        "timestamp": timestamp,
                        "type": "event_msg",
                        "id": entry_id,
                        "payload": {
                            **base_payload,
                            "type": "thread_name_updated",
                            "thread_name": name,
                        },
                    }
                )
            continue

        if entry_type == "message":
            message = record.get("message")
            if not isinstance(message, Mapping):
                projected.append(
                    {
                        "timestamp": timestamp,
                        "type": "pi_unknown_message",
                        "id": entry_id,
                        "payload": base_payload,
                    }
                )
                continue
            role = _message_role(record)
            if role == "user":
                if turn_id and _has_image_block(message.get("content")):
                    turn_warnings.setdefault(turn_id, []).append("pi_image_content_unparsed")
                    turn_quality_flags.setdefault(turn_id, []).append("has_unparsed_media")
                projected.append(
                    {
                        "timestamp": timestamp,
                        "type": "message",
                        "id": entry_id,
                        "payload": {
                            **base_payload,
                            "role": "user",
                            "content": _text_blocks(message.get("content")),
                        },
                    }
                )
                continue
            if role == "assistant":
                content = message.get("content")
                if turn_id and _has_image_block(content):
                    turn_warnings.setdefault(turn_id, []).append("pi_image_content_unparsed")
                    turn_quality_flags.setdefault(turn_id, []).append("has_unparsed_media")
                text = _text_blocks(content)
                stop_reason = str(message.get("stopReason") or "").strip()
                if text:
                    payload: Dict[str, Any] = {
                        **base_payload,
                        "role": "assistant",
                        "content": text,
                    }
                    if stop_reason in _TERMINAL_COMPLETE_REASONS or stop_reason in {"length", "max_tokens"}:
                        payload["phase"] = "final"
                    projected.append(
                        {
                            "timestamp": timestamp,
                            "type": "message",
                            "id": entry_id,
                            "payload": payload,
                        }
                    )
                if isinstance(content, Sequence) and not isinstance(content, (str, bytes, bytearray)):
                    for index, block in enumerate(content):
                        if not isinstance(block, Mapping) or block.get("type") != "toolCall":
                            continue
                        call_id = clean_text(block.get("id")) or f"{entry_id}-{index}"
                        tool_name = clean_text(block.get("name")) or "tool"
                        arguments = block.get("arguments")
                        projected.append(
                            {
                                "timestamp": timestamp,
                                "type": "message",
                                "id": f"{entry_id}:tool:{call_id}",
                                "payload": {
                                    **base_payload,
                                    "type": "pi_tool_call",
                                    "call_id": call_id,
                                    "name": tool_name,
                                    "input": arguments,
                                    "changed_targets": _changed_targets(tool_name, arguments),
                                },
                            }
                        )
                if stop_reason == "aborted":
                    projected.append(
                        {
                            "timestamp": timestamp,
                            "type": "event_msg",
                            "id": f"{entry_id}:abort",
                            "payload": {
                                **base_payload,
                                "type": "turn_aborted",
                                "reason": "assistant_aborted",
                            },
                        }
                    )
                elif stop_reason == "error":
                    projected.append(
                        {
                            "timestamp": timestamp,
                            "type": "event_msg",
                            "id": f"{entry_id}:error",
                            "payload": {
                                **base_payload,
                                "type": "error",
                                "message": clean_text(message.get("errorMessage")) or "assistant error",
                            },
                        }
                    )
                if turn_id and stop_reason not in _INTERMEDIATE_REASONS:
                    terminal_reasons[turn_id] = stop_reason
                continue
            if role == "toolResult":
                details = message.get("details")
                is_error = message.get("isError") is True
                payload = {
                    **base_payload,
                    "type": "pi_tool_result",
                    "call_id": clean_text(message.get("toolCallId")) or None,
                    "name": clean_text(message.get("toolName")) or "tool",
                    "isError": is_error,
                    "output": _text_blocks(message.get("content")),
                    "details": details if isinstance(details, (Mapping, list, tuple)) else None,
                }
                if is_error:
                    payload["status"] = "error"
                    payload["error"] = f"{payload['name']} failed"
                projected.append(
                    {
                        "timestamp": timestamp,
                        "type": "message",
                        "id": entry_id,
                        "payload": payload,
                    }
                )
                continue
            if role == "bashExecution":
                # Pi can run a direct ``!`` shell command before any user
                # message.  The Sessions contract is Agent Turn evidence, so
                # an unowned shell action must not invent a synthetic Turn.
                if not turn_id:
                    continue
                exit_code = message.get("exitCode")
                cancelled = message.get("cancelled") is True
                projected.append(
                    {
                        "timestamp": timestamp,
                        "type": "message",
                        "id": entry_id,
                        "payload": {
                            **base_payload,
                            "type": "pi_bash_execution",
                            "name": "bash",
                            "input": {"command": message.get("command")},
                            "exit_code": exit_code,
                            "status": "error" if cancelled or exit_code not in (None, 0, "0") else "complete",
                            "error": "bash execution cancelled" if cancelled else None,
                        },
                    }
                )
                continue
            if role in {"branchSummary", "compactionSummary", "custom", "hookMessage"}:
                projected.append(
                    {
                        "timestamp": timestamp,
                        "type": "message",
                        "id": entry_id,
                        "payload": {**base_payload, "type": "pi_custom_message"},
                    }
                )
                continue
            projected.append(
                {
                    "timestamp": timestamp,
                    "type": "pi_unknown_message_role",
                    "id": entry_id,
                    "payload": {**base_payload, "role": role},
                }
            )
            continue

        if entry_type == "custom_message":
            projected.append(
                {
                    "timestamp": timestamp,
                    "type": "event_msg",
                    "id": entry_id,
                    "payload": {**base_payload, "type": "custom_message"},
                }
            )
            continue
        if entry_type in _NOISE_TYPES:
            projected.append(
                {
                    "timestamp": timestamp,
                    "type": "event_msg",
                    "id": entry_id,
                    "payload": {**base_payload, "type": entry_type},
                }
            )
            continue
        projected.append(
            {
                "timestamp": timestamp,
                "type": entry_type or "pi_unknown_entry",
                "id": entry_id,
                "payload": base_payload,
            }
        )

    for turn_id, reason in terminal_reasons.items():
        if reason in _TERMINAL_PARTIAL_REASONS:
            turn_warnings.setdefault(turn_id, []).append(f"pi_assistant_stop_reason:{reason}")
            turn_partial.add(turn_id)
        elif reason not in (_TERMINAL_COMPLETE_REASONS | {"aborted"}):
            turn_warnings.setdefault(turn_id, []).append(f"pi_unknown_stop_reason:{reason}")
            turn_partial.add(turn_id)
    originals = {str(record.get("id")): record.get("_evidence_record") for record in records if record.get("id")}
    for record in projected:
        identity = str(record.get("id") or "")
        original = originals.get(identity)
        if original is None:
            candidates = [value for key, value in originals.items() if identity.startswith(key + ":")]
            original = candidates[0] if len(candidates) == 1 else None
        if original:
            record["_evidence_record"] = original
    return projected, warnings, turn_warnings, turn_quality_flags, turn_partial, pruned_branches


def _read_jsonl(path: Path, root: Path) -> _FileRead:
    locator = relative_locator(root, path)
    scanned = read_jsonl_records(path, locator, timestamp_fn=_entry_timestamp)
    projected, projection_warnings, turn_warnings, turn_quality_flags, turn_partial, pruned_branches = _project_records(
        scanned.records, locator
    )
    if scanned.incomplete_tail:
        projection_warnings.append(f"incomplete_tail:{locator}")
    if scanned.malformed:
        projection_warnings.append(f"malformed_record:{locator}")
    return _FileRead(
        path=path,
        locator=locator,
        records=scanned.records,
        projected=projected,
        last_hash=scanned.last_hash,
        min_timestamp_ms=scanned.min_timestamp_ms,
        max_timestamp_ms=scanned.max_timestamp_ms,
        incomplete_tail=scanned.incomplete_tail,
        malformed=scanned.malformed,
        projection_warnings=projection_warnings,
        turn_warnings=turn_warnings,
        turn_quality_flags=turn_quality_flags,
        turn_partial=turn_partial,
        pruned_branches=pruned_branches,
    )


class PiAdapter:
    """Read Pi session trees and return standardised turn slices."""

    name = ADAPTER_NAME
    adapter_version = ADAPTER_VERSION
    source_format = SOURCE_FORMAT

    @property
    def cache_generation(self) -> str:
        return adapter_cache_generation(self.name, self.adapter_version)

    def __init__(self, root: Optional[os.PathLike[str] | str] = None) -> None:
        self.root = (
            Path(root).expanduser()
            if root is not None
            else Path.home() / ".pi" / "agent" / "sessions"
        )

    def _files(self) -> List[Path]:
        if not self.root.exists():
            return []
        return sorted(
            (path for path in self.root.rglob("*.jsonl") if path.is_file()),
            key=lambda path: relative_locator(self.root, path),
        )

    def _checkpoint_entry(self, read: _FileRead) -> Dict[str, Any]:
        return {
            **stat_fields(read.path),
            "last_hash": read.last_hash,
            "first_event_ms": read.min_timestamp_ms,
            "last_event_ms": read.max_timestamp_ms,
            "incomplete_tail": read.incomplete_tail,
            "malformed": read.malformed,
        }

    def scan(self, request: Any) -> AdapterResult:
        bounds, invalid = validate_scan_window(
            request, self.name, message="Pi scan requires a UTC TimeWindow"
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
                    "message": "Pi sessions directory is unavailable",
                },
                stats={"files_examined": 0, "records_examined": 0, "slices": 0},
            )

        includes = [str(value) for value in getattr(request, "includes", ())]
        all_paths = self._files()
        file_map = {relative_locator(self.root, path): path for path in all_paths}
        expected_scope = {"from_ms": from_ms, "to_ms": to_ms, "includes": sorted(includes)}
        reused = try_reuse_checkpoint(
            previous_checkpoint=previous_checkpoint,
            source=self.name,
            adapter_version=self.adapter_version,
            cache_generation=self.cache_generation,
            expected_scope=expected_scope,
            file_paths=file_map,
        )
        if reused is not None:
            return reused

        previous_files = previous_checkpoint.get("files", {})
        if not isinstance(previous_files, Mapping) or previous_checkpoint.get("cache_generation") != self.cache_generation:
            previous_files = {}

        checkpoint_files: Dict[str, Dict[str, Any]] = {}
        reads: List[_FileRead] = []
        warnings: List[str] = []
        skipped_files = 0
        files_read = 0
        for locator, path in file_map.items():
            previous = previous_files.get(locator)
            if isinstance(previous, Mapping) and can_skip_unchanged_file(path, previous, from_ms, to_ms):
                checkpoint_files[locator] = dict(previous)
                skipped_files += 1
                continue
            try:
                read = _read_jsonl(path, self.root)
                checkpoint_files[locator] = self._checkpoint_entry(read)
                files_read += 1
            except OSError as exc:
                warnings.append(f"read_error:{locator}:{type(exc).__name__}")
                continue
            if (
                read.min_timestamp_ms is not None
                and read.max_timestamp_ms is not None
                and (read.max_timestamp_ms < from_ms or read.min_timestamp_ms >= to_ms)
            ):
                continue
            reads.append(read)
            warnings.extend(read.projection_warnings)

        documents = []
        turn_warnings: Dict[Tuple[str, str], List[str]] = {}
        turn_quality_flags: Dict[Tuple[str, str], List[str]] = {}
        turn_partial: set[Tuple[str, str]] = set()
        session_pruned: Dict[str, int] = {}
        for read in reads:
            header = next((item for item in read.records if item.get("type") == "session"), {})
            conversation_id = clean_text(header.get("id")) or f"file-{sha256_canonical(read.locator)[:24]}"
            for turn_id, values in read.turn_warnings.items():
                turn_warnings[(conversation_id, turn_id)] = list(values)
            for turn_id, flags in read.turn_quality_flags.items():
                turn_quality_flags[(conversation_id, turn_id)] = list(flags)
            for turn_id in read.turn_partial:
                turn_partial.add((conversation_id, turn_id))
            if read.pruned_branches:
                session_pruned[conversation_id] = read.pruned_branches
            source_meta: Dict[str, Any] = {
                "source_format": SOURCE_FORMAT,
                "session_version": header.get("version"),
                "has_parent_session": bool(header.get("parentSession")),
            }
            if header.get("parentSession"):
                source_meta["parent_session"] = str(header["parentSession"])
            documents.append(
                build_session_document(
                    source=self.name,
                    locator=read.locator,
                    records=read.projected,
                    workspace=clean_text(header.get("cwd")) or None,
                    source_meta=source_meta,
                    incomplete_tail=read.incomplete_tail,
                    malformed=read.malformed,
                )
            )

        normalized = normalize_sessions(
            documents,
            request.window,
            SourceProfile(
                self.name,
                self.adapter_version,
                extra_noise_types=_NOISE_TYPES,
                extra_tool_types=_TOOL_TYPES,
                include_incomplete_tail_warning=True,
            ),
            includes=includes,
        )
        slices: List[Mapping[str, Any]] = []
        for raw_slice in normalized.slices:
            item = dict(raw_slice)
            conversation = item.get("conversation") if isinstance(item.get("conversation"), Mapping) else {}
            native = item.get("native_unit") if isinstance(item.get("native_unit"), Mapping) else {}
            cid = str(conversation.get("id"))
            key = (cid, str(native.get("id")))
            extra = turn_warnings.get(key, [])
            extra_flags = list(turn_quality_flags.get(key, []))
            if session_pruned.get(cid):
                extra_flags.append(f"pi_branches_pruned:{session_pruned[cid]}")
            if extra:
                item["warnings"] = list(dict.fromkeys([*(item.get("warnings") or []), *extra]))
            if key in turn_partial:
                extra_flags.append("pi_source_content_partial")
                if item.get("content_completeness") == "complete":
                    item["content_completeness"] = "partial"
            if extra_flags:
                item["quality_flags"] = list(dict.fromkeys([*(item.get("quality_flags") or []), *extra_flags]))
            slices.append(item)
        warnings.extend(normalized.warnings)
        omissions = list(normalized.omissions)
        status = "complete"
        if warnings or any(item.get("content_completeness") != "complete" for item in slices):
            status = "partial"
        if not slices and any(value.startswith("read_error:") for value in warnings):
            status = "failed"
        dedup_warnings = list(dict.fromkeys(warnings))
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
                value.startswith(("read_error:", "incomplete_tail:", "malformed_record:"))
                for value in dedup_warnings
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
                "files_read": files_read,
                "files_skipped": skipped_files,
                **normalized.stats,
                "slices": len(slices),
            },
        )


__all__ = ["PiAdapter"]
