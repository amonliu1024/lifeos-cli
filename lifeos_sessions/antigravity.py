"""AntiGravity CLI source adapter.

AntiGravity CLI stores per-conversation transcripts under
``~/.gemini/antigravity-cli/brain/<conversation-id>/.system_generated/logs/``
(``transcript_full.jsonl`` with ``transcript.jsonl`` fallback) and optional
metadata in ``~/.gemini/antigravity-cli/conversation_summaries.db``.

This adapter owns only source discovery, read-only SQLite enrichment,
transcript projection onto the shared Responses-shaped normalizer, and
checkpointing.  It never reads ``history.jsonl``, ``settings.json``, or binary
protobuf state, and never writes to the AntiGravity directory.
"""

from __future__ import annotations

import json
import os
import re
import sqlite3
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple
from urllib.parse import unquote, urlparse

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
from .semantics import classify_warnings, strip_injected_sections


ADAPTER_NAME = "antigravity"
ADAPTER_VERSION = "2"
SOURCE_FORMAT = "antigravity-cli-transcript-jsonl"

_NON_DEGRADING_WARNINGS = ("index_unavailable:", "index_entry_missing:")
_NOISE_TYPES = frozenset({"system_message"})
_TOOL_TYPES = frozenset({"ag_tool_call", "ag_tool_result"})

_COMMAND_EXIT_RE = re.compile(r"(?m)^Command exited with code (-?\d+)\.\s*$")
_COMMAND_OUTPUT_MARKER_RE = re.compile(r"(?m)^Command output:\s*$")
_WRITE_TOOLS = frozenset({"write_file", "edit_file", "write_to_file", "replace_file_content", "multi_replace_file_content"})
_TERMINAL_DONE_STATUSES = frozenset({"DONE", "COMPLETED", "COMPLETE", ""})
_TERMINAL_ABORT_STATUSES = frozenset({"CANCELLED", "CANCELED", "ABORTED"})


@dataclass(frozen=True)
class _IndexEntry:
    conversation_id: str
    title: Optional[str]
    workspace: Optional[str]
    parent_conversation_id: Optional[str]
    last_modified_ms: Optional[int]

    @property
    def fingerprint(self) -> str:
        payload = {
            "conversation_id": self.conversation_id,
            "title": self.title,
            "workspace": self.workspace,
            "parent_conversation_id": self.parent_conversation_id,
            "last_modified_ms": self.last_modified_ms,
        }
        return sha256_canonical(payload)


@dataclass
class _FileRead:
    path: Path
    locator: str
    checkpoint_key: str
    conversation_id: str
    entry: Optional[_IndexEntry]
    records: List[Mapping[str, Any]]
    projected: List[Mapping[str, Any]]
    last_hash: Optional[str]
    min_timestamp_ms: Optional[int]
    max_timestamp_ms: Optional[int]
    incomplete_tail: bool
    malformed: bool
    used_compact_fallback: bool
    projection_warnings: List[str]
    turn_warnings: Dict[str, List[str]]
    turn_quality_flags: Dict[str, List[str]] = field(default_factory=dict)


def default_antigravity_roots(home: Optional[Path] = None) -> List[Path]:
    """Return known AntiGravity session roots (standalone CLI and T3 antigravity-acp)."""
    base_home = home or Path.home()
    roots = [base_home / ".gemini" / "antigravity-cli"]
    t3_provider_dir = base_home / ".t3" / "userdata" / "providers" / "antigravity"
    if t3_provider_dir.is_dir():
        roots.extend(
            path
            for path in sorted(t3_provider_dir.glob("*/antigravity-acp"), key=lambda item: str(item))
            if path.is_dir()
        )
    return roots


def _is_within(root: Path, path: Path) -> bool:
    try:
        path.relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _decode_workspace_uris(raw: Any) -> Optional[str]:
    if not raw or not isinstance(raw, str):
        return None
    try:
        decoded = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(decoded, list):
        return None
    for item in decoded:
        if not isinstance(item, str) or not item.strip():
            continue
        text = item.strip()
        if text.startswith("file://"):
            parsed = urlparse(text)
            if parsed.path:
                return unquote(parsed.path)
        elif text.startswith("/"):
            return text
    return None


