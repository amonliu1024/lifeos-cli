"""Shared deterministic normalizer for Responses-style Agent session records.

Codex, Pi, DeepSeek and AntiGravity own different discovery, metadata and
checkpoint rules, but their bodies are projected into the same record family.
This module is the single owner for rebuilding turns, removing protocol noise
and projecting bounded ``ConversationSlice`` candidates.  It never discovers
source files or writes the private Sessions Store.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from collections import Counter
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .core import (
    MAX_BLOCKS,
    MAX_BLOCK_TEXT,
    MAX_SUMMARY_ITEMS,
    SCHEMA_VERSION,
    OMISSION_REASON_EXPLICIT_ABORT,
    SessionValidationError,
    TimeWindow,
    stable_omission_id,
    stable_slice_id,
)
from .scan_io import bound_block_text, iso_from_ms, parse_timestamp_ms, sha256_canonical
from .tool_results import call_id, is_result, paired_status, failure_text
from .semantics import (
    INTERRUPTED_FLAG,
    build_execution_evidence,
    classify_origin,
    classify_warnings,
    evidence_priority,
    format_drift_warning,
    has_own_words,
    has_substantive_result,
    is_allow_approval_verdict,
    is_injected_text,
    is_noise_target,
    normalize_title,
    partition_targets,
    strip_injected_sections,
)


_TOOL_TYPES = {
    "function_call",
    "function_call_output",
    "custom_tool_call",
    "custom_tool_call_output",
    "tool_call",
    "tool_result",
    "tool_use",
    "tool_output",
    "command_execution",
    "command_execution_output",
    "exec_command",
    "exec_command_output",
    # ``exec_command_end`` is where Codex reports the exit code, so without it
    # a failed command left no trace and ``failures`` only ever contained
    # user interrupts.  It matches neither ``*tool*`` nor ``command_*``.
    "exec_command_begin",
    "exec_command_end",
    "error",
    "shell_command",
    "shell_output",
    "file_change",
    "file_write",
    "file_edit",
    # Codex reports an applied patch as a begin/end pair and a turn-level
    # diff.  Only the bare ``patch_apply`` name was recognised, so the one
    # record that actually names the changed files was counted as an unknown
    # record type and its evidence was dropped.
    "patch_apply",
    "patch_apply_begin",
    "patch_apply_end",
    "turn_diff",
    "web_search_begin",
    "web_search_end",
    "test_result",
    "check_result",
    "lint_result",
    "turn_aborted",
    "web_search_call",
    "image_generation_call",
    "image_generation_begin",
    "image_generation_end",
    # Codex drives sub-agents through a ``collab_*`` lifecycle rather than a
    # tool whose name contains "tool".
    "collab_agent_spawn_begin",
    "collab_agent_spawn_end",
    "collab_agent_interaction_begin",
    "collab_agent_interaction_end",
    "collab_waiting_begin",
    "collab_waiting_end",
    "collab_close_begin",
    "collab_close_end",
    "collab_resume_begin",
    "collab_resume_end",
}

# Codex reports each finished action as a typed ``item_completed`` event; the
# ``response_item`` call beside it is often only a JS orchestration wrapper.
# These are the payload types those items are normalized into below.
_COMPLETED_ITEM_TYPES = {
    "CommandExecution": "item_command_execution_end",
    "FileChange": "item_file_change_end",
    "McpToolCall": "item_mcp_tool_call_end",
}
_TOOL_TYPES.update(_COMPLETED_ITEM_TYPES.values())
_SHELLS = {"sh", "bash", "zsh", "fish"}

_USER_TYPES = {"user", "user_message", "input", "prompt"}
_AGENT_TYPES = {"assistant", "assistant_message", "agent", "agent_message", "final_message"}
_META_TYPES = {"session_meta", "turn_context", "session_started", "session_ended", "scan_meta"}
_KNOWN_NOISE_TYPES = {
    "compaction",
    "compacted",
    "context_compacted",
    "reasoning",
    "sub_agent_activity",
    "task_started",
    "task_complete",
    "token_count",
    "thread_settings_applied",
    # Internal deliberation and environment snapshots: deliberately not kept.
    "agent_reasoning",
    "agent_reasoning_raw_content",
    "world_state",
    # A safety assessment of a *pending* action; the action itself is recorded
    # separately, so keeping this would double-count intent as evidence.
    "guardian_assessment",
    # Process artefacts: a plan item, a thread objective, a renamed thread.
    # An ``item_completed`` that carries an action is normalized into a tool
    # payload first (``_completed_item_payload``); the rest stays noise.
    "item_completed",
    "thread_goal_updated",
    "thread_name_updated",
    # Recognised, but also raises a quality flag below: turns were undone.
    "thread_rolled_back",
    # Billing and tool-catalogue bookkeeping, not conversation content.
    "token_usage_record",
    "additional_tools",
    "configuration_update",
}

def _is_known_inter_agent_metadata(payload: Mapping[str, Any]) -> bool:
    # The only stable fact verified across the source corpus is the exact
    # record/payload type name.  Its fields are deliberately not guessed: a
    # near-miss type remains unknown so a source change cannot be discarded.
    return str(payload.get("type") or "").lower() == "inter_agent_communication_metadata"

# Undoing turns changes what the log contains, so it is reported rather than
# silently folded into the noise count.
_ROLLBACK_TYPE = "thread_rolled_back"


def _explicit_abort(payload: Mapping[str, Any], record: Mapping[str, Any]) -> Tuple[bool, Optional[str]]:
    """Recognise only the source's exact structured abort marker.

    User prose that mentions cancellation is ordinary input.  Lifecycle is
    therefore driven by a typed event (or an exact verified cancel subtype),
    never by matching text in a failure list.
    """

    ptype = str(payload.get("type") or record.get("type") or "").lower()
    if ptype == "turn_aborted":
        reason = _first(payload, "reason", "message", "error")
        text = clean_text(reason) or "turn_aborted"
        return True, text[:_MAX_SUMMARY_ITEM_LENGTH]
    return False, None

_MAX_SUMMARY_ITEMS = MAX_SUMMARY_ITEMS
_MAX_SUMMARY_ITEM_LENGTH = 200
_MAX_TEXT_LENGTH = MAX_BLOCK_TEXT
_MAX_SOURCE_REFS = 32
_MAX_SUMMARY_REFS = 8
_MAX_DELEGATION_REFS = 8
_MAX_DELEGATIONS = 12
_MAX_DELEGATION_TASK_LENGTH = 500
_MAX_DELEGATION_RESULT_LENGTH = 2_000
_MAX_COMMAND_LENGTH = 200


@dataclass(frozen=True)
class SourceProfile:
    """Source-specific policy for one Responses-style Agent application."""

    name: str
    adapter_version: str
    extra_noise_types: frozenset[str] = frozenset()
    extra_tool_types: frozenset[str] = frozenset()
    include_incomplete_tail_warning: bool = False
    context_only_turn_prefixes: tuple[str, ...] = ()


@dataclass
class SessionDocument:
    """One already-discovered JSONL document plus source metadata."""

    source: str
    conversation_id: str
    title: Optional[str]
    workspace: Optional[str]
    locator: str
    parent_conversation_id: Optional[str]
    records: Sequence[Mapping[str, Any]]
    session_id: Optional[str] = None
    parent_turn_id: Optional[str] = None
    agent_path: Any = None
    source_meta: Mapping[str, Any] = field(default_factory=dict)
    incomplete_tail: bool = False
    malformed: bool = False


@dataclass(frozen=True)
class NormalizedSessionResult:
    slices: tuple[Mapping[str, Any], ...]
    omissions: tuple[Mapping[str, Any], ...]
    warnings: tuple[str, ...]
    stats: Mapping[str, int]


@dataclass
class _Record:
    raw: Mapping[str, Any]
    payload: Mapping[str, Any]
    timestamp_ms: Optional[int]
    line_no: int
    record_hash: str
    event_key: str
    thread_id: str
    session_id: str
    turn_id: str
    kind: str
    role: Optional[str]
    text: str
    final: bool
    metadata: Mapping[str, Any]
    file_locator: str
    incomplete_tail: bool
    malformed: bool
    explicit_abort: bool = False
    abort_reason: Optional[str] = None
    injected_sections: Tuple[str, ...] = ()
    text_truncated_chars: int = 0
    all_injected: bool = False
    task_complete: bool = False
    turn_workspace: Optional[str] = None


def _sha(value: Any) -> str:
    return sha256_canonical(value)


def _extract_text_parts(value: Any) -> List[str]:
    """Extract individual readable text segments without concatenating them yet."""

    if value is None:
        return []
    if isinstance(value, str):
        normalized = value.replace("\r\n", "\n").replace("\r", "\n").strip()
        return [normalized] if normalized else []
    if isinstance(value, (int, float, bool)):
        return [str(value)]
    if isinstance(value, list):
        parts: List[str] = []
        for item in value:
            parts.extend(_extract_text_parts(item))
        return parts
    if isinstance(value, Mapping):
        block_type = str(value.get("type", "")).lower()
        if block_type in {
            "thinking",
            "reasoning",
            "tool_use",
            "tool_call",
            "tool_result",
            "function_call",
            "function_call_output",
            "command_execution",
            "file_search_call",
        }:
            return []
        for key in ("text", "output_text", "input_text", "message"):
            if key in value:
                parts = _extract_text_parts(value[key])
                if parts:
                    return parts
        if "content" in value:
            return _extract_text_parts(value["content"])
    return []


def clean_text(value: Any) -> str:
    """Extract readable text without flattening tool payloads or state dumps."""

    parts = _extract_text_parts(value)
    if not parts:
        return ""
    joined = "\n".join(parts)
    bounded, _ = bound_block_text(joined, _MAX_TEXT_LENGTH)
    return bounded


def _extract_user_content(value: Any) -> Tuple[str, Tuple[str, ...], bool, int]:
    """Strip host-injected sections per content part so real user text survives."""

    parts = _extract_text_parts(value)
    if not parts:
        return "", (), False, 0
    user_parts: List[str] = []
    injected_parts: List[str] = []
    stripped_tags: List[str] = []
    for part in parts:
        remaining, tags = strip_injected_sections(part)
        stripped_tags.extend(tags)
        if not remaining:
            injected_parts.append(part)
        elif is_injected_text(remaining):
            injected_parts.append(remaining)
        else:
            user_parts.append(remaining)
    if user_parts:
        joined = "\n".join(user_parts)
        bounded, dropped = bound_block_text(joined, _MAX_TEXT_LENGTH)
        return bounded, tuple(dict.fromkeys(stripped_tags)), False, dropped
    joined = "\n".join(injected_parts)
    bounded, dropped = bound_block_text(joined, _MAX_TEXT_LENGTH)
    return bounded, tuple(dict.fromkeys(stripped_tags)), True, dropped


def _norm_for_dedupe(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip()


def parse_timestamp(value: Any) -> Optional[int]:
    return parse_timestamp_ms(value)


def _first(value: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        if key in value and value[key] not in (None, ""):
            return value[key]
    return None


def payload_of(record: Mapping[str, Any]) -> Mapping[str, Any]:
    payload = record.get("payload")
    return payload if isinstance(payload, Mapping) else {}


def _shell_script(command: Any) -> Any:
    """The script of ``[shell, -lc, script]``; any other argv stays as given."""

    if (
        isinstance(command, list)
        and len(command) == 3
        and all(isinstance(part, str) for part in command)
        and command[0].rsplit("/", 1)[-1] in _SHELLS
        and command[1] in {"-c", "-lc"}
    ):
        return command[2]
    return command


def _completed_item_payload(payload: Mapping[str, Any]) -> Mapping[str, Any]:
    """Project an action ``item_completed`` onto the shared tool payload shape.

    Only the fields that the tool summary reads are kept: what ran, which files
    changed and whether it succeeded.  Output bodies and diffs never enter.
    ``call_id`` is the item id, which equals the call id when the item reports
    a direct function call, so the two pair instead of double counting.
    """

    if str(payload.get("type") or "").lower() != "item_completed":
        return payload
    item = payload.get("item")
    if not isinstance(item, Mapping) or item.get("type") not in _COMPLETED_ITEM_TYPES:
        return payload
    kind = item["type"]
    status = str(item.get("status") or "").lower()
    failed = status == "failed"
    result: Dict[str, Any] = {
        key: payload[key] for key in ("turn_id", "thread_id") if payload.get(key) is not None
    }
    result["type"] = _COMPLETED_ITEM_TYPES[kind]
    if item.get("id"):
        result["call_id"] = str(item["id"])
    if status:
        result["status"] = status
    if kind == "CommandExecution":
        result["arguments"] = {"command": _shell_script(item.get("command"))}
        if item.get("exit_code") is not None:
            result["exit_code"] = item["exit_code"]
    elif kind == "FileChange":
        result["name"] = "apply_patch"
        changes = item.get("changes")
        targets: List[str] = []
        if isinstance(changes, Mapping):
            for path, change in changes.items():
                targets.append(str(path))
                move_path = change.get("move_path") if isinstance(change, Mapping) else None
                if move_path:
                    targets.append(str(move_path))
        result["changed_files"] = targets
        if failed and item.get("stderr"):
            result["error"] = item["stderr"]
    else:
        result["name"] = ".".join(
            str(part) for part in (item.get("server"), item.get("tool")) if part
        ) or "mcp_tool_call"
        if isinstance(item.get("arguments"), Mapping):
            result["arguments"] = item["arguments"]
        outcome = item.get("result")
        if isinstance(outcome, Mapping) and isinstance(outcome.get("isError"), bool):
            result["isError"] = outcome["isError"]
            if outcome["isError"] or failed:
                blocks = outcome.get("content")
                text = next(
                    (block.get("text") for block in blocks or []
                     if isinstance(block, Mapping) and block.get("type") == "text" and block.get("text")),
                    None,
                ) if isinstance(blocks, list) else None
                if text:
                    result["error"] = text
    return result


def _event_id(record: Mapping[str, Any], payload: Mapping[str, Any]) -> Optional[str]:
    value = _first(record, "event_id", "id", "uuid", "message_id")
    if value is None:
        value = _first(payload, "event_id", "id", "uuid", "message_id")
    return str(value) if value is not None else None


def thread_from_record(record: Mapping[str, Any], payload: Mapping[str, Any], default: str) -> str:
    keys = ("thread_id", "thread", "conversation_id")
    if str(record.get("type", "")).lower() == "session_meta":
        keys = ("id",) + keys
    value = _first(payload, *keys)
    if value is None:
        value = _first(record, "thread_id", "thread", "conversation_id")
    return str(value) if value is not None else default


def _session_from_record(record: Mapping[str, Any], payload: Mapping[str, Any], thread_id: str) -> str:
    value = _first(payload, "session_id", "session", "root_session_id")
    if value is None:
        value = _first(record, "session_id", "session", "root_session_id")
    return str(value) if value is not None else thread_id


def _turn_from_record(record: Mapping[str, Any], payload: Mapping[str, Any], current: Optional[str]) -> Optional[str]:
    value = _first(payload, "turn_id", "turn", "turnId")
    if value is None:
        value = _first(record, "turn_id", "turn", "turnId")
    if value is None and isinstance(payload.get("turn"), Mapping):
        value = _first(payload["turn"], "id", "turn_id")
    return current if value is None else str(value)


def _agent_path(record: Mapping[str, Any], payload: Mapping[str, Any]) -> Any:
    return _first(payload, "agent_path", "agentPath", "path") or _first(record, "agent_path", "agentPath")


def _parent_thread(record: Mapping[str, Any], payload: Mapping[str, Any]) -> Optional[str]:
    value = _first(payload, "parent_thread_id", "parentThreadId", "parent_thread", "parent_session_id")
    if value is None:
        value = _first(record, "parent_thread_id", "parentThreadId", "parent_thread")
    return str(value) if value is not None else None


def _forked_from(record: Mapping[str, Any], payload: Mapping[str, Any]) -> Optional[str]:
    """Read only the exact structured fork relation field.

    A user message or a near-miss field name is ordinary content.  Fork
    lineage is trusted only when the source emits the exact metadata key.
    """

    value = payload.get("forked_from_id")
    if value in (None, ""):
        value = record.get("forked_from_id")
    if not isinstance(value, str) or not value.strip():
        return None
    return value.strip()


def _parent_turn(record: Mapping[str, Any], payload: Mapping[str, Any]) -> Optional[str]:
    value = _first(payload, "parent_turn_id", "parentTurnId", "forked_from_turn_id", "forkedFromTurnId")
    if value is None:
        value = _first(record, "parent_turn_id", "parentTurnId", "forked_from_turn_id")
    return str(value) if value is not None else None


def build_session_document(
    *,
    source: str,
    locator: str,
    records: Sequence[Mapping[str, Any]],
    title: Optional[str] = None,
    workspace: Optional[str] = None,
    source_meta: Optional[Mapping[str, Any]] = None,
    incomplete_tail: bool = False,
    malformed: bool = False,
) -> SessionDocument:
    """Derive one document identity from JSONL, then apply index enrichments."""

    fallback_thread = f"file-{_sha(locator)[:24]}"
    metadata: Dict[str, Any] = {
        "thread_id": fallback_thread,
        "session_id": fallback_thread,
        "workspace": None,
        "title": None,
        "agent_path": None,
        "parent_thread_id": None,
        "parent_turn_id": None,
        "forked_from_id": None,
    }
    derived_meta: Dict[str, Any] = {}
    generated_title: Optional[str] = None
    for raw in records:
        current_payload = payload_of(raw)
        record_type = str(current_payload.get("type") or raw.get("type") or "").lower()
        if record_type == "thread_name_updated":
            candidate = normalize_title(current_payload.get("thread_name"))
            if candidate is not None:
                generated_title = candidate
        if str(raw.get("type", "")).lower() == "turn_context":
            ctx_cwd = _first(current_payload, "cwd", "workspace", "workdir")
            if ctx_cwd and not metadata["workspace"]:
                metadata["workspace"] = ctx_cwd
        if str(raw.get("type", "")).lower() == "session_meta":
            thread = thread_from_record(raw, current_payload, fallback_thread)
            metadata["thread_id"] = thread or fallback_thread
            metadata["session_id"] = _session_from_record(raw, current_payload, metadata["thread_id"])
            metadata["workspace"] = _first(current_payload, "cwd", "workspace", "workdir") or metadata["workspace"]
            metadata["agent_path"] = _agent_path(raw, current_payload) or metadata["agent_path"]
            metadata["parent_thread_id"] = _parent_thread(raw, current_payload) or metadata["parent_thread_id"]
            metadata["parent_turn_id"] = _parent_turn(raw, current_payload) or metadata["parent_turn_id"]
            forked_from = _forked_from(raw, current_payload)
            if forked_from is not None:
                metadata["forked_from_id"] = forked_from
                # A structured fork relation is also a parent relation, but it
                # remains distinguishable below so it is not projected as a
                # completed delegation.
                metadata["parent_thread_id"] = forked_from
            for key in ("thread_source", "forked_from_id", "originator", "source"):
                if current_payload.get(key) not in (None, ""):
                    derived_meta[key] = current_payload[key]
        else:
            thread = thread_from_record(raw, current_payload, "")
            if thread:
                metadata["thread_id"] = thread
            session = _session_from_record(raw, current_payload, "")
            if session:
                metadata["session_id"] = session
            metadata["parent_thread_id"] = _parent_thread(raw, current_payload) or metadata["parent_thread_id"]
            metadata["parent_turn_id"] = _parent_turn(raw, current_payload) or metadata["parent_turn_id"]
            metadata["agent_path"] = _agent_path(raw, current_payload) or metadata["agent_path"]
    merged_meta = dict(derived_meta)
    merged_meta.update(dict(source_meta or {}))
    forked_from = merged_meta.get("forked_from_id")
    if isinstance(forked_from, str) and forked_from.strip():
        forked_from = forked_from.strip()
        merged_meta["forked_from_id"] = forked_from
        metadata["forked_from_id"] = forked_from
        metadata["parent_thread_id"] = forked_from
    return SessionDocument(
        source=source,
        conversation_id=str(metadata["thread_id"]),
        title=normalize_title(title) if title is not None else generated_title,
        workspace=workspace if workspace is not None else metadata["workspace"],
        locator=locator,
        parent_conversation_id=metadata["parent_thread_id"],
        records=tuple(records),
        session_id=str(metadata["session_id"] or metadata["thread_id"]),
        parent_turn_id=metadata["parent_turn_id"],
        agent_path=metadata["agent_path"],
        source_meta=merged_meta,
        incomplete_tail=incomplete_tail,
        malformed=malformed,
    )


def _is_final(payload: Mapping[str, Any], record: Mapping[str, Any]) -> bool:
    phase = _first(payload, "phase", "message_phase", "status")
    if isinstance(phase, str) and phase.lower() in {
        "final",
        "final_answer",
        "final_response",
        "finalized",
        "completed",
        "complete",
        "done",
        "end_turn",
        "stop",
    }:
        return True
    return bool(
        payload.get("end_turn") is True
        or payload.get("is_final") is True
        or record.get("phase") in {"final", "completed"}
    )


def _classify(
    record: Mapping[str, Any], payload: Mapping[str, Any], profile: SourceProfile
) -> Tuple[str, Optional[str], str, bool, Tuple[str, ...], bool, int]:
    outer_type = str(record.get("type", "")).lower()
    inner_type = str(payload.get("type", "")).lower()
    ptype = inner_type or outer_type

    role = str(payload.get("role", record.get("role", ""))).lower()
    if role in {"developer", "system"}:
        return "noise", None, "", False, (), False, 0
    if outer_type in _META_TYPES:
        return "meta", None, "", False, (), False, 0
    if ptype == "inter_agent_communication_metadata" and (
        _is_known_inter_agent_metadata(payload) or outer_type == ptype
    ):
        return "noise", None, "", False, (), False, 0
    if outer_type in (_KNOWN_NOISE_TYPES | profile.extra_noise_types) or ptype in (
        _KNOWN_NOISE_TYPES | profile.extra_noise_types
    ):
        return "noise", None, "", False, (), False, 0
    if ptype in (_TOOL_TYPES | profile.extra_tool_types) or "tool" in ptype or ptype.startswith("command_"):
        return "tool", None, "", False, (), False, 0

    def _user_result(raw_val: Any) -> Tuple[str, Optional[str], str, bool, Tuple[str, ...], bool, int]:
        text, stripped, all_injected, dropped = _extract_user_content(raw_val)
        return ("user" if text else "other"), "self", text, False, stripped, all_injected, dropped

    def _agent_result(raw_val: Any) -> Tuple[str, Optional[str], str, bool, Tuple[str, ...], bool, int]:
        parts = _extract_text_parts(raw_val)
        joined = "\n".join(parts)
        text, dropped = bound_block_text(joined, _MAX_TEXT_LENGTH) if joined else ("", 0)
        return ("agent" if text else "other"), "agent", text, _is_final(payload, record), (), False, dropped

    if ptype in _USER_TYPES or role in {"user", "human", "self"}:
        return _user_result(_first(payload, "message", "text", "content", "prompt") or record.get("message"))
    if ptype in _AGENT_TYPES or role in {"assistant", "agent", "model"}:
        return _agent_result(_first(payload, "message", "text", "content", "output") or record.get("message"))
    if outer_type == "response_item" and inner_type == "message":
        raw_val = _first(payload, "message", "text", "content", "output")
        if role in {"user", "human"}:
            return _user_result(raw_val)
        return _agent_result(raw_val)
    if outer_type == "message":
        raw_val = _first(payload, "message", "text", "content") or record.get("message")
        if role in {"user", "human"}:
            return _user_result(raw_val)
        return _agent_result(raw_val)
    if outer_type == "event_msg" and ptype in {"agent_message", "assistant_message"}:
        return _agent_result(_first(payload, "message", "text", "content"))
    if outer_type == "event_msg" and ptype in {"user_message", "input"}:
        return _user_result(_first(payload, "message", "text", "content"))
    return "other", None, "", False, (), False, 0


def _bound(
    values: Iterable[str],
    warnings: List[str],
    label: str,
    max_length: int = _MAX_SUMMARY_ITEM_LENGTH,
) -> Tuple[List[str], int]:
    seen: set[str] = set()
    output: List[str] = []
    omitted = 0
    for value in values:
        clean = re.sub(r"\s+", " ", value).strip()
        if not clean:
            continue
        if len(clean) > max_length:
            clean = clean[: max_length - 1] + "…"
        if clean in seen:
            continue
        seen.add(clean)
        if len(output) >= _MAX_SUMMARY_ITEMS:
            omitted += 1
            continue
        output.append(clean)
    if omitted:
        warnings.append(f"execution_evidence_{label}_omitted:{omitted}")
    return output, omitted


def _bound_refs(values: Iterable[Any], warnings: List[str], label: str, limit: int) -> List[str]:
    seen: set[str] = set()
    output: List[str] = []
    omitted = 0
    for value in values:
        if not isinstance(value, str) or not value or value in seen:
            continue
        seen.add(value)
        if len(output) >= limit:
            omitted += 1
            continue
        output.append(value)
    if omitted:
        warnings.append(f"{label}_omitted:{omitted}")
    return output


def _clip_text(value: Any, limit: int) -> Tuple[Optional[str], bool]:
    if value is None:
        return None, False
    text = clean_text(value)
    if len(text) <= limit:
        return text, False
    return text[: max(0, limit - 1)] + "…", True


@dataclass(frozen=True)
class _JSLiteral:
    start: int
    end: int
    value: str


@dataclass(frozen=True)
class _ParameterContainer:
    """One normalized ``input`` or ``arguments`` container.

    ``source`` is retained only for the bounded JS scanner.  Every value that
    extraction returns comes from ``text`` or the decoded literal table, so
    command/path extraction never performs a second escape pass.
    """

    kind: str
    encoding: str
    value: Any
    text: str = ""
    source: str = ""
    literals: Tuple[_JSLiteral, ...] = ()


def _skip_js_space(value: str, index: int) -> int:
    while index < len(value) and value[index].isspace():
        index += 1
    return index


def _quoted_js_value(value: str, start: int) -> Optional[Tuple[str, int]]:
    quote = value[start]
    if quote not in {"'", '"', "`"}:
        return None
    characters: List[str] = []
    index = start + 1
    escapes = {"n": "\n", "r": "\r", "t": "\t", "b": "\b", "f": "\f", "v": "\v", "0": "\0"}
    while index < len(value):
        character = value[index]
        if character in {"\n", "\r"} and quote != "`":
            return None
        if character == "\\":
            if index + 1 >= len(value):
                return None
            escaped = value[index + 1]
            characters.append(escapes.get(escaped, escaped))
            index += 2
            continue
        if character == quote:
            return "".join(characters), index + 1
        characters.append(character)
        index += 1
    return None


def _cmd_key_value_start(value: str, index: int) -> Optional[int]:
    key_end: Optional[int] = None
    if value.startswith("cmd", index):
        before = value[index - 1] if index else ""
        if not before or not (before.isalnum() or before in {"_", "$"}):
            key_end = index + 3
    elif value[index:index + 5] in {'"cmd"', "'cmd'"}:
        key_end = index + 5
    if key_end is None:
        return None
    key_end = _skip_js_space(value, key_end)
    if key_end >= len(value) or value[key_end] != ":":
        return None
    return _skip_js_space(value, key_end + 1)


def _decode_escaped_newlines(value: str) -> str:
    """Decode the source encodings observed in session payloads once."""

    return value.replace("\\r\\n", "\n").replace("\\n", "\n").replace("\\r", "\n")


def _normalize_structured(value: Any) -> Any:
    if isinstance(value, Mapping):
        return {key: _normalize_structured(item) for key, item in value.items()}
    if isinstance(value, list):
        return [_normalize_structured(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_normalize_structured(item) for item in value)
    if isinstance(value, str):
        return _decode_escaped_newlines(value)
    return value


def _scan_js_literals(value: str) -> Tuple[_JSLiteral, ...]:
    literals: List[_JSLiteral] = []
    index = 0
    while index < len(value):
        if value[index] in {"'", '"', "`"}:
            parsed = _quoted_js_value(value, index)
            if parsed is not None:
                text, end = parsed
                literals.append(_JSLiteral(index, end, text))
                index = end
                continue
        index += 1
    return tuple(literals)


def _parameter_value(payload: Mapping[str, Any]) -> Optional[Tuple[Any, str]]:
    for key in ("input", "arguments"):
        if key in payload:
            value = payload[key]
            return value, "str" if isinstance(value, str) else "structured"
    return None


def _container_encoding(value: str) -> str:
    text = value.lstrip()
    if text.startswith("*** Begin Patch"):
        return "raw-patch"
    if text.startswith(("{", "[")):
        return "json-text"
    if text.startswith(("const", "let", "var", "await", "function", "(", "//")):
        return "js-source"
    return "plain"


def _normalize_container(payload: Mapping[str, Any]) -> Optional[_ParameterContainer]:
    parameter = _parameter_value(payload)
    if parameter is None:
        return None
    value, kind = parameter
    if kind == "structured":
        return _ParameterContainer(
            kind="structured",
            encoding="structured",
            value=_normalize_structured(value),
        )

    encoding = _container_encoding(value)
    if encoding == "json-text":
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            normalized = _decode_escaped_newlines(value)
            return _ParameterContainer(
                kind="str",
                encoding=encoding,
                value=normalized,
                text=normalized,
                source=value,
            )
        return _ParameterContainer(
            kind="structured",
            encoding=encoding,
            value=_normalize_structured(parsed),
        )

    normalized = _decode_escaped_newlines(value)
    literals = _scan_js_literals(value) if encoding == "js-source" else ()
    return _ParameterContainer(
        kind="str",
        encoding=encoding,
        value=normalized,
        text=normalized,
        source=value if encoding == "js-source" else "",
        literals=literals,
    )


def _scan_exec_command_object(
    value: str,
    object_start: int,
    literals: Mapping[int, _JSLiteral],
) -> Optional[Tuple[str, int]]:
    depth = 0
    index = object_start
    while index < len(value):
        character = value[index]
        if depth == 0:
            value_start = _cmd_key_value_start(value, index)
            if value_start is not None:
                literal = literals.get(value_start)
                if literal is None:
                    return None
                command = clean_text(literal.value)
                return (command, literal.end) if command else None
        literal = literals.get(index)
        if literal is not None:
            index = literal.end
            continue
        if character == "{":
            depth += 1
            index += 1
            continue
        if character == "}":
            if depth == 0:
                return None
            depth -= 1
            index += 1
            continue
        index += 1
    return None


def _extract_js_commands(container: _ParameterContainer) -> Tuple[List[str], int, int]:
    """Extract bounded command literals from a normalized JS container."""

    commands: List[str] = []
    omitted = 0
    malformed = 0
    literals = {literal.start: literal for literal in container.literals}
    masked = list(container.source)
    for literal in container.literals:
        for index in range(literal.start, literal.end):
            masked[index] = " "
    searchable = "".join(masked)
    marker = "exec_command"
    cursor = 0
    while True:
        position = searchable.find(marker, cursor)
        if position < 0:
            break
        before = searchable[position - 1] if position else ""
        if before and (before.isalnum() or before in {"_", "$"}):
            cursor = position + len(marker)
            continue
        opening = _skip_js_space(container.source, position + len(marker))
        if opening >= len(container.source) or container.source[opening] != "(":
            malformed += 1
            cursor = position + len(marker)
            continue
        object_start = _skip_js_space(container.source, opening + 1)
        if object_start >= len(container.source) or container.source[object_start] != "{":
            malformed += 1
            cursor = position + len(marker)
            continue
        extracted = _scan_exec_command_object(container.source, object_start + 1, literals)
        if extracted is None:
            malformed += 1
            cursor = position + len(marker)
            continue
        command, end = extracted
        if len(commands) < _MAX_SUMMARY_ITEMS:
            commands.append(command)
        else:
            omitted += 1
        cursor = end
    return commands, omitted, malformed


def _extract_patch_targets(value: str) -> Tuple[List[str], int]:
    """Extract bounded file paths from a normalized patch body."""

    targets: List[str] = []
    omitted = 0
    begin_marker = "*** Begin Patch"
    end_marker = "*** End Patch"
    file_prefixes = (
        "*** Update File: ",
        "*** Add File: ",
        "*** Delete File: ",
        "*** Move to: ",
    )
    cursor = 0
    while True:
        begin = value.find(begin_marker, cursor)
        if begin < 0:
            break
        payload_start = begin + len(begin_marker)
        end = value.find(end_marker, payload_start)
        payload_end = end if end >= 0 else len(value)
        for line in value[payload_start:payload_end].splitlines():
            for prefix in file_prefixes:
                if line.startswith(prefix):
                    target = line[len(prefix):]
                    if target.strip():
                        if len(targets) < _MAX_SUMMARY_ITEMS:
                            targets.append(target)
                        else:
                            omitted += 1
                    break
        cursor = end + len(end_marker) if end >= 0 else len(value)
    return targets, omitted


def _bounded_extracted(values: Iterable[str], *, truncate: bool = True) -> Tuple[List[str], int]:
    output: List[str] = []
    omitted = 0
    for value in values:
        text = clean_text(value)
        if truncate:
            text = text[:_MAX_COMMAND_LENGTH]
        if not text:
            continue
        if len(output) < _MAX_SUMMARY_ITEMS:
            output.append(text)
        else:
            omitted += 1
    return output, omitted


def _structured_command(value: Any) -> str:
    if isinstance(value, (list, tuple)):
        return clean_text(" ".join(clean_text(item) for item in value))
    return clean_text(value)


def _extract_structured_commands(value: Any) -> List[str]:
    found: List[str] = []
    if isinstance(value, Mapping):
        for key in ("command", "cmd", "script"):
            if key in value:
                command = _structured_command(value[key])
                if command:
                    found.append(command)
        for key in ("input", "arguments", "data", "result", "details"):
            nested = value.get(key)
            if isinstance(nested, (Mapping, list, tuple)):
                found.extend(_extract_structured_commands(nested))
    elif isinstance(value, (list, tuple)):
        for item in value:
            found.extend(_extract_structured_commands(item))
    return found


def _extract_structured_paths(value: Any) -> Tuple[List[str], List[str], int]:
    changed: List[str] = []
    other: List[str] = []
    omitted = 0
    keys = (
        "changed_targets",
        "changed_files",
        "files",
        "paths",
        "targets",
        "file_path",
        "path",
        "file",
        "filename",
        "target",
        "changes",
    )
    nested_keys = ("arguments", "input", "data", "result", "details")
    if isinstance(value, Mapping):
        for key in keys:
            if key not in value:
                continue
            destination = changed if key in {"changed_targets", "changed_files"} else other
            candidate = value[key]
            if (
                isinstance(candidate, Mapping)
                and candidate
                and all(isinstance(item, Mapping) for item in candidate.values())
            ):
                destination.extend(clean_text(item) for item in candidate)
                continue
            values = candidate if isinstance(candidate, (list, tuple, set)) else [candidate]
            for item in values:
                if isinstance(item, Mapping):
                    item = _first(item, "file_path", "path", "file", "filename", "target", "name")
                text = clean_text(item)
                if text:
                    destination.append(text)
        for key in nested_keys:
            nested = value.get(key)
            nested_changed, nested_other, nested_omitted = _extract_structured_paths(nested)
            changed.extend(nested_changed)
            other.extend(nested_other)
            omitted += nested_omitted
            if isinstance(nested, str):
                nested_found, nested_omitted = _extract_patch_targets(nested)
                changed.extend(nested_found)
                omitted += nested_omitted
    elif isinstance(value, (list, tuple)):
        for item in value:
            nested_changed, nested_other, nested_omitted = _extract_structured_paths(item)
            changed.extend(nested_changed)
            other.extend(nested_other)
            omitted += nested_omitted
    clean_changed = [item for item in changed if not is_noise_target(item)]
    clean_other = [item for item in other if not is_noise_target(item)]
    noise_dropped = (len(changed) - len(clean_changed)) + (len(other) - len(clean_other))
    bounded_changed, changed_omitted = _bounded_extracted(clean_changed)
    bounded_other, other_omitted = _bounded_extracted(clean_other)
    return bounded_changed, bounded_other, omitted + noise_dropped + changed_omitted + other_omitted


def _extract_commands(container: Optional[_ParameterContainer]) -> Tuple[List[str], int, int]:
    if container is None:
        return [], 0, 0
    if container.kind == "structured":
        # Preserve untruncated commands here so read-only / verification checks
        # inspect the full command before display labels are bounded.
        commands, omitted = _bounded_extracted(_extract_structured_commands(container.value), truncate=False)
        return commands, omitted, 0
    if container.encoding == "js-source":
        return _extract_js_commands(container)
    return [], 0, 0


def _extract_paths(container: Optional[_ParameterContainer]) -> Tuple[List[str], List[str], int]:
    if container is None:
        return [], [], 0
    if container.kind == "structured":
        return _extract_structured_paths(container.value)
    if container.encoding in {"raw-patch", "js-source"}:
        changed, omitted = _extract_patch_targets(container.text)
        return changed, [], omitted
    return [], [], 0


def _error_text(value: Any) -> str:
    if isinstance(value, str) and value.lstrip().startswith(("{", "[")):
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return clean_text(value)
        if isinstance(parsed, Mapping):
            return clean_text(parsed.get("message"))
        return ""
    if isinstance(value, Mapping):
        return clean_text(value.get("message"))
    return clean_text(value)


def _tool_summary(records: Sequence[_Record], warnings: List[str]) -> Dict[str, Any]:
    changed: List[str] = []
    other: List[str] = []
    # Each entry carries (display_check, is_command, full_check_for_classification).
    checks: List[Tuple[str, bool, str]] = []
    failures: List[str] = []
    successful_commands: List[str] = []
    unverified_commands: List[str] = []
    unverified_tools: List[str] = []
    omitted = 0
    tool_records = [record for record in records if record.kind == "tool" and not record.explicit_abort]
    typed_actions = any(
        str(record.payload.get("type") or "") in _COMPLETED_ITEM_TYPES.values() for record in tool_records
    )
    results: Dict[str, List[Mapping[str, Any]]] = {}
    call_ids = {call_id(r.payload) for r in tool_records if not is_result(r.payload)} - {""}
    for record in tool_records:
        if is_result(record.payload) and call_id(record.payload):
            results.setdefault(call_id(record.payload), []).append(record.payload)
    for record in tool_records:
        payload = record.payload
        identity = call_id(payload)
        if is_result(payload) and identity in call_ids:
            continue
        matched = results.get(identity, []) if not is_result(payload) else []
        state = paired_status(payload, matched)
        check_name = _first(payload, "check", "check_name", "name", "description", "test")
        event_type = str(payload.get("type", "")).lower()
        container = _normalize_container(payload)
        if (
            typed_actions
            and container is not None
            and container.encoding == "js-source"
            and state not in {"failed", "interrupted"}
        ):
            # The typed items already report each action the wrapper ran;
            # only a failure of the wrapper itself stays visible.
            continue
        commands, command_omitted, malformed = _extract_commands(container)
        patch_targets, other_targets, patch_omitted = _extract_paths(container)
        is_js_wrapper = container is not None and container.encoding == "js-source"
        # A successful JS orchestration call does not prove that every nested
        # command succeeded, or that a patch literal was actually applied.
        if state == "passed" and is_js_wrapper:
            state = "unknown"
        other.extend(other_targets)
        omitted += command_omitted + patch_omitted + malformed
        if state == "passed":
            changed.extend(patch_targets)
        else:
            other.extend(patch_targets)
        for observation in [payload, *matched]:
            targets, read_targets, count = _extract_structured_paths({
                key: value for key, value in observation.items()
                if key not in {"input", "arguments", "params", "name"}
            })
            (changed if state == "passed" else other).extend(targets)
            other.extend(read_targets)
            omitted += count
        tool_label = clean_text(check_name) or event_type or "tool"
        if commands:
            for cmd in commands:
                display = f"{cmd[:_MAX_COMMAND_LENGTH]}: {state}"
                checks.append((display, True, f"{cmd}: {state}"))
        else:
            display = f"{tool_label[:_MAX_COMMAND_LENGTH]}: {state}"
            checks.append((display, False, display))
        if commands and malformed:
            fallback_label = f"{tool_label[:_MAX_COMMAND_LENGTH]}: {state}"
            checks.append((fallback_label, False, fallback_label))
        if state == "passed":
            successful_commands.extend(f"{command}: passed" for command in commands)
            if not commands:
                unverified_tools.append(tool_label)
        elif state in {"unknown", "pending"}:
            unverified_commands.extend(f"{command}: {state}" for command in commands)
            if patch_targets:
                unverified_tools.append("apply_patch")
            if malformed or not commands:
                unverified_tools.append(tool_label)
        if state in {"failed", "interrupted"}:
            first_label = (commands[0][:_MAX_COMMAND_LENGTH] if commands else tool_label[:_MAX_COMMAND_LENGTH])
            if matched:
                detail = next((failure_text(result) for result in matched
                               if paired_status(result, []) in {"failed", "interrupted"}), failure_text(payload))
                failures.append(f"{first_label}: {state}: {detail}")
            else:
                description = _error_text(_first(payload, "error", "failure", "reason", "message"))
                if not description and commands:
                    description = commands[0][:_MAX_COMMAND_LENGTH]
                    code = _first(payload, "exit_code", "exitCode", "returncode")
                    if code is not None:
                        description += f" (exit {code})"
                failures.append(description or event_type or first_label)

    # Filter noise targets before applying the per-turn item cap so cache/temp
    # paths never crowd out real changed files.
    clean_changed, non_path_changed, dropped_changed = partition_targets(changed)
    other.extend(non_path_changed)
    changed_values, changed_omitted = _bound(clean_changed, warnings, "changed_targets")
    other_values, other_omitted = _bound(other, warnings, "other_targets")
    # Priority uses the untruncated command so long prefixes do not hide a
    # verification or a mutating suffix.
    checks.sort(key=lambda item: evidence_priority(item[2], command=item[1]))
    check_values, check_omitted = _bound(
        (value for value, _command, _full in checks),
        warnings,
        "checks",
        _MAX_COMMAND_LENGTH + len(": interrupted"),
    )
    failure_values, failure_omitted = _bound(
        failures, warnings, "failures", _MAX_COMMAND_LENGTH + 32
    )
    return {
        "changed_targets": changed_values,
        "other_targets": other_values,
        "checks": check_values,
        "failures": failure_values,
        "successful_commands": list(dict.fromkeys(successful_commands)),
        "unverified_commands": list(dict.fromkeys(unverified_commands)),
        "unverified_tools": list(dict.fromkeys(unverified_tools)),
        "omitted_count": omitted + dropped_changed + changed_omitted + other_omitted + check_omitted + failure_omitted,
    }


def _matches_include(profile: SourceProfile, thread_id: str, session_id: str, includes: Sequence[str]) -> bool:
    if not includes:
        return True
    candidates = {f"{profile.name}:{thread_id}", f"{profile.name}:{session_id}"}
    return any(item in candidates for item in includes)


def _source_ref(profile: SourceProfile, record: _Record, thread_id: str, turn_id: str) -> str:
    event = record.event_key or record.record_hash[:24]
    if len(event) > 256:
        event = _sha(event)[:64]
    return f"{profile.name}://{thread_id}/turn/{turn_id}/event/{event}"


def normalize_sessions(
    documents: Sequence[SessionDocument],
    window: TimeWindow,
    profile: SourceProfile,
    *,
    includes: Sequence[str] = (),
) -> NormalizedSessionResult:
    """Normalize already-discovered documents into deterministic turn slices."""

    from_ms, to_ms = int(window.from_ms), int(window.to_ms)
    parsed: List[_Record] = []
    for document in documents:
        if document.source != profile.name:
            raise ValueError(f"document source {document.source!r} does not match profile {profile.name!r}")
        metadata: Dict[str, Any] = {
            "thread_id": document.conversation_id,
            "session_id": document.session_id or document.conversation_id,
            "workspace": document.workspace,
            "title": document.title,
            "agent_path": document.agent_path,
            "parent_thread_id": document.parent_conversation_id,
            "parent_turn_id": document.parent_turn_id,
            **dict(document.source_meta or {}),
        }
        forked_from = metadata.get("forked_from_id")
        if isinstance(forked_from, str) and forked_from.strip():
            # Only the exact structured field establishes fork lineage.  It
            # takes precedence over a stale parent hint while preserving the
            # explicit marker for the no-delegation branch below.
            metadata["forked_from_id"] = forked_from.strip()
            metadata["parent_thread_id"] = forked_from.strip()
        current_turn: Optional[str] = None
        current_workspace: Optional[str] = metadata.get("workspace")
        for line_no, raw in enumerate(document.records, start=1):
            current_payload = _completed_item_payload(payload_of(raw))
            timestamp_ms = parse_timestamp(raw.get("timestamp"))
            current_turn = _turn_from_record(raw, current_payload, current_turn)
            outer_type = str(raw.get("type") or "").lower()
            inner_type = str(current_payload.get("type") or "").lower()
            if outer_type == "turn_context" or inner_type == "turn_context":
                ctx_cwd = _first(current_payload, "cwd", "workspace", "workdir")
                if ctx_cwd:
                    current_workspace = str(ctx_cwd)
            kind, role, text, final, injected_sections, all_injected, truncated_chars = _classify(
                raw, current_payload, profile
            )
            explicit_abort, abort_reason = _explicit_abort(current_payload, raw)
            event_id = _event_id(raw, current_payload)
            record_hash = _sha({key: value for key, value in raw.items() if key != "_evidence_record"})
            if current_turn is None and kind in {"user", "agent", "tool"}:
                current_turn = f"turn-{event_id or record_hash[:24]}"
            turn_id = current_turn or f"event-{record_hash[:24]}"
            parsed.append(
                _Record(
                    raw=raw,
                    payload=current_payload,
                    timestamp_ms=timestamp_ms,
                    line_no=line_no,
                    record_hash=record_hash,
                    event_key=event_id or record_hash[:32],
                    thread_id=str(metadata["thread_id"]),
                    session_id=str(metadata["session_id"]),
                    turn_id=str(turn_id),
                    kind=kind,
                    role=role,
                    text=text,
                    final=final,
                    metadata=metadata,
                    file_locator=document.locator,
                    incomplete_tail=document.incomplete_tail,
                    malformed=document.malformed,
                    explicit_abort=explicit_abort,
                    abort_reason=abort_reason,
                    injected_sections=injected_sections,
                    text_truncated_chars=truncated_chars,
                    all_injected=all_injected,
                    task_complete=(outer_type == "task_complete" or inner_type == "task_complete"),
                    turn_workspace=current_workspace,
                )
            )

    deduped: List[_Record] = []
    seen_events: set[Tuple[str, str]] = set()
    for record in sorted(
        parsed,
        key=lambda item: (
            item.timestamp_ms is None,
            item.timestamp_ms or 0,
            item.file_locator,
            item.line_no,
        ),
    ):
        event_key = (record.thread_id, record.event_key)
        if event_key in seen_events:
            continue
        seen_events.add(event_key)
        deduped.append(record)

    groups: Dict[Tuple[str, str], List[_Record]] = {}
    for record in deduped:
        groups.setdefault((record.thread_id, record.turn_id), []).append(record)
    for records in groups.values():
        records.sort(
            key=lambda item: (
                item.timestamp_ms is None,
                item.timestamp_ms or 0,
                item.file_locator,
                item.line_no,
            )
        )

    # A fork may replay a parent's turn under a different thread id.  Build
    # this map before projection so an inherited fork turn can be dropped only
    # when its parent group is part of this normalization input (and selected
    # by the same include filter).
    group_included: Dict[Tuple[str, str], bool] = {}
    fork_parents: Dict[Tuple[str, str], str] = {}
    for group_key, records in groups.items():
        thread_id, _turn_id = group_key
        metadata = records[0].metadata
        group_included[group_key] = _matches_include(
            profile,
            thread_id,
            str(metadata.get("session_id", thread_id)),
            includes,
        )
        forked_from = metadata.get("forked_from_id")
        if isinstance(forked_from, str) and forked_from.strip() and forked_from.strip() != thread_id:
            fork_parents[group_key] = forked_from.strip()

    spawn_parents: Dict[str, Tuple[str, str]] = {}
    for record in deduped:
        ptype = str(record.payload.get("type", "")).lower()
        child_thread = record.payload.get("new_thread_id") if ptype == "collab_agent_spawn_end" else None
        if child_thread:
            spawn_parents[str(child_thread)] = (record.thread_id, record.turn_id)

    parent_keys: set[Tuple[str, str, str]] = set()
    for (thread_id, _turn_id), records in groups.items():
        for record in records:
            if record.kind in {"user", "agent"} and record.text:
                parent_keys.add((thread_id, record.role or "", _norm_for_dedupe(record.text)))

    global_warnings: List[str] = []
    format_drift: Counter[str] = Counter()
    slices: List[Dict[str, Any]] = []
    omission_records: List[Dict[str, Any]] = []
    context_only_turns_excluded = 0
    approval_verdicts_excluded = 0
    pending_abort_without_work: Dict[int, Dict[str, Any]] = {}
    child_slices: List[Dict[str, Any]] = []
    for (thread_id, turn_id), records in groups.items():
        metadata = records[0].metadata
        if not _matches_include(profile, thread_id, str(metadata.get("session_id", thread_id)), includes):
            continue
        if any(turn_id.startswith(prefix) for prefix in profile.context_only_turn_prefixes):
            # Some Responses-family applications materialize referenced task
            # history as synthetic turns at import time.  The structured
            # native id is the authority: their text is useful context for the
            # live Agent, but it is not work that happened at this timestamp.
            context_only_turns_excluded += 1
            continue
        fork_parent = fork_parents.get((thread_id, turn_id))
        if fork_parent:
            parent_key = (fork_parent, turn_id)
            if parent_key in groups and group_included.get(parent_key, False):
                # The parent's turn is authoritative.  The fork copy is
                # context only and must not become a competing Slice or a
                # delegation candidate.
                continue
        meaningful = [record for record in records if record.kind in {"user", "agent", "tool"}]
        unknown_records = [
            record
            for record in records
            if record.kind == "other"
            and record.timestamp_ms is not None
            and from_ms <= record.timestamp_ms < to_ms
        ]
        if not meaningful:
            if unknown_records:
                unknown_types = sorted(
                    {
                        str(record.payload.get("type") or record.raw.get("type") or "unknown")
                        for record in unknown_records
                    }
                )
                global_warnings.append(
                    f"unsupported_format:{thread_id}:{turn_id}:" + ",".join(unknown_types[:4])
                )
            continue
        in_window = [
            record
            for record in meaningful
            if record.timestamp_ms is not None and from_ms <= record.timestamp_ms < to_ms
        ]
        if not in_window:
            continue

        warnings: List[str] = []
        quality_flags: List[str] = []
        turn_omissions: List[str] = []
        format_drift.update(
            str(record.payload.get("type") or record.raw.get("type") or "unknown")
            for record in unknown_records
        )
        if any(record.timestamp_ms is None for record in meaningful):
            warnings.append("missing_event_timestamp")
        if profile.include_incomplete_tail_warning and any(record.incomplete_tail for record in records):
            warnings.append("incomplete_tail")
        source_corrupt = any(record.malformed for record in records)
        if source_corrupt:
            warnings.append("source_contains_malformed_record")

        blocks: List[Dict[str, Any]] = []
        block_keys: set[Tuple[str, str]] = set()
        truncated_block_chars = 0
        for record in records:
            if record.kind != "user" or not record.text:
                continue
            for section in record.injected_sections:
                turn_omissions.append(f"injected_section:{section}")
            truncated_block_chars += record.text_truncated_chars
            key = (record.role or "self", _norm_for_dedupe(record.text))
            if key in block_keys:
                continue
            block_keys.add(key)
            origin = "system_injected" if record.all_injected else classify_origin("self", record.text)
            blocks.append(
                {
                    "kind": "message",
                    "author_role": "self",
                    "origin": origin,
                    "at": iso_from_ms(record.timestamp_ms),
                    "text": record.text,
                    # Immutable slices never encode window-relative context, so
                    # midnight-crossing turns keep one stable revision and stay
                    # readable in both days' windows.
                    "context": False,
                    "source_refs": [_source_ref(profile, record, thread_id, turn_id)],
                }
            )

        agent_records = [record for record in records if record.kind == "agent" and record.text]
        final_records = [record for record in agent_records if record.final]
        has_task_complete = any(record.task_complete for record in records)
        confirmed_final = bool(final_records) or (bool(agent_records) and has_task_complete)
        selected = (final_records or agent_records)[-1:] if (final_records or agent_records) else []
        abort_records = [record for record in records if record.explicit_abort]
        if selected:
            record = selected[0]
            truncated_block_chars += record.text_truncated_chars
            key = ("agent", _norm_for_dedupe(record.text))
            if key not in block_keys:
                blocks.append(
                    {
                        "kind": "agent_message",
                        "author_role": "agent",
                        "origin": "agent",
                        "at": iso_from_ms(record.timestamp_ms),
                        "text": record.text,
                        "context": False,
                        "source_refs": [_source_ref(profile, record, thread_id, turn_id)],
                    }
                )
        elif not abort_records:
            warnings.append("incomplete:missing_final_message")
            quality_flags.append("no_readable_outcome")
        if not confirmed_final and agent_records and not abort_records:
            warnings.append("incomplete:final_message_unconfirmed")
            quality_flags.append("unconfirmed_outcome")
        if truncated_block_chars:
            warnings.append(f"block_text_omitted:{truncated_block_chars}")
        if len(blocks) > MAX_BLOCKS:
            dropped_blocks = len(blocks) - MAX_BLOCKS
            blocks = [*blocks[: MAX_BLOCKS - 1], blocks[-1]]
            warnings.append(f"blocks_omitted:{dropped_blocks}")

        omitted_types = sorted(
            {
                str(record.payload.get("type") or record.raw.get("type") or "known_noise")
                for record in records
                if record.kind == "noise"
            }
        )
        turn_omissions.extend(f"source_noise:{item}" for item in omitted_types)
        rolled_back = sum(
            int(record.payload.get("num_turns") or 0)
            for record in records
            if str(record.payload.get("type") or "") == _ROLLBACK_TYPE
        )
        if rolled_back:
            quality_flags.append(f"thread_rolled_back:{rolled_back}")

        tool_observations = _tool_summary(records, warnings)
        execution_evidence = build_execution_evidence(
            changed_targets=tool_observations["changed_targets"],
            other_targets=tool_observations["other_targets"],
            checks=tool_observations["checks"],
            failures=tool_observations["failures"],
            omitted_count=tool_observations["omitted_count"],
        )
        tool_refs = [
            _source_ref(profile, record, thread_id, turn_id)
            for record in records
            if record.kind == "tool" and not record.explicit_abort
        ]
        summary_refs = _bound_refs(
            tool_refs, warnings, "execution_evidence_source_refs", _MAX_SUMMARY_REFS
        )
        if summary_refs:
            execution_evidence["source_refs"] = summary_refs
        source_refs = _bound_refs(
            [ref for block in blocks for ref in block.get("source_refs", [])] + summary_refs,
            warnings,
            "source_refs",
            _MAX_SOURCE_REFS,
        )
        timestamps = [record.timestamp_ms for record in meaningful if record.timestamp_ms is not None]
        started_ms = min(timestamps) if timestamps else from_ms
        ended_ms = max(timestamps) if timestamps else started_ms
        if ended_ms <= started_ms:
            ended_ms = started_ms + 1

        spawn_parent = spawn_parents.get(thread_id)
        parent_thread_id = fork_parent or metadata.get("parent_thread_id") or (
            spawn_parent[0] if spawn_parent else None
        )
        parent_turn_id = metadata.get("parent_turn_id") or (
            spawn_parent[1] if spawn_parent else None
        )
        is_fork = bool(fork_parent)
        is_child = bool(parent_thread_id)
        if is_child and not is_fork and parent_turn_id and str(parent_turn_id) == turn_id:
            own_records = [
                record
                for record in meaningful
                if not (
                    record.kind in {"user", "agent"}
                    and (record.role or "", _norm_for_dedupe(record.text))
                    in {
                        (role, text)
                        for parent_thread, role, text in parent_keys
                        if parent_thread == str(parent_thread_id)
                    }
                )
            ]
            if not own_records:
                continue

        # Pure approval-reviewer "allow" turns (injected prompt + allow verdict,
        # zero execution evidence) carry no work fact and would bloat slices/FTS.
        has_user_prose = any(block.get("origin") == "user" for block in blocks)
        has_any_tool_evidence = any(
            execution_evidence.get(key)
            for key in ("changed_targets", "other_targets", "tool_calls", "verifications", "failures")
        )
        if (
            not has_user_prose
            and not has_any_tool_evidence
            and selected
            and is_allow_approval_verdict(selected[0].text)
        ):
            approval_verdicts_excluded += 1
            continue

        completeness = classify_warnings(warnings, source_corrupt=source_corrupt)
        # ``session_id`` identifies a fork family in Responses-family logs;
        # multiple child threads can legitimately reuse the same native turn
        # id while producing different results.  Keep the established root
        # session identity for a primary thread, but use session_meta ``id``
        # (thread_id) for child conversation/stable identity.
        root_session_id = str(metadata.get("session_id") or thread_id)
        conversation_id = thread_id if is_child else root_session_id
        turn_workspace = next(
            (record.turn_workspace for record in reversed(records) if record.turn_workspace),
            metadata.get("workspace"),
        )
        item_source_meta = {
            "thread_id": thread_id,
            "session_id": root_session_id,
            "agent_path": metadata.get("agent_path"),
            "parent_thread_id": parent_thread_id,
            "parent_turn_id": parent_turn_id,
        }
        for key, value in metadata.items():
            if key not in {
                "thread_id",
                "session_id",
                "workspace",
                "title",
                "agent_path",
                "parent_thread_id",
                "parent_turn_id",
            }:
                item_source_meta[key] = value
        item_source_meta["evidence_records"] = [
            {**record.raw["_evidence_record"], "ref": _source_ref(profile, record, thread_id, turn_id)}
            for record in records if record.kind == "tool" and isinstance(record.raw.get("_evidence_record"), Mapping)
        ]
        item: Dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "slice_id": stable_slice_id(profile.name, conversation_id, "turn", turn_id),
            "source": profile.name,
            "conversation": {"id": conversation_id, "title": metadata.get("title")},
            "native_unit": {"kind": "turn", "id": turn_id},
            "started_at": iso_from_ms(started_ms),
            "ended_at": iso_from_ms(ended_ms),
            "workspace": turn_workspace,
            "blocks": blocks,
            "execution_evidence": execution_evidence,
            "delegations": [],
            "content_completeness": completeness["content_completeness"],
            "turn_completion": "completed" if confirmed_final else (
                "interrupted_with_result" if abort_records else "incomplete"
            ),
            "provenance_trimmed": completeness["provenance_trimmed"],
            "quality_flags": list(dict.fromkeys(quality_flags)),
            "omissions": list(dict.fromkeys(turn_omissions)),
            "warnings": list(dict.fromkeys(warnings)),
            "source_refs": source_refs,
            "source_meta": item_source_meta,
            "adapter": {"name": profile.name, "version": profile.adapter_version},
        }
        if abort_records and not confirmed_final:
            # Delegation outcomes are attached below; retain a candidate until
            # that pass so a completed child can count as substantive work.
            if not has_substantive_result(
                execution_evidence,
                successful_commands=tool_observations.get("successful_commands", []),
                unverified_commands=tool_observations.get("unverified_commands", []),
                unverified_tools=tool_observations.get("unverified_tools", []),
            ):
                pending_abort_without_work[id(item)] = {
                    "source": profile.name,
                    "conversation": {"id": conversation_id},
                    "native_unit": {"kind": "turn", "id": turn_id},
                    "at": iso_from_ms(abort_records[-1].timestamp_ms or ended_ms),
                    "reason": OMISSION_REASON_EXPLICIT_ABORT,
                    "source_ref": _source_ref(profile, abort_records[-1], thread_id, turn_id),
                    "adapter": {"name": profile.name, "version": profile.adapter_version},
                }
        slices.append(item)
        if is_child and not is_fork:
            child_slices.append(item)

    by_thread_turn = {
        (str(item["source_meta"]["thread_id"]), str(item["native_unit"]["id"])): item
        for item in slices
    }
    delegation_candidates: Dict[
        int, List[Tuple[Tuple[int, int, str, str], Dict[str, Any], Dict[str, Any]]]
    ] = {}
    for child in child_slices:
        parent_thread = child["source_meta"].get("parent_thread_id")
        parent_turn = child["source_meta"].get("parent_turn_id")
        if not parent_thread:
            continue
        parent = by_thread_turn.get((str(parent_thread), str(parent_turn))) if parent_turn else None
        if parent is None:
            candidates = sorted(
                (
                    item
                    for item in slices
                    if str(item["source_meta"]["thread_id"]) == str(parent_thread)
                ),
                key=lambda item: (item.get("started_at") or "", item.get("slice_id") or ""),
            )
            if candidates:
                child_start = child.get("started_at") or ""
                overlapping = [
                    item
                    for item in candidates
                    if (item.get("started_at") or "") <= child_start <= (item.get("ended_at") or "")
                ]
                if overlapping:
                    parent = overlapping[-1]
                else:
                    preceding = [
                        item for item in candidates if (item.get("started_at") or "") <= child_start
                    ]
                    parent = preceding[-1] if preceding else candidates[0]
        if parent is None:
            continue
        outcomes = [
            block.get("text", "") for block in child.get("blocks", [])
            if block.get("kind") == "agent_message"
        ]
        raw_result = outcomes[-1] if outcomes else None
        if raw_result and any(
            _norm_for_dedupe(raw_result) == _norm_for_dedupe(text)
            for block in parent.get("blocks", [])
            if block.get("kind") == "agent_message"
            for text in [block.get("text", "")]
        ):
            continue
        raw_task = next(
            (block.get("text") for block in child.get("blocks", []) if block.get("kind") == "message"),
            None,
        )
        task, task_truncated = _clip_text(raw_task, _MAX_DELEGATION_TASK_LENGTH)
        result, result_truncated = _clip_text(raw_result, _MAX_DELEGATION_RESULT_LENGTH)
        delegation_warnings: List[str] = []
        if task_truncated:
            delegation_warnings.append("task_truncated")
        if result_truncated:
            delegation_warnings.append("result_truncated")
        child_refs = [
            ref for block in child.get("blocks", []) for ref in block.get("source_refs", [])
        ]
        summary = child.get("execution_evidence")
        if isinstance(summary, Mapping):
            child_refs.extend(summary.get("source_refs", []))
        delegation = {
            "agent_id": child["source_meta"]["thread_id"],
            "thread_id": child["source_meta"]["thread_id"],
            "child_thread_id": child["source_meta"]["thread_id"],
            "turn_id": child["native_unit"]["id"],
            "agent_path": child["source_meta"].get("agent_path"),
            "task": task,
            "status": "complete" if result else "incomplete",
            "result": result,
            "source_refs": _bound_refs(
                child_refs,
                delegation_warnings,
                "delegation_source_refs",
                _MAX_DELEGATION_REFS,
            ),
        }
        if delegation_warnings:
            delegation["warnings"] = delegation_warnings
            parent.setdefault("warnings", []).extend(
                f"delegation_{warning}" for warning in delegation_warnings
            )
        rank = (
            0 if result else 1,
            0
            if parent_turn and str(parent.get("native_unit", {}).get("id")) == str(parent_turn)
            else 1,
            str(child["source_meta"]["thread_id"]),
            str(child["native_unit"]["id"]),
        )
        delegation_candidates.setdefault(id(parent), []).append((rank, delegation, parent))

    for candidates in delegation_candidates.values():
        candidates.sort(key=lambda value: value[0])
        parent = candidates[0][2]
        retained = candidates[:_MAX_DELEGATIONS]
        omitted = max(0, len(candidates) - len(retained))
        parent["delegations"] = [value[1] for value in retained]
        if omitted:
            parent.setdefault("warnings", []).append(f"delegations_omitted:{omitted}")
        parent_refs = [
            ref for block in parent.get("blocks", []) for ref in block.get("source_refs", [])
        ]
        summary = parent.get("execution_evidence")
        if isinstance(summary, Mapping):
            parent_refs.extend(summary.get("source_refs", []))
        parent_refs.extend(ref for item in retained for ref in item[1].get("source_refs", []))
        parent["source_refs"] = _bound_refs(
            parent_refs,
            parent.setdefault("warnings", []),
            "source_refs",
            _MAX_SOURCE_REFS,
        )
        parent["warnings"] = list(dict.fromkeys(parent.get("warnings", [])))
        # Linking delegations can add trim warnings after the turn was first
        # assessed, so the parent's completeness is restated from its final
        # warning set rather than left at the earlier value.
        restated = classify_warnings(
            parent["warnings"],
            source_corrupt=parent.get("content_completeness") == "truncated",
        )
        parent["content_completeness"] = restated["content_completeness"]
        parent["provenance_trimmed"] = restated["provenance_trimmed"]

    # Explicit aborts with no observable work and no words of the person's own
    # become contentless omission records.  A completed delegation linked in
    # the pass above rescues the parent turn as an interrupted result.
    retained: List[Dict[str, Any]] = []
    for item in slices:
        omission = pending_abort_without_work.get(id(item))
        if omission is not None:
            if has_substantive_result(
                item.get("execution_evidence") or {},
                completed_delegations=(
                    value for value in item.get("delegations") or []
                    if isinstance(value, Mapping)
                ),
            ):
                item["turn_completion"] = "interrupted_with_result"
                retained.append(item)
            elif has_own_words(item):
                item["turn_completion"] = "incomplete"
                item["quality_flags"] = [*item["quality_flags"], INTERRUPTED_FLAG]
                retained.append(item)
            else:
                omission_records.append(omission)
        else:
            retained.append(item)
    slices = retained
    finalized_omissions: List[Dict[str, Any]] = []
    for value in omission_records:
        try:
            identity = stable_omission_id(
                str(value["source"]),
                str(value["conversation"]["id"]),
                str(value["native_unit"]["kind"]),
                str(value["native_unit"]["id"]),
                str(value["reason"]),
            )
            finalized = dict(value)
            finalized["omission_id"] = identity
            finalized_omissions.append(finalized)
        except (KeyError, TypeError, SessionValidationError):
            global_warnings.append("invalid_omission")

    drift = format_drift_warning(format_drift)
    if drift:
        global_warnings.append(drift)
    slices.sort(key=lambda item: (item.get("started_at") or "", item.get("slice_id") or ""))
    return NormalizedSessionResult(
        slices=tuple(slices),
        omissions=tuple(finalized_omissions),
        warnings=tuple(dict.fromkeys(global_warnings)),
        stats={
            "records_examined": len(parsed),
            "records_deduplicated": len(parsed) - len(deduped),
            "known_noise_records": sum(1 for record in deduped if record.kind == "noise"),
            "context_only_turns_excluded": context_only_turns_excluded,
            "approval_verdicts_excluded": approval_verdicts_excluded,
            "omissions": len(finalized_omissions),
        },
    )


__all__ = [
    "NormalizedSessionResult",
    "SessionDocument",
    "SourceProfile",
    "bound_block_text",
    "build_session_document",
    "clean_text",
    "iso_from_ms",
    "normalize_sessions",
    "parse_timestamp",
    "payload_of",
    "thread_from_record",
]