def _extract_user_text(content: Any) -> Tuple[str, List[str]]:
    """Extract real user text, stripping outermost ``<USER_REQUEST>`` and wrapper tags."""

    if not isinstance(content, str):
        text = clean_text(content)
        return strip_injected_sections(text)
    stripped, outer_tags = strip_injected_sections(content)
    open_tag = "<USER_REQUEST>"
    close_tag = "</USER_REQUEST>"
    start = stripped.find(open_tag)
    end = stripped.rfind(close_tag)
    if start >= 0 and end > start:
        inner = stripped[start + len(open_tag):end]
    else:
        inner = stripped
    cleaned, inner_tags = strip_injected_sections(inner)
    return clean_text(cleaned), list(dict.fromkeys([*outer_tags, *inner_tags]))


def _compact_tool_input(tool_name: str, args: Mapping[str, Any]) -> Dict[str, Any]:
    if tool_name == "run_command":
        cmd = clean_text(args.get("CommandLine") or args.get("command") or args.get("cmd"))
        return {"command": cmd} if cmd else {}
    if tool_name in _WRITE_TOOLS or tool_name == "read_file":
        path = clean_text(args.get("Path") or args.get("TargetFile") or args.get("path") or args.get("file"))
        return {"path": path} if path else {}
    if tool_name == "invoke_subagent":
        summary: Dict[str, Any] = {}
        for src_key, dst_key in (("TypeName", "type"), ("Role", "role")):
            val = clean_text(args.get(src_key))
            if val:
                summary[dst_key] = val
        return summary
    compact: Dict[str, Any] = {}
    for src_key, dst_key in (
        ("Path", "path"),
        ("TargetFile", "path"),
        ("path", "path"),
        ("CommandLine", "command"),
        ("command", "command"),
        ("query", "query"),
        ("url", "url"),
    ):
        if dst_key in compact:
            continue
        val = clean_text(args.get(src_key))
        if val:
            compact[dst_key] = val[:400]
    return compact


def _changed_targets(tool_name: str, args: Mapping[str, Any]) -> List[str]:
    if tool_name not in _WRITE_TOOLS:
        return []
    path = clean_text(args.get("Path") or args.get("TargetFile") or args.get("path"))
    return [path] if path else []


def _parse_exit_code(content: Any) -> Optional[int]:
    """Read the header exit code line before ``Command output:`` so stdout cannot spoof it."""

    if not isinstance(content, str) or not content:
        return None
    marker = _COMMAND_OUTPUT_MARKER_RE.search(content)
    header = content[:marker.start()] if marker else content
    match = _COMMAND_EXIT_RE.search(header)
    if not match:
        return None
    try:
        return int(match.group(1))
    except (TypeError, ValueError):
        return None


def _match_pending_call(
    pending_calls: List[Tuple[str, str, Optional[str]]],
    record: Mapping[str, Any],
) -> Tuple[Optional[str], str]:
    """Match a GENERIC step by explicit call id / tool name before falling back to FIFO."""

    if not pending_calls:
        return None, "tool"
    raw_id = clean_text(record.get("tool_call_id") or record.get("call_id") or record.get("callId"))
    if raw_id:
        for index, (cid, tname, native_id) in enumerate(pending_calls):
            if native_id == raw_id or cid == raw_id:
                pending_calls.pop(index)
                return cid, tname
    raw_name = clean_text(record.get("tool_name") or record.get("name"))
    if raw_name:
        for index, (cid, tname, _native_id) in enumerate(pending_calls):
            if tname == raw_name:
                pending_calls.pop(index)
                return cid, tname
    cid, tname, _native_id = pending_calls.pop(0)
    return cid, tname


def _project_records(
    records: Sequence[Mapping[str, Any]],
    conversation_id: str,
    locator: str,
    *,
    entry: Optional[_IndexEntry],
    used_compact_fallback: bool,
) -> Tuple[List[Mapping[str, Any]], List[str], Dict[str, List[str]], Dict[str, List[str]]]:
    warnings: List[str] = []
    turn_warnings: Dict[str, List[str]] = {}
    turn_quality_flags: Dict[str, List[str]] = {}
    first_ts = next(
        (parse_timestamp(record.get("created_at")) for record in records if parse_timestamp(record.get("created_at")) is not None),
        None,
    )
    projected: List[Mapping[str, Any]] = [
        {
            "timestamp": iso_from_ms(first_ts),
            "type": "session_meta",
            "payload": {
                "id": conversation_id,
                "session_id": conversation_id,
                "cwd": entry.workspace if entry else None,
                "parent_thread_id": entry.parent_conversation_id if entry else None,
            },
        }
    ]
    if used_compact_fallback:
        warnings.append(f"antigravity_compact_transcript:{locator}")

    current_turn: Optional[str] = None
    pending_calls: List[Tuple[str, str, Optional[str]]] = []
    # Track the last spoken assistant record per turn so a turn that ends
    # cleanly after a final tool call (e.g. ``update_steps`` / ``notify_user``)
    # still promotes its last spoken message when no abort/error occurred.
    last_spoken_by_turn: Dict[str, Dict[str, Any]] = {}
    turn_has_final: set[str] = set()
    turn_aborted_or_errored: set[str] = set()

    for line_no, record in enumerate(records, start=1):
        step_index = record.get("step_index")
        step_id = f"step-{step_index}" if isinstance(step_index, int) and not isinstance(step_index, bool) else f"line-{line_no}"
        timestamp = iso_from_ms(parse_timestamp(record.get("created_at")))
        step_type = str(record.get("type") or "").strip()
        step_source = str(record.get("source") or "").strip()
        step_status = str(record.get("status") or "").strip().upper()
        evidence = record.get("_evidence_record")

        if used_compact_fallback and isinstance(record.get("truncated_fields"), list) and record["truncated_fields"]:
            if current_turn:
                turn_warnings.setdefault(current_turn, []).append("antigravity_compact_transcript_truncated")
            else:
                warnings.append(f"antigravity_compact_transcript_truncated:{locator}:{step_id}")

        if step_type == "USER_INPUT":
            current_turn = step_id
            pending_calls.clear()
            if isinstance(record.get("media"), Sequence) and not isinstance(record.get("media"), (str, bytes, bytearray)) and record["media"]:
                turn_warnings.setdefault(current_turn, []).append("antigravity_media_unparsed")
                turn_quality_flags.setdefault(current_turn, []).append("has_unparsed_media")
            user_text, _tags = _extract_user_text(record.get("content"))
            projected.append(
                {
                    "timestamp": timestamp,
                    "type": "message",
                    "id": step_id,
                    "payload": {
                        "turn_id": current_turn,
                        "role": "user",
                        "content": [{"type": "text", "text": user_text}] if user_text else [],
                    },
                }
            )
            continue

        base_payload: Dict[str, Any] = {}
        if current_turn:
            base_payload["turn_id"] = current_turn

        if step_type == "PLANNER_RESPONSE":
            raw_calls = record.get("tool_calls")
            tool_calls = [item for item in raw_calls if isinstance(item, Mapping)] if isinstance(raw_calls, list) else []
            for idx, tc in enumerate(tool_calls):
                native_id = clean_text(tc.get("id") or tc.get("call_id")) or None
                cid = native_id or f"{step_id}:tc:{idx}"
                tname = clean_text(tc.get("name")) or "tool"
                targs = tc.get("args") if isinstance(tc.get("args"), Mapping) else {}
                pending_calls.append((cid, tname, native_id))
                call_record: Dict[str, Any] = {
                    "timestamp": timestamp,
                    "type": "message",
                    "id": cid,
                    "payload": {
                        **base_payload,
                        "type": "ag_tool_call",
                        "call_id": cid,
                        "name": tname,
                        "input": _compact_tool_input(tname, targs),
                        "changed_targets": _changed_targets(tname, targs),
                    },
                }
                if evidence:
                    call_record["_evidence_record"] = evidence
                projected.append(call_record)

            content_text = clean_text(record.get("content"))
            if content_text:
                is_final = (not tool_calls) and (step_status in _TERMINAL_DONE_STATUSES)
                msg_payload: Dict[str, Any] = {
                    **base_payload,
                    "role": "assistant",
                    "content": [{"type": "text", "text": content_text}],
                }
                if is_final:
                    msg_payload["phase"] = "final"
                    if current_turn:
                        turn_has_final.add(current_turn)
                elif current_turn and step_status in _TERMINAL_DONE_STATUSES:
                    last_spoken_by_turn[current_turn] = msg_payload
                projected.append(
                    {
                        "timestamp": timestamp,
                        "type": "message",
                        "id": step_id,
                        "payload": msg_payload,
                    }
                )

            if step_status in _TERMINAL_ABORT_STATUSES:
                if current_turn:
                    turn_aborted_or_errored.add(current_turn)
                projected.append(
                    {
                        "timestamp": timestamp,
                        "type": "event_msg",
                        "id": f"{step_id}:abort",
                        "payload": {
                            **base_payload,
                            "type": "turn_aborted",
                            "reason": step_status.lower(),
                        },
                    }
                )
            elif step_status == "ERROR" or record.get("error"):
                if current_turn:
                    turn_aborted_or_errored.add(current_turn)
                projected.append(
                    {
                        "timestamp": timestamp,
                        "type": "event_msg",
                        "id": f"{step_id}:error",
                        "payload": {
                            **base_payload,
                            "type": "error",
                            "message": clean_text(record.get("error")) or "planner response error",
                        },
                    }
                )
            continue

        if step_type == "GENERIC":
            cid, tname = _match_pending_call(pending_calls, record)
            exit_code = _parse_exit_code(record.get("content")) if tname in {"run_command", "tool"} else None
            err_text = clean_text(record.get("error"))
            if step_status in _TERMINAL_ABORT_STATUSES:
                tool_status = "interrupted"
            elif step_status == "ERROR" or err_text or (exit_code is not None and exit_code != 0):
                tool_status = "error"
            elif step_status == "RUNNING":
                tool_status = "running"
            elif step_status in _TERMINAL_DONE_STATUSES:
                tool_status = "complete"
            else:
                tool_status = "unknown"

            payload: Dict[str, Any] = {
                **base_payload,
                "type": "ag_tool_result",
                "name": tname,
                "status": tool_status,
            }
            if cid:
                payload["call_id"] = cid
            if exit_code is not None:
                payload["exit_code"] = exit_code
            if tool_status in {"error", "interrupted"}:
                if err_text:
                    payload["error"] = err_text
                elif exit_code is not None and exit_code != 0:
                    payload["error"] = f"{tname} exited with code {exit_code}"
                else:
                    payload["error"] = f"{tname} {tool_status}"
            result_record: Dict[str, Any] = {
                "timestamp": timestamp,
                "type": "message",
                "id": step_id,
                "payload": payload,
            }
            if evidence:
                result_record["_evidence_record"] = evidence
            projected.append(result_record)
            continue

        if step_type == "SYSTEM_MESSAGE" or step_source == "SYSTEM":
            projected.append(
                {
                    "timestamp": timestamp,
                    "type": "event_msg",
                    "id": step_id,
                    "payload": {**base_payload, "type": "system_message"},
                }
            )
            continue

        projected.append(
            {
                "timestamp": timestamp,
                "type": step_type or "antigravity_unknown_step",
                "id": step_id,
                "payload": base_payload,
            }
        )

    # If a completed turn ended with a spoken response alongside a finished
    # tool call (no pending calls left, no abort/error), confirm it as final.
    for turn_id, msg_payload in last_spoken_by_turn.items():
        if turn_id not in turn_has_final and turn_id not in turn_aborted_or_errored:
            if turn_id != current_turn or not pending_calls:
                msg_payload["phase"] = "final"

    return projected, warnings, turn_warnings, turn_quality_flags


def _read_jsonl(
    path: Path,
    root: Path,
    conversation_id: str,
    *,
    checkpoint_key: str,
    entry: Optional[_IndexEntry],
    used_compact_fallback: bool,
) -> _FileRead:
    locator = relative_locator(root, path)
    scanned = read_jsonl_records(
        path,
        locator,
        timestamp_fn=lambda item: parse_timestamp(item.get("created_at")),
    )
    projected, projection_warnings, turn_warnings, turn_quality_flags = _project_records(
        scanned.records,
        conversation_id,
        locator,
        entry=entry,
        used_compact_fallback=used_compact_fallback,
    )
    if scanned.incomplete_tail:
        projection_warnings.append(f"incomplete_tail:{locator}")
    if scanned.malformed:
        projection_warnings.append(f"malformed_record:{locator}")
    return _FileRead(
        path=path,
        locator=locator,
        checkpoint_key=checkpoint_key,
        conversation_id=conversation_id,
        entry=entry,
        records=scanned.records,
        projected=projected,
        last_hash=scanned.last_hash,
        min_timestamp_ms=scanned.min_timestamp_ms,
        max_timestamp_ms=scanned.max_timestamp_ms,
        incomplete_tail=scanned.incomplete_tail,
        malformed=scanned.malformed,
        used_compact_fallback=used_compact_fallback,
        projection_warnings=projection_warnings,
        turn_warnings=turn_warnings,
        turn_quality_flags=turn_quality_flags,
    )


class AntigravityAdapter:
    """Read AntiGravity CLI conversation transcripts and return turn slices."""

    name = ADAPTER_NAME
    adapter_version = ADAPTER_VERSION
    source_format = SOURCE_FORMAT

    @property
    def cache_generation(self) -> str:
        return adapter_cache_generation(self.name, self.adapter_version)

    def __init__(
        self,
        root: Optional[os.PathLike[str] | str] = None,
        *,
        roots: Optional[Sequence[os.PathLike[str] | str]] = None,
    ) -> None:
        if roots is not None:
            resolved_roots = [Path(item).expanduser() for item in roots]
            if not resolved_roots:
                raise ValueError("AntiGravity roots must not be empty")
            self.roots = resolved_roots
        elif root is not None:
            self.roots = [Path(root).expanduser()]
        else:
            self.roots = default_antigravity_roots()
        self.root = self.roots[0]

    def _query_index(self, uri: str) -> Tuple[Dict[str, _IndexEntry], List[str]]:
        entries: Dict[str, _IndexEntry] = {}
        parents: Dict[str, str] = {}
        connection = sqlite3.connect(uri, uri=True, timeout=5)
        connection.row_factory = sqlite3.Row
        try:
            tables = {
                str(row["name"])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            if "conversation_parents" in tables:
                for row in connection.execute(
                    "SELECT conversation_id, parent_id FROM conversation_parents"
                ).fetchall():
                    cid = clean_text(row["conversation_id"])
                    pid = clean_text(row["parent_id"])
                    if cid and pid:
                        parents[cid] = pid
            if "conversation_summaries" not in tables:
                return {}, ["index_unavailable:missing_conversation_summaries_table"]
            rows = connection.execute(
                "SELECT conversation_id, title, workspace_uris, "
                "parent_conversation_id, last_modified_time "
                "FROM conversation_summaries"
            ).fetchall()
        finally:
            connection.close()

        for row in rows:
            cid = clean_text(row["conversation_id"])
            if not cid:
                continue
            parent_id = clean_text(row["parent_conversation_id"]) or parents.get(cid)
            entries[cid] = _IndexEntry(
                conversation_id=cid,
                title=clean_text(row["title"]) or None,
                workspace=_decode_workspace_uris(row["workspace_uris"]),
                parent_conversation_id=parent_id or None,
                last_modified_ms=parse_timestamp(row["last_modified_time"]),
            )
        return entries, []

    def _load_index_from_root(self, root: Path) -> Tuple[Dict[str, _IndexEntry], List[str]]:
        index_path = root / "conversation_summaries.db"
        if not index_path.is_file():
            return {}, ["index_unavailable:conversation_summaries.db"]
        base_uri = index_path.resolve().as_uri()
        wal_path = index_path.parent / f"{index_path.name}-wal"
        try:
            try:
                return self._query_index(base_uri + "?mode=ro")
            except sqlite3.OperationalError:
                # SQLite databases with WAL header flags but no -wal/-shm sidecars
                # fail to open under ?mode=ro unless immutable=1 is set.
                if wal_path.exists():
                    raise
                return self._query_index(base_uri + "?mode=ro&immutable=1")
        except (OSError, sqlite3.DatabaseError) as exc:
            return {}, [f"index_unavailable:{type(exc).__name__}"]

    def _discover_from_root(self, root: Path) -> Tuple[List[Tuple[str, Path, bool]], List[str]]:
        brain_root = root / "brain"
        if not brain_root.is_dir():
            return [], []
        discovered: List[Tuple[str, Path, bool]] = []
        warnings: List[str] = []
        for conv_dir in sorted((p for p in brain_root.iterdir() if p.is_dir()), key=lambda p: p.name):
            logs_dir = conv_dir / ".system_generated" / "logs"
            full_path = logs_dir / "transcript_full.jsonl"
            compact_path = logs_dir / "transcript.jsonl"
            if full_path.is_file():
                target, used_compact = full_path, False
            elif compact_path.is_file():
                target, used_compact = compact_path, True
            else:
                continue
            try:
                resolved = target.resolve()
            except OSError:
                resolved = target.absolute()
            if not _is_within(root, resolved):
                warnings.append(f"source_path_outside_root:{relative_locator(root, target)}")
                continue
            discovered.append((conv_dir.name, resolved, used_compact))
        return discovered, warnings

    def _checkpoint_entry(self, read: _FileRead, index_fingerprint: Optional[str]) -> Dict[str, Any]:
        return {
            **stat_fields(read.path),
            "last_hash": read.last_hash,
            "first_event_ms": read.min_timestamp_ms,
            "last_event_ms": read.max_timestamp_ms,
            "incomplete_tail": read.incomplete_tail,
            "malformed": read.malformed,
            "index_fingerprint": index_fingerprint,
        }

    def scan(self, request: Any) -> AdapterResult:
        bounds, invalid = validate_scan_window(
            request, self.name, message="AntiGravity scan requires a UTC TimeWindow"
        )
        if invalid is not None or bounds is None:
            return invalid  # type: ignore[return-value]
        from_ms, to_ms = bounds
        previous_checkpoint = getattr(request, "checkpoint", None)
        previous_checkpoint = previous_checkpoint if isinstance(previous_checkpoint, Mapping) else {}
        if len(self.roots) == 1:
            active_roots = [self.roots[0]] if self.roots[0].is_dir() else []
        else:
            existing_roots = [item for item in self.roots if item.is_dir()]
            active_roots = [item for item in existing_roots if (item / "brain").is_dir()] or existing_roots[:1]
        if not active_roots:
            return AdapterResult(
                source=self.name,
                status="failed",
                checkpoint=previous_checkpoint,
                error={
                    "code": "source_unavailable",
                    "source": self.name,
                    "message": "AntiGravity CLI directory is unavailable",
                },
                stats={"files_examined": 0, "records_examined": 0, "slices": 0},
            )

        multi_root = len(self.roots) > 1
        index_warnings: List[str] = []
        discovery_warnings: List[str] = []
        discovered_items: List[Tuple[Path, str, Path, bool, Optional[_IndexEntry], bool]] = []
        for root in active_roots:
            root_index, root_idx_warnings = self._load_index_from_root(root)
            root_discovered, root_disc_warnings = self._discover_from_root(root)
            index_warnings.extend(root_idx_warnings)
            discovery_warnings.extend(root_disc_warnings)
            has_index = bool(root_index)
            for cid, path, used_compact in root_discovered:
                discovered_items.append((root, cid, path, used_compact, root_index.get(cid), has_index))

        includes = [str(value) for value in getattr(request, "includes", ())]
        expected_scope = {
            "from_ms": from_ms,
            "to_ms": to_ms,
            "includes": sorted(includes),
            "source_format": self.source_format,
        }
        locators: Dict[str, Tuple[Path, str, Path, bool, Optional[_IndexEntry], bool]] = {}
        file_map: Dict[str, Path] = {}
        fingerprints: Dict[str, Optional[str]] = {}
        for root, cid, path, used_compact, entry, has_index in discovered_items:
            rel = relative_locator(root, path)
            ckey = f"{root.resolve()}|{rel}" if multi_root else rel
            locators[ckey] = (root, cid, path, used_compact, entry, has_index)
            file_map[ckey] = path
            fingerprints[ckey] = entry.fingerprint if entry else None

        reused = try_reuse_checkpoint(
            previous_checkpoint=previous_checkpoint,
            source=self.name,
            adapter_version=self.adapter_version,
            cache_generation=self.cache_generation,
            expected_scope=expected_scope,
            file_paths=file_map,
            extra_match=lambda ckey, cp_entry: cp_entry.get("index_fingerprint") == fingerprints.get(ckey),
        )
        if reused is not None:
            return reused

        previous_files = previous_checkpoint.get("files", {})
        if not isinstance(previous_files, Mapping) or previous_checkpoint.get("cache_generation") != self.cache_generation:
            previous_files = {}

        checkpoint_files: Dict[str, Dict[str, Any]] = {}
        reads: List[_FileRead] = []
        warnings: List[str] = [*index_warnings, *discovery_warnings]
        skipped_files = 0
        for ckey, (root, cid, path, used_compact, entry, has_index) in locators.items():
            locator = relative_locator(root, path)
            if entry is None and has_index:
                warnings.append(f"index_entry_missing:{cid}")
            index_fingerprint = fingerprints[ckey]
            previous = previous_files.get(ckey)
            if isinstance(previous, Mapping) and can_skip_unchanged_file(
                path,
                previous,
                from_ms,
                to_ms,
                extra_match=lambda cp_entry, fp=index_fingerprint: cp_entry.get("index_fingerprint") == fp,
            ):
                checkpoint_files[ckey] = dict(previous)
                skipped_files += 1
                continue
            try:
                read = _read_jsonl(
                    path,
                    root,
                    cid,
                    checkpoint_key=ckey,
                    entry=entry,
                    used_compact_fallback=used_compact,
                )
                checkpoint_files[ckey] = self._checkpoint_entry(read, index_fingerprint)
            except OSError as exc:
                warnings.append(f"read_error:{locator}:{type(exc).__name__}")
                continue
            reads.append(read)
            warnings.extend(read.projection_warnings)

        documents = []
        turn_warnings: Dict[Tuple[str, str], List[str]] = {}
        turn_quality_flags: Dict[Tuple[str, str], List[str]] = {}
        for read in reads:
            entry = read.entry
            for turn_id, values in read.turn_warnings.items():
                turn_warnings[(read.conversation_id, turn_id)] = list(values)
            for turn_id, flags in read.turn_quality_flags.items():
                turn_quality_flags[(read.conversation_id, turn_id)] = list(flags)
            documents.append(
                build_session_document(
                    source=self.name,
                    locator=read.locator,
                    records=read.projected,
                    title=entry.title if entry else None,
                    workspace=entry.workspace if entry else None,
                    source_meta={
                        "source_format": SOURCE_FORMAT,
                        "transcript_kind": "compact" if read.used_compact_fallback else "full",
                    },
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
            key = (str(conversation.get("id")), str(native.get("id")))
            extra = turn_warnings.get(key, [])
            extra_flags = turn_quality_flags.get(key, [])
            if extra:
                item["warnings"] = list(dict.fromkeys([*(item.get("warnings") or []), *extra]))
                restated = classify_warnings(
                    item["warnings"],
                    source_corrupt=item.get("content_completeness") == "truncated",
                )
                item["content_completeness"] = restated["content_completeness"]
                item["provenance_trimmed"] = restated["provenance_trimmed"]
                if restated["content_completeness"] != "complete":
                    extra_flags = [*extra_flags, "antigravity_source_content_partial"]
            if extra_flags:
                item["quality_flags"] = list(dict.fromkeys([*(item.get("quality_flags") or []), *extra_flags]))
            slices.append(item)
        warnings.extend(normalized.warnings)
        omissions = list(normalized.omissions)
        degrading_warnings = [
            warning for warning in warnings if not warning.startswith(_NON_DEGRADING_WARNINGS)
        ]
        status = "complete"
        if degrading_warnings or any(item.get("content_completeness") != "complete" for item in slices):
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
                "files_examined": len(discovered_items),
                "files_read": len(reads),
                "files_skipped": skipped_files,
                **normalized.stats,
                "slices": len(slices),
            },
        )


__all__ = ["AntigravityAdapter", "default_antigravity_roots"]
