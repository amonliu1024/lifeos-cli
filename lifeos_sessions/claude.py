"""Claude Code source adapter.

The Claude JSONL format is an implementation detail of Claude Code rather
than a public interchange format.  This module therefore deliberately keeps
the parser defensive: records which are not understood are reported as
warnings, while the records that can be identified unambiguously are still
materialised as ``ConversationSlice`` objects.

The adapter does not write the sessions store.  It reads the source outside of
the store lock and returns ``AdapterResult`` to the sessions orchestration
layer.  In particular, importing this module never touches ``~/.claude``;
tests and callers can pass a synthetic projects directory to the constructor.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from .core import (
    MAX_BLOCKS,
    MAX_BLOCK_TEXT,
    MAX_DELEGATIONS,
    MAX_SUMMARY_ITEMS,
    SCHEMA_VERSION,
    AdapterResult,
    ConversationSlice,
    SourceScanRequest,
    adapter_cache_generation,
    stable_omission_id,
    stable_slice_id,
)
from .scan_io import (
    bound_block_text,
    can_skip_unchanged_file,
    iso_from_ms,
    parse_timestamp_ms,
    relative_locator,
    stat_fields,
    stat_matches,
)
from .semantics import (
    INTERRUPTED_FLAG,
    CONTENT_LOSS_CODES,
    build_execution_evidence,
    classify_origin,
    classify_warnings,
    evidence_priority,
    format_drift_warning,
    has_own_words,
    has_substantive_result,
    is_injected_text,
    normalize_title,
    partition_targets,
    strip_injected_sections,
    warning_code,
)
from .tool_results import failure_text, paired_status


ADAPTER_NAME = "claude"
# Bumped only for Claude-specific parsing changes; shared extraction and
# Slice Schema revisions enter each adapter's ``cache_generation``.
ADAPTER_VERSION = "4"
_UTC = timezone.utc
# A source can contain a very large number of malformed branches (especially
# in long-lived Claude project logs).  Keep both the adapter result and each
# materialized slice inspectable without allowing one noisy file to produce an
# unbounded warning payload.
_MAX_WARNING_ITEMS = 32
_MAX_DELEGATION_TASK_LENGTH = 500
_MAX_DELEGATION_RESULT_LENGTH = 20_000
_MAX_COMMAND_LENGTH = 200

_KNOWN_RECORD_TYPES = frozenset(
    {
        "assistant",
        "agent-name",
        "agent_name",
        "ai-title",
        "ai_title",
        "attachment",
        "compact_boundary",
        "custom-title",
        "custom_title",
        "file-history",
        "file-history-delta",
        "file-history-snapshot",
        "file_history",
        "file_history_delta",
        "file_history_snapshot",
        "last-prompt",
        "last_prompt",
        "mode",
        "permission-mode",
        "permission_mode",
        "message",
        "progress",
        "queue-operation",
        "queue_operation",
        "result",
        "summary",
        "system",
        "tool_result",
        "tool_use",
        "user",
        # Request, billing, ownership and lineage bookkeeping written since
        # 2026-11 (fields checked on the local corpus): none holds
        # conversation text that the user/assistant records do not.
        "api-request",
        "api-request-blob",
        "api-request-route",
        "api-request-shape",
        "atis-latch",
        "call-started",
        "cost-state",
        "data-flow-incomplete",
        "data-flow-records",
        "derived-from",
        "frame-link",
        "session-owner",
        "tools-used",
    }
)

# Bookkeeping/noise records whose bulky bodies (snapshots, request blobs,
# streaming progress payloads) are never read; keeping only structural keys
# cuts per-file peak memory without breaking parent chains, titles or durations.
_TRIMMABLE_NOISE_TYPES = frozenset(
    {
        "agent-name",
        "agent_name",
        "ai-title",
        "ai_title",
        "api-request",
        "api-request-blob",
        "api-request-route",
        "api-request-shape",
        "atis-latch",
        "attachment",
        "call-started",
        "compact_boundary",
        "cost-state",
        "custom-title",
        "custom_title",
        "data-flow-incomplete",
        "data-flow-records",
        "derived-from",
        "file-history",
        "file-history-delta",
        "file-history-snapshot",
        "file_history",
        "file_history_delta",
        "file_history_snapshot",
        "frame-link",
        "last-prompt",
        "last_prompt",
        "mode",
        "permission-mode",
        "permission_mode",
        "progress",
        "queue-operation",
        "queue_operation",
        "session-owner",
        "summary",
        "tools-used",
    }
)

_STRUCTURAL_KEYS = (
    "type",
    "subtype",
    "uuid",
    "parentUuid",
    "parent_uuid",
    "logicalParentUuid",
    "logical_parent_uuid",
    "timestamp",
    "sessionId",
    "session_id",
    "conversationId",
    "conversation_id",
    "isSidechain",
    "isCompactSummary",
    "compactMetadata",
    "isMeta",
    "cwd",
    "workingDirectory",
    "workdir",
    "customTitle",
    "custom_title",
    "aiTitle",
    "ai_title",
    "turn_duration",
    "turnDuration",
    "turn_duration_ms",
    "turnDurationMs",
    "duration_ms",
    "durationMs",
    "status",
    "stop_reason",
    "stopReason",
    "agentId",
    "agent_id",
    "agentID",
)

_TEXT_CANCEL_RE = re.compile(r"^\[Request (?:interrupted by user|cancell?ed)", re.IGNORECASE)
_TERMINAL_STOP_REASONS = frozenset({"end_turn", "stop_sequence"})


@dataclass(frozen=True)
class _Event:
    """A parsed source record with its physical file location."""

    data: Mapping[str, Any]
    path: Path
    line_no: int
    order: int
    offset_start: int
    offset_end: int
    raw_hash: Optional[str]
    timestamp_ms: Optional[int]
    session_id: str
    sidechain: bool
    source: str = ADAPTER_NAME

    @property
    def uuid(self) -> Optional[str]:
        value = self.data.get("uuid")
        return str(value) if value not in (None, "") else None

    @property
    def parent_uuid(self) -> Optional[str]:
        value = self.data.get("parentUuid", self.data.get("parent_uuid"))
        return str(value) if value not in (None, "") else None

    @property
    def logical_parent_uuid(self) -> Optional[str]:
        value = self.data.get("logicalParentUuid", self.data.get("logical_parent_uuid"))
        return str(value) if value not in (None, "") else None


@dataclass
class _ParsedFile:
    path: Path
    events: List[_Event]
    size: int
    mtime_ns: int
    ctime_ns: int
    inode: int
    last_complete_offset: int
    last_record_hash: Optional[str]
    first_event_ms: Optional[int]
    last_event_ms: Optional[int]
    max_ended_ms: Optional[int]
    session_ids: Tuple[str, ...]
    sidechain: bool = False
    agent_id: Optional[str] = None
    incomplete_tail: bool = False
    malformed: bool = False


@dataclass
class _Sidechain:
    agent_id: str
    session_id: str
    initial_prompt: Optional[str]
    final_text: Optional[str]
    final_event: Optional[_Event]
    path: Path


class ClaudeAdapter:
    """Read Claude Code project sessions and produce standardised slices.

    ``root`` may point at ``~/.claude`` or directly at its ``projects``
    directory.  A root is intentionally injected by tests; the default is
    only resolved when :meth:`scan` is called, so merely importing the adapter
    cannot read a user's private data.

    ``name`` is the Slice source.  Another application that embeds Claude
    Code (SmartWork) reads its own transcripts through this parser under its
    own name, so its Slices, refs and checkpoints never mix with Claude's.
    """

    adapter_version = ADAPTER_VERSION

    def __init__(self, root: Optional[os.PathLike[str] | str] = None, *, name: str = ADAPTER_NAME) -> None:
        self.root = Path(root).expanduser() if root is not None else None
        self.name = name
        self.cache_generation = adapter_cache_generation(name, ADAPTER_VERSION)

    # ------------------------------------------------------------------
    # Public interface
    # ------------------------------------------------------------------
    def scan(self, request: SourceScanRequest) -> AdapterResult:
        """Scan the selected Claude sessions in ``request.window``.

        Source reading is best-effort.  A malformed middle record does not
        discard valid records from the same file, but it changes coverage to
        ``partial`` and is reported in ``warnings``.  A missing source root is
        a source failure rather than an empty successful scan.
        """

        projects_root = self._projects_root()
        if not projects_root.exists() or not projects_root.is_dir():
            return self._result(
                status="failed",
                checkpoint=self._checkpoint_from_request(request),
                warnings=(),
                error={
                    "code": "source_unavailable",
                    "source": self.name,
                    "message": "Claude projects directory is unavailable",
                },
                stats={"examined": 0, "matched": 0, "created": 0, "reused": 0, "revised": 0},
            )

        files = sorted(projects_root.rglob("*.jsonl"), key=lambda p: str(p))
        main_files = [p for p in files if not self._is_sidechain_path(p)]
        side_files = [p for p in files if self._is_sidechain_path(p)]
        includes = self._normalise_includes(getattr(request, "includes", ()) or ())
        window = self._window_bounds(request)
        cached = self._cached_result(request, files, includes, window)
        if cached is not None:
            return cached

        prev_files = self._usable_previous_files(request)
        prev_sessions = self._usable_previous_sessions(request)

        # Read warnings are retained by path until a session/turn has been
        # proven to overlap this request.  Appending them while enumerating
        # files would make an unrelated historical session change this scan's
        # status.
        all_warnings: List[str] = []
        read_warnings: Dict[str, List[str]] = {}
        parsed_main: List[_ParsedFile] = []
        checkpoint_files: Dict[str, Dict[str, Any]] = {}
        skipped_main: Dict[Path, Mapping[str, Any]] = {}
        order = 0
        files_read = 0

        for path in main_files:
            key = str(path)
            prev = prev_files.get(key)
            can_skip = prev is not None and can_skip_unchanged_file(path, prev, window[0], window[1])
            if (
                not can_skip
                and includes
                and prev is not None
                and stat_matches(path, prev)
                and isinstance(prev.get("session_ids"), list)
                and prev["session_ids"]
                and not (set(str(s) for s in prev["session_ids"]) & includes)
            ):
                can_skip = True
            if can_skip and prev is not None:
                checkpoint_files[key] = dict(prev)
                skipped_main[path] = prev
                continue
            parsed, warnings, order = self._read_file(path, order, sidechain=False)
            files_read += 1
            entry_map = self._checkpoint_entry(parsed)
            checkpoint_files.update(entry_map)
            # Release events immediately for files completely outside this
            # window; if a later file shares a session_id, skipped_main pulls
            # it back in.
            if (
                parsed.first_event_ms is not None
                and parsed.max_ended_ms is not None
                and (parsed.max_ended_ms < window[0] or parsed.first_event_ms >= window[1])
            ):
                parsed.events.clear()
                skipped_main[path] = entry_map[key]
                continue
            parsed_main.append(parsed)
            read_warnings[key] = list(warnings)

        # If a session spans multiple main files and one of its files overlapped
        # this window, pull in any sibling files of that session so its parent
        # chains and session title remain complete.
        if skipped_main and parsed_main:
            active_sessions = {sid for item in parsed_main for sid in item.session_ids}
            for path, prev in list(skipped_main.items()):
                prev_sids = prev.get("session_ids")
                if isinstance(prev_sids, list) and (set(str(s) for s in prev_sids) & active_sessions):
                    parsed, warnings, order = self._read_file(path, order, sidechain=False)
                    files_read += 1
                    parsed_main.append(parsed)
                    read_warnings[str(path)] = list(warnings)
                    checkpoint_files.update(self._checkpoint_entry(parsed))
                    skipped_main.pop(path, None)

        # Record stats for sidechain files without reading them up front; they
        # are loaded lazily only when a matched turn actually delegates.
        for path in side_files:
            key = str(path)
            prev = prev_files.get(key)
            if prev is not None and stat_matches(path, prev):
                checkpoint_files[key] = dict(prev)
            else:
                try:
                    checkpoint_files[key] = {
                        "locator": key,
                        "sidechain": True,
                        "agent_id": _agent_id_from_path(path),
                        **stat_fields(path),
                    }
                except OSError:
                    checkpoint_files[key] = {"locator": key, "sidechain": True}

        loaded_side_paths: set[Path] = set()
        sidechains_by_agent: Dict[str, _Sidechain] = {}

        def _load_side_file(side_path: Path) -> None:
            nonlocal order, files_read
            if side_path in loaded_side_paths:
                return
            loaded_side_paths.add(side_path)
            parsed, _warnings, order = self._read_file(side_path, order, sidechain=True)
            files_read += 1
            side = self._sidechain_from_parsed(parsed)
            if side is not None:
                parsed.agent_id = side.agent_id
                sidechains_by_agent[side.agent_id] = side
            checkpoint_files.update(self._checkpoint_entry(parsed))

        def lookup_sidechain(agent_id: Optional[str], project_dir: Path) -> Optional[_Sidechain]:
            if not agent_id:
                return None
            if agent_id in sidechains_by_agent:
                return sidechains_by_agent[agent_id]
            # First try files whose path stem or cached checkpoint names this agent.
            for side_path in side_files:
                if side_path in loaded_side_paths:
                    continue
                cached_agent = checkpoint_files.get(str(side_path), {}).get("agent_id")
                if cached_agent == agent_id or _agent_id_from_path(side_path) == agent_id:
                    _load_side_file(side_path)
                    if agent_id in sidechains_by_agent:
                        return sidechains_by_agent[agent_id]
            # Fallback: inspect unread sidechains under the same project directory.
            for side_path in side_files:
                if side_path in loaded_side_paths:
                    continue
                if project_dir in side_path.parents:
                    _load_side_file(side_path)
                    if agent_id in sidechains_by_agent:
                        return sidechains_by_agent[agent_id]
            return sidechains_by_agent.get(agent_id)

        grouped = self._group_main_events(parsed_main)
        parsed_main.clear()

        slices: List[Any] = []
        omissions: List[Mapping[str, Any]] = []
        format_drift: Counter[str] = Counter()
        matched_sessions = 0
        sessions_meta = self._sessions_checkpoint(grouped, prev_sessions, {str(p) for p in main_files})
        total_grouped_sessions = len(grouped)
        for session_id in sorted(list(grouped)):
            events = grouped.pop(session_id)
            if includes and session_id not in includes:
                continue
            built, warnings, turn_omissions = self._build_session_slices(
                session_id=session_id,
                events=events,
                window=window,
                sidechain_lookup=lookup_sidechain,
                read_warnings=read_warnings,
                format_drift=format_drift,
            )
            if built:
                matched_sessions += 1
                slices.extend(built)
            all_warnings.extend(warnings)
            omissions.extend(turn_omissions)

        # Aggregation is deterministic and happens after session/window
        # scoping.  As a result, warnings from an unselected or out-of-window
        # session cannot poison status, while a genuinely malformed selected
        # turn remains visible.
        all_warnings = _aggregate_warnings(all_warnings)
        drift = format_drift_warning(format_drift)
        if drift:
            all_warnings.append(drift)
        has_partial_warning = any(
            warning_code(item) in CONTENT_LOSS_CODES
            or warning_code(item) in {"unsupported_format", "format_drift"}
            for item in all_warnings
        )
        status = "partial" if has_partial_warning else "complete"
        checkpoint: Dict[str, Any] = {
            "version": 2,
            "source": self.name,
            "adapter_version": ADAPTER_VERSION,
            "cache_generation": self.cache_generation,
            "files": dict(checkpoint_files),
            "sessions": sessions_meta,
            "cacheable": self._files_unchanged(files, checkpoint_files),
            "scope": {
                "from_ms": window[0],
                "to_ms": window[1],
                "includes": sorted(includes),
            },
            "result": {
                "status": status,
                "slice_ids": [
                    str(item.slice_id if isinstance(item, ConversationSlice) else item.get("slice_id"))
                    for item in slices
                    if (
                        (isinstance(item, ConversationSlice) and item.slice_id)
                        or (isinstance(item, Mapping) and item.get("slice_id"))
                    )
                ],
                "omission_ids": [str(item.get("omission_id")) for item in omissions if item.get("omission_id")],
                "warnings": list(all_warnings),
            },
        }
        stats = {
            "examined": len(files),
            "files_read": files_read,
            "files_skipped": max(0, len(files) - files_read),
            "matched": len(slices),
            "matched_sessions": matched_sessions,
            "created": len(slices),
            "reused": 0,
            "revised": 0,
            "skipped": max(0, total_grouped_sessions - matched_sessions),
            "warnings": len(all_warnings),
            "errors": 0,
        }
        return self._result(
            status=status,
            slices=tuple(slices),
            omissions=tuple(omissions),
            checkpoint=checkpoint,
            warnings=tuple(all_warnings),
            error=None,
            stats=stats,
        )

    # ------------------------------------------------------------------
    # Files and checkpoint
    # ------------------------------------------------------------------
    def _projects_root(self) -> Path:
        root = self.root if self.root is not None else Path.home() / ".claude" / "projects"
        root = root.expanduser()
        if root.name == "projects":
            return root
        if (root / "projects").is_dir():
            return root / "projects"
        return root

    @staticmethod
    def _is_sidechain_path(path: Path) -> bool:
        return any(part.lower() == "subagents" for part in path.parts)

    def _usable_previous_files(self, request: SourceScanRequest) -> Mapping[str, Mapping[str, Any]]:
        checkpoint = getattr(request, "checkpoint", None)
        if not isinstance(checkpoint, Mapping):
            return {}
        if (
            checkpoint.get("version") != 2
            or checkpoint.get("source") != self.name
            or checkpoint.get("adapter_version") != ADAPTER_VERSION
            or checkpoint.get("cache_generation") != self.cache_generation
        ):
            return {}
        files = checkpoint.get("files")
        return files if isinstance(files, Mapping) else {}

    def _usable_previous_sessions(self, request: SourceScanRequest) -> Mapping[str, Mapping[str, Any]]:
        checkpoint = getattr(request, "checkpoint", None)
        if not isinstance(checkpoint, Mapping):
            return {}
        if (
            checkpoint.get("version") != 2
            or checkpoint.get("source") != self.name
            or checkpoint.get("adapter_version") != ADAPTER_VERSION
            or checkpoint.get("cache_generation") != self.cache_generation
        ):
            return {}
        sessions = checkpoint.get("sessions")
        return sessions if isinstance(sessions, Mapping) else {}

    def _read_file(
        self,
        path: Path,
        order: int,
        *,
        sidechain: bool,
    ) -> Tuple[_ParsedFile, List[str], int]:
        warnings: List[str] = []
        events: List[_Event] = []
        try:
            stat = path.stat()
        except OSError as exc:
            warnings.append(f"source_unavailable path={path.name}: {type(exc).__name__}")
            return (
                _ParsedFile(path, [], 0, 0, 0, 0, 0, None, None, None, None, (), sidechain=sidechain),
                warnings,
                order,
            )

        last_complete_offset = 0
        last_raw_line: Optional[bytes] = None
        first_event_ms: Optional[int] = None
        last_event_ms: Optional[int] = None
        max_ended_ms: Optional[int] = None
        current_user_ts: Optional[int] = None
        session_ids: set[str] = set()
        incomplete_tail = False
        malformed = False
        offset = 0
        try:
            with path.open("rb") as handle:
                for line_no, raw_line in enumerate(handle, 1):
                    start = offset
                    offset += len(raw_line)
                    stripped = raw_line.strip()
                    if not stripped:
                        last_complete_offset = offset
                        continue
                    try:
                        decoded = json.loads(stripped.decode("utf-8"))
                    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
                        # Claude appends records while a process is running.
                        # A final unterminated line is a recoverable tail; an
                        # invalid line with a newline is an invalid record.
                        if not raw_line.endswith(b"\n"):
                            incomplete_tail = True
                            warnings.append(
                                f"incomplete_tail path={path.name} line={line_no}"
                            )
                            break
                        malformed = True
                        warnings.append(
                            f"invalid_record path={path.name} line={line_no} "
                            f"error={type(exc).__name__}"
                        )
                        continue
                    if not isinstance(decoded, Mapping):
                        malformed = True
                        warnings.append(f"unsupported_format path={path.name} line={line_no}")
                        last_complete_offset = offset
                        last_raw_line = raw_line
                        continue

                    timestamp_ms = parse_timestamp_ms(decoded.get("timestamp"))
                    session_id = _session_id(decoded, path)
                    session_ids.add(session_id)
                    if timestamp_ms is not None:
                        first_event_ms = timestamp_ms if first_event_ms is None else min(first_event_ms, timestamp_ms)
                        last_event_ms = timestamp_ms if last_event_ms is None else max(last_event_ms, timestamp_ms)
                        max_ended_ms = timestamp_ms if max_ended_ms is None else max(max_ended_ms, timestamp_ms)

                    is_noise = _is_trimmable_noise(decoded)
                    raw_hash: Optional[str] = None
                    if not is_noise and _has_tool_block(decoded):
                        raw_hash = hashlib.sha256(raw_line).hexdigest()
                    if not is_noise and timestamp_ms is not None and _is_real_user(decoded):
                        current_user_ts = timestamp_ms
                    dur = _record_duration_ms(decoded)
                    if dur is not None:
                        base_ts = current_user_ts if current_user_ts is not None else timestamp_ms
                        if base_ts is not None:
                            end_candidate = base_ts + dur
                            max_ended_ms = end_candidate if max_ended_ms is None else max(max_ended_ms, end_candidate)

                    stored_data = _trim_noise_record(decoded) if is_noise else decoded
                    event = _Event(
                        data=stored_data,
                        path=path,
                        line_no=line_no,
                        order=order,
                        offset_start=start,
                        offset_end=offset,
                        raw_hash=raw_hash,
                        timestamp_ms=timestamp_ms,
                        session_id=session_id,
                        sidechain=sidechain or bool(decoded.get("isSidechain")),
                        source=self.name,
                    )
                    order += 1
                    events.append(event)
                    last_complete_offset = offset
                    last_raw_line = raw_line
        except OSError as exc:
            warnings.append(f"source_unavailable path={path.name}: {type(exc).__name__}")

        last_record_hash = hashlib.sha256(last_raw_line).hexdigest() if last_raw_line is not None else None
        return (
            _ParsedFile(
                path=path,
                events=events,
                size=stat.st_size,
                mtime_ns=stat.st_mtime_ns,
                ctime_ns=stat.st_ctime_ns,
                inode=stat.st_ino,
                last_complete_offset=last_complete_offset,
                last_record_hash=last_record_hash,
                first_event_ms=first_event_ms,
                last_event_ms=last_event_ms,
                max_ended_ms=max_ended_ms,
                session_ids=tuple(sorted(session_ids)),
                sidechain=sidechain,
                incomplete_tail=incomplete_tail,
                malformed=malformed,
            ),
            warnings,
            order,
        )

    @staticmethod
    def _checkpoint_entry(parsed: _ParsedFile) -> Dict[str, Dict[str, Any]]:
        entry: Dict[str, Any] = {
            "locator": str(parsed.path),
            "sidechain": parsed.sidechain,
            "size": parsed.size,
            "mtime_ns": parsed.mtime_ns,
            "ctime_ns": parsed.ctime_ns,
            "inode": parsed.inode,
            "last_complete_offset": parsed.last_complete_offset,
            "last_record_hash": parsed.last_record_hash,
            "first_event_ms": parsed.first_event_ms,
            "last_event_ms": parsed.last_event_ms,
            "max_ended_ms": parsed.max_ended_ms,
            "session_ids": list(parsed.session_ids),
            "incomplete_tail": parsed.incomplete_tail,
            "malformed": parsed.malformed,
        }
        if parsed.agent_id:
            entry["agent_id"] = parsed.agent_id
        return {str(parsed.path): entry}

    @staticmethod
    def _files_unchanged(
        paths: Sequence[Path],
        entries: Mapping[str, Mapping[str, Any]],
    ) -> bool:
        if set(entries) != {str(path) for path in paths}:
            return False
        for path in paths:
            entry = entries.get(str(path))
            if not isinstance(entry, Mapping) or not stat_matches(path, entry):
                return False
        return True

    def _cached_result(
        self,
        request: SourceScanRequest,
        files: Sequence[Path],
        includes: set[str],
        window: Tuple[int, int],
    ) -> Optional[AdapterResult]:
        checkpoint = getattr(request, "checkpoint", None)
        if not isinstance(checkpoint, Mapping):
            return None
        if (
            checkpoint.get("version") != 2
            or checkpoint.get("source") != self.name
            or checkpoint.get("adapter_version") != ADAPTER_VERSION
            or checkpoint.get("cache_generation") != self.cache_generation
            or checkpoint.get("cacheable") is not True
        ):
            return None
        scope = checkpoint.get("scope")
        expected_scope = {
            "from_ms": window[0],
            "to_ms": window[1],
            "includes": sorted(includes),
        }
        if scope != expected_scope:
            return None
        entries = checkpoint.get("files")
        if not isinstance(entries, Mapping) or not self._files_unchanged(files, entries):
            return None
        cached_result = checkpoint.get("result")
        if not isinstance(cached_result, Mapping):
            return None
        slice_ids = cached_result.get("slice_ids")
        omission_ids = cached_result.get("omission_ids", [])
        warnings = cached_result.get("warnings", [])
        status = cached_result.get("status")
        if (
            status not in {"complete", "partial"}
            or not isinstance(slice_ids, list)
            or any(not isinstance(item, str) or not item.startswith("SLC-") for item in slice_ids)
            or not isinstance(warnings, list)
            or not isinstance(omission_ids, list)
            or any(not isinstance(item, str) or not item.startswith("OMN-") for item in omission_ids)
        ):
            return None
        return self._result(
            status=str(status),
            slices=(),
            reused_slice_ids=tuple(slice_ids),
            reused_omission_ids=tuple(omission_ids),
            checkpoint=checkpoint,
            warnings=tuple(warnings),
            error=None,
            stats={
                "examined": len(files),
                "files_read": 0,
                "files_skipped": len(files),
                "matched": len(slice_ids),
                "matched_sessions": None,
                "created": 0,
                "reused": len(slice_ids),
                "revised": 0,
                "skipped": 0,
                "warnings": len(warnings),
                "errors": 0,
            },
        )

    @staticmethod
    def _sessions_checkpoint(
        grouped: Mapping[str, Sequence[_Event]],
        previous_sessions: Mapping[str, Mapping[str, Any]],
        existing_main_paths: set[str],
    ) -> Dict[str, Dict[str, Any]]:
        sessions: Dict[str, Dict[str, Any]] = {}
        for session_id, entry in previous_sessions.items():
            if not isinstance(entry, Mapping):
                continue
            files = [str(p) for p in (entry.get("files") or []) if str(p) in existing_main_paths]
            if files:
                sessions[str(session_id)] = {
                    "session_id": str(session_id),
                    "locator": files[0],
                    "files": files,
                    "last_event_ms": entry.get("last_event_ms"),
                }
        for session_id, events in grouped.items():
            main = [event for event in events if not event.sidechain]
            if not main:
                continue
            paths = sorted({str(event.path) for event in main})
            sessions[session_id] = {
                "session_id": session_id,
                "locator": paths[0] if paths else None,
                "files": paths,
                "last_event_ms": max(
                    (event.timestamp_ms for event in main if event.timestamp_ms is not None),
                    default=None,
                ),
            }
        return sessions

    def _checkpoint_from_request(self, request: SourceScanRequest) -> Any:
        value = getattr(request, "checkpoint", None)
        return value if value is not None else {"version": 2, "source": self.name, "files": {}}

    # ------------------------------------------------------------------
    # Session grouping and turn construction
    # ------------------------------------------------------------------
    @staticmethod
    def _group_main_events(parsed: Sequence[_ParsedFile]) -> Dict[str, List[_Event]]:
        grouped: Dict[str, List[_Event]] = {}
        for item in parsed:
            for event in item.events:
                if event.sidechain:
                    continue
                grouped.setdefault(event.session_id, []).append(event)
        for session_events in grouped.values():
            session_events.sort(key=lambda event: event.order)
        return grouped

    def _build_session_slices(
        self,
        *,
        session_id: str,
        events: Sequence[_Event],
        window: Tuple[int, int],
        sidechain_lookup: Callable[[Optional[str], Path], Optional[_Sidechain]],
        read_warnings: Optional[Mapping[str, Sequence[str]]] = None,
        format_drift: Counter[str],
    ) -> Tuple[List[Any], List[str], List[Mapping[str, Any]]]:
        warnings: List[str] = []
        read_warnings = read_warnings or {}
        session_title = _session_title(events)
        event_by_uuid = {event.uuid: event for event in events if event.uuid}
        users = [event for event in events if _is_real_user(event.data)]
        if not users:
            for event in events:
                if _in_window(event.timestamp_ms, window) and _is_unknown_record(event.data):
                    warnings.append(
                        _format_warning(
                            "unsupported_format",
                            session=session_id,
                            uuid=event.uuid or str(event.line_no),
                            type=str(event.data.get("type") or "unknown"),
                        )
                    )
                if _in_window(event.timestamp_ms, window) and event.parent_uuid:
                    warnings.append(
                        _format_warning(
                            "orphan_branch",
                            session=session_id,
                            uuid=event.uuid or str(event.line_no),
                            parent=event.parent_uuid,
                        )
                    )
            return [], _aggregate_warnings(warnings), []

        # Parent UUIDs are the reliable relation when tool events are
        # interleaved.  Logical parent links bridge compaction or chain resets,
        # and physical order remains the fallback for records without parents.
        root_by_uuid: Dict[str, Optional[str]] = {}

        def find_root(event: _Event, seen: Optional[set[str]] = None) -> Optional[str]:
            if not event.uuid:
                return None
            if event.uuid in root_by_uuid:
                return root_by_uuid[event.uuid]
            seen = set() if seen is None else seen
            if event.uuid in seen:
                root_by_uuid[event.uuid] = None
                return None
            seen.add(event.uuid)
            if _is_real_user(event.data):
                root_by_uuid[event.uuid] = event.uuid
                return event.uuid
            parent = event.parent_uuid or event.logical_parent_uuid
            if parent and parent in event_by_uuid:
                result = find_root(event_by_uuid[parent], seen)
            else:
                result = None
            root_by_uuid[event.uuid] = result
            return result

        turn_events: Dict[str, List[_Event]] = {user.uuid or "": [] for user in users}
        orphan_events: Dict[str, List[_Event]] = {user.uuid or "": [] for user in users}
        unassigned_orphans: List[_Event] = []
        unassigned_unknowns: List[_Event] = []
        current_user: Optional[str] = None
        for event in events:
            if _is_real_user(event.data) and event.uuid:
                current_user = event.uuid
            root = find_root(event)
            if root in turn_events:
                turn_events[root].append(event)
            elif current_user and event.parent_uuid is None and event.logical_parent_uuid is None:
                turn_events[current_user].append(event)
            elif event.parent_uuid or event.logical_parent_uuid:
                if current_user and current_user in orphan_events:
                    orphan_events[current_user].append(event)
                else:
                    unassigned_orphans.append(event)
            elif _is_unknown_record(event.data):
                unassigned_unknowns.append(event)

        slices: List[Any] = []
        omissions: List[Mapping[str, Any]] = []
        for index, user in enumerate(users):
            if not user.uuid:
                continue
            group = sorted(turn_events.get(user.uuid, ()), key=lambda event: event.order)
            related_orphans = sorted(orphan_events.get(user.uuid, ()), key=lambda event: event.order)
            related = [*group, *related_orphans]
            next_user_ts = users[index + 1].timestamp_ms if index + 1 < len(users) else None
            hit = any(_in_window(event.timestamp_ms, window) for event in related)
            if not hit:
                continue
            scoped_warnings: List[str] = []
            for event in related:
                in_window = _in_window(event.timestamp_ms, window)
                if event in related_orphans and (in_window or event.timestamp_ms is None):
                    scoped_warnings.append(
                        _format_warning(
                            "orphan_branch",
                            session=session_id,
                            turn=user.uuid,
                            uuid=event.uuid or str(event.line_no),
                            parent=event.parent_uuid or event.logical_parent_uuid or "unknown",
                        )
                    )
                if event.timestamp_ms is None and str(event.data.get("type") or "").lower() in {"user", "assistant"}:
                    scoped_warnings.append(
                        _format_warning(
                            "missing_event_timestamp",
                            session=session_id,
                            turn=user.uuid,
                            uuid=event.uuid or str(event.line_no),
                        )
                    )
                if _is_unknown_record(event.data) and (in_window or event.timestamp_ms is None):
                    format_drift[str(event.data.get("type") or "unknown")] += 1

            for path in sorted({str(event.path) for event in related}):
                for raw_warning in read_warnings.get(path, ()):
                    scoped_warnings.append(
                        _contextualise_warning(
                            raw_warning,
                            session=session_id,
                            turn=user.uuid,
                        )
                    )
            scoped_warnings = _aggregate_warnings(scoped_warnings)

            # When a mid-turn parent link breaks before the turn finishes, keep
            # the following orphan records in the turn so tool results and the
            # final reply are recovered while the ``orphan_branch`` warning
            # still records the break.
            effective_events = group
            if related_orphans and not _has_terminal_reply(group):
                effective_events = sorted(related, key=lambda event: event.order)

            payload, turn_warnings = self._turn_payload(
                session_id=session_id,
                user=user,
                events=effective_events,
                session_title=session_title,
                next_user_ts=next_user_ts,
                sidechain_lookup=sidechain_lookup,
                initial_warnings=scoped_warnings,
            )
            turn_start = parse_timestamp_ms(payload.get("started_at"))
            turn_end = parse_timestamp_ms(payload.get("ended_at"))
            if turn_start is not None and turn_end is not None:
                if not (turn_start < window[1] and turn_end >= window[0]):
                    continue
            warnings.extend(turn_warnings)
            try:
                is_empty_abort = bool(payload.pop("_explicit_abort_without_work", False))
                obj = ConversationSlice.from_dict(payload)
                final = obj.finalize()
                if is_empty_abort:
                    abort_record = next(
                        (event for event in reversed(effective_events) if _is_explicit_cancel(event.data)),
                        None,
                    )
                    if abort_record is not None:
                        abort_ms = (
                            abort_record.timestamp_ms
                            or user.timestamp_ms
                            or max(
                                (event.timestamp_ms for event in effective_events if event.timestamp_ms is not None),
                                default=0,
                            )
                        )
                        if not _in_window(abort_ms, window):
                            continue
                        native_id = str(payload.get("native_unit", {}).get("id") or user.uuid)
                        omission = {
                            "source": self.name,
                            "conversation": {"id": session_id},
                            "native_unit": {"kind": "turn", "id": native_id},
                            "at": _iso_ms(abort_ms),
                            "reason": "explicit_abort_without_work",
                            "source_ref": _source_ref(abort_record),
                            "adapter": {"name": self.name, "version": ADAPTER_VERSION},
                        }
                        omission["omission_id"] = stable_omission_id(
                            self.name, session_id, "turn", native_id, "explicit_abort_without_work"
                        )
                        omissions.append(omission)
                    continue
                slices.append(final if final is not None else obj)
            except Exception as exc:
                warnings.append(
                    f"unsupported_format session={session_id} turn={user.uuid} "
                    f"error={type(exc).__name__}"
                )

        for event in unassigned_orphans:
            if _in_window(event.timestamp_ms, window):
                warnings.append(
                    _format_warning(
                        "orphan_branch",
                        session=session_id,
                        uuid=event.uuid or str(event.line_no),
                        parent=event.parent_uuid or event.logical_parent_uuid or "unknown",
                    )
                )
        for event in unassigned_unknowns:
            if _in_window(event.timestamp_ms, window):
                warnings.append(
                    _format_warning(
                        "unsupported_format",
                        session=session_id,
                        uuid=event.uuid or str(event.line_no),
                        type=str(event.data.get("type") or "unknown"),
                    )
                )
        return slices, _aggregate_warnings(warnings), omissions

    def _turn_payload(
        self,
        *,
        session_id: str,
        user: _Event,
        events: Sequence[_Event],
        session_title: Optional[str],
        next_user_ts: Optional[int],
        sidechain_lookup: Callable[[Optional[str], Path], Optional[_Sidechain]],
        initial_warnings: Sequence[str] = (),
    ) -> Tuple[Dict[str, Any], List[str]]:
        warnings: List[str] = list(initial_warnings)
        omissions: List[str] = []
        user_text, stripped_tags, _ = _extract_user_content(user.data)
        for tag in dict.fromkeys(stripped_tags):
            omissions.append(f"injected_section:{tag}")

        started_ms = user.timestamp_ms
        if started_ms is None:
            started_ms = next((event.timestamp_ms for event in events if event.timestamp_ms is not None), None)
        all_timestamps = [
            event.timestamp_ms
            for event in events
            if event.timestamp_ms is not None and not _is_compact_or_noise(event.data)
        ]
        last_ms = max(all_timestamps, default=started_ms)
        duration_ms = _turn_duration_ms(events)
        readable: List[Tuple[_Event, str, Optional[str]]] = []
        terminal: List[Tuple[_Event, str]] = []
        saw_terminal_stop_after_readable = False
        last_assistant_stop: Optional[str] = None
        explicit_cancels = [event for event in events if _is_explicit_cancel(event.data)]
        pending_ask: Dict[str, List[str]] = {}

        blocks: List[Dict[str, Any]] = []
        if user_text:
            bounded_user, dropped = bound_block_text(user_text, MAX_BLOCK_TEXT)
            if dropped:
                warnings.append(f"block_text_omitted chars={dropped}")
            blocks.append(
                _block(
                    kind="message",
                    author_role="self",
                    at_ms=user.timestamp_ms or started_ms,
                    text=bounded_user,
                    source_ref=_source_ref(user),
                )
            )

        for event in events:
            data = event.data
            if _is_assistant_record(data):
                stop_reason = _stop_reason(data)
                if stop_reason is not None:
                    last_assistant_stop = stop_reason
                text = _extract_text(data)
                if text:
                    readable.append((event, text, stop_reason))
                    if stop_reason in _TERMINAL_STOP_REASONS:
                        terminal.append((event, text))
                        saw_terminal_stop_after_readable = False
                elif readable and stop_reason in _TERMINAL_STOP_REASONS:
                    # Streaming Claude exports may emit text in one record and
                    # ``stop_reason: "end_turn"`` in a trailing empty record.
                    saw_terminal_stop_after_readable = True
                for tool_id, questions in _ask_question_tools(data).items():
                    pending_ask[tool_id] = questions
                continue

            answer_blocks = _ask_answer_blocks(event, pending_ask, warnings)
            blocks.extend(answer_blocks)

        if not terminal and readable:
            if saw_terminal_stop_after_readable or (
                duration_ms is not None
                and not explicit_cancels
                and last_assistant_stop not in {"tool_use", "max_tokens"}
            ):
                final_event, final_text, _ = readable[-1]
                terminal.append((final_event, final_text))

        if terminal:
            final_event, final_text = terminal[-1]
            bounded_final, dropped = bound_block_text(final_text, MAX_BLOCK_TEXT)
            if dropped:
                warnings.append(f"block_text_omitted chars={dropped}")
            blocks.append(
                _block(
                    kind="agent_message",
                    author_role="agent",
                    at_ms=final_event.timestamp_ms or last_ms or started_ms,
                    text=bounded_final,
                    source_ref=_source_ref(final_event),
                )
            )
        elif readable:
            final_event, final_text, _ = readable[-1]
            bounded_final, dropped = bound_block_text(final_text, MAX_BLOCK_TEXT)
            if dropped:
                warnings.append(f"block_text_omitted chars={dropped}")
            blocks.append(
                _block(
                    kind="agent_message",
                    author_role="agent",
                    at_ms=final_event.timestamp_ms or last_ms or started_ms,
                    text=bounded_final,
                    source_ref=_source_ref(final_event),
                )
            )
            if not explicit_cancels:
                warnings.append(f"incomplete_turn session={session_id} turn={user.uuid}")
        else:
            if not explicit_cancels:
                warnings.append(f"incomplete_turn session={session_id} turn={user.uuid} no_readable_text")

        if len(blocks) > MAX_BLOCKS:
            dropped_blocks = len(blocks) - MAX_BLOCKS
            if blocks[-1].get("kind") == "agent_message":
                blocks = [*blocks[: MAX_BLOCKS - 1], blocks[-1]]
            else:
                blocks = blocks[:MAX_BLOCKS]
            warnings.append(f"blocks_omitted count={dropped_blocks}")

        delegations = self._delegations(
            events=events,
            project_dir=user.path.parent,
            sidechain_lookup=sidechain_lookup,
            warnings=warnings,
        )

        if started_ms is None:
            started_ms = 0
            warnings.append(f"missing_event_timestamp session={session_id} turn={user.uuid}")

        ended_ms = last_ms or started_ms
        if duration_ms is not None:
            ended_ms = max(ended_ms, started_ms + duration_ms)
        elif not terminal and not explicit_cancels and next_user_ts is not None:
            ended_ms = max(ended_ms, next_user_ts)
        if ended_ms <= started_ms:
            ended_ms = started_ms + 1

        turn_warnings = _aggregate_warnings(warnings)
        missing_retained_ts = any(
            event.timestamp_ms is None
            and (
                _is_real_user(event.data)
                or _is_assistant_record(event.data)
                or _is_unknown_record(event.data)
            )
            for event in events
        )
        completeness_partial = (not terminal and not explicit_cancels) or missing_retained_ts

        cwd = _first_value(events, "cwd", "workingDirectory", "workdir")
        project = user.path.parent.name
        title = session_title
        source_refs: List[str] = []
        for block in blocks:
            refs = block.get("source_refs") if isinstance(block, Mapping) else None
            if isinstance(refs, Sequence) and not isinstance(refs, (str, bytes)):
                source_refs.extend(str(ref) for ref in refs if ref)
        for delegation in delegations:
            refs = delegation.get("source_refs") if isinstance(delegation, Mapping) else None
            if isinstance(refs, Sequence) and not isinstance(refs, (str, bytes)):
                source_refs.extend(str(ref) for ref in refs if ref)
        source_refs = list(dict.fromkeys(source_refs))

        native_id = user.uuid or _payload_hash(user.data)
        slice_id = stable_slice_id(self.name, session_id, "turn", native_id)
        tool_observations, summary_refs = _tool_observations(events)
        execution_evidence = build_execution_evidence(
            changed_targets=tool_observations.get("changed_targets") or [],
            other_targets=tool_observations.get("other_targets") or [],
            checks=tool_observations.get("checks") or [],
            failures=tool_observations.get("failures") or [],
            omitted_count=tool_observations.get("omitted_count") or 0,
        )
        if tool_observations.get("source_refs"):
            execution_evidence["source_refs"] = tool_observations["source_refs"]

        turn_completion = "completed" if terminal else (
            "interrupted_with_result"
            if explicit_cancels
            and has_substantive_result(
                execution_evidence,
                successful_commands=tool_observations.get("successful_commands", []),
                unverified_commands=tool_observations.get("unverified_commands", []),
                unverified_tools=tool_observations.get("unverified_tools", []),
                completed_delegations=delegations,
            )
            else "incomplete"
        )
        classified = classify_warnings(turn_warnings)
        source_refs.extend(summary_refs)
        source_refs = list(dict.fromkeys(source_refs))
        projects_root = self._projects_root()
        payload = {
            "schema_version": SCHEMA_VERSION,
            "slice_id": slice_id,
            "revision": None,
            "source": self.name,
            "conversation": {"id": session_id, "title": title},
            "native_unit": {"kind": "turn", "id": native_id},
            "started_at": _iso_ms(started_ms),
            "ended_at": _iso_ms(ended_ms),
            "workspace": cwd,
            "blocks": blocks,
            "execution_evidence": execution_evidence,
            "delegations": [
                {key: value for key, value in delegation.items() if key != "at_ms"}
                for delegation in delegations
            ],
            "content_completeness": (
                classified["content_completeness"]
                if classified["content_completeness"] != "complete"
                else ("partial" if completeness_partial else "complete")
            ),
            "turn_completion": turn_completion,
            "provenance_trimmed": classified["provenance_trimmed"],
            "omissions": list(dict.fromkeys(omissions)),
            "warnings": turn_warnings,
            "source_refs": source_refs,
            "source_meta": {
                "session_id": session_id,
                "project": project,
                "files": sorted({relative_locator(projects_root, event.path) for event in events}),
                "evidence_records": [
                    {
                        "ref": _source_ref(event),
                        "locator": relative_locator(projects_root, event.path),
                        "offset": event.offset_start,
                        "length": event.offset_end - event.offset_start,
                        "sha256": event.raw_hash,
                    }
                    for event in events
                    if event.raw_hash is not None and _has_tool_block(event.data)
                ],
                "turn_duration_ms": duration_ms,
            },
            "adapter": {"name": self.name, "version": ADAPTER_VERSION},
            "materialized_at": _iso_ms(int(datetime.now(tz=_UTC).timestamp() * 1000)),
        }
        if explicit_cancels and not terminal and turn_completion == "incomplete":
            if has_own_words(payload):
                payload["quality_flags"] = [INTERRUPTED_FLAG]
            else:
                payload["_explicit_abort_without_work"] = True
        return payload, turn_warnings

    # ------------------------------------------------------------------
    # Sidechains and delegation handling
    # ------------------------------------------------------------------
    @staticmethod
    def _sidechain_from_parsed(item: _ParsedFile) -> Optional[_Sidechain]:
        events = sorted(item.events, key=lambda event: event.order)
        if not events:
            return None
        agent_id = _agent_id_from_path(item.path)
        for event in events:
            candidate = _first_value_from_mapping(event.data, "agentId", "agent_id", "agentID")
            if candidate:
                agent_id = str(candidate)
                break
        if not agent_id:
            return None
        initial = next((_extract_text(event.data) for event in events if _is_real_user(event.data)), None)
        finals = [
            (event, _extract_text(event.data))
            for event in events
            if _is_assistant_record(event.data)
            and _stop_reason(event.data) in _TERMINAL_STOP_REASONS
            and _extract_text(event.data)
        ]
        fallback = [
            (event, _extract_text(event.data))
            for event in events
            if _is_assistant_record(event.data) and _extract_text(event.data)
        ]
        final_event, final_text = (finals[-1] if finals else fallback[-1] if fallback else (None, None))
        return _Sidechain(
            agent_id=agent_id,
            session_id=events[0].session_id,
            initial_prompt=initial,
            final_text=final_text,
            final_event=final_event,
            path=item.path,
        )

    def _delegations(
        self,
        *,
        events: Sequence[_Event],
        project_dir: Path,
        sidechain_lookup: Callable[[Optional[str], Path], Optional[_Sidechain]],
        warnings: List[str],
    ) -> List[Dict[str, Any]]:
        pending_results: Dict[str, str] = {}
        result_agent_ids: Dict[str, str] = {}
        for event in events:
            if event.data.get("type") != "user":
                continue
            event_tool_result = event.data.get("toolUseResult", event.data.get("tool_use_result"))
            event_agent_id = (
                _first_value_from_mapping(event_tool_result, "agentId", "agent_id", "agentID")
                if isinstance(event_tool_result, Mapping)
                else None
            )
            for block in _content_blocks(event.data):
                if not isinstance(block, Mapping) or block.get("type") != "tool_result":
                    continue
                tool_id = block.get("tool_use_id") or block.get("toolUseId")
                if not tool_id:
                    continue
                key = str(tool_id)
                text = _flatten_tool_result(block.get("content"))
                if text:
                    pending_results[key] = text
                block_agent = _first_value_from_mapping(block, "agentId", "agent_id", "agentID") or event_agent_id
                if block_agent:
                    result_agent_ids[key] = str(block_agent)

        out: List[Dict[str, Any]] = []
        seen: set[str] = set()
        omitted = 0
        for event in events:
            if not _is_assistant_record(event.data):
                continue
            for block in _content_blocks(event.data):
                if not isinstance(block, Mapping) or block.get("type") != "tool_use":
                    continue
                name = str(block.get("name") or block.get("function", {}).get("name") or "")
                input_data = block.get("input") if isinstance(block.get("input"), Mapping) else {}
                if not _is_delegation_tool(name, input_data):
                    continue
                tool_id = str(block.get("id") or "")
                agent_id = _first_value_from_mapping(block, "agentId", "agent_id", "agentID")
                if not agent_id:
                    agent_id = _first_value_from_mapping(input_data, "agentId", "agent_id", "agentID")
                if not agent_id and tool_id:
                    agent_id = result_agent_ids.get(tool_id)
                agent_id = str(agent_id) if agent_id else None
                key = agent_id or tool_id or _payload_hash(block)
                if key in seen:
                    continue
                seen.add(key)
                if len(out) >= MAX_DELEGATIONS:
                    omitted += 1
                    continue
                agent_path = _first_value_from_mapping(input_data, "subagent_type", "agent_type")
                agent_path = _clean_text(agent_path) if agent_path else None
                raw_task = _first_value_from_mapping(input_data, "prompt", "description")
                task = _clean_text(raw_task) if raw_task else None
                delegation_warnings: List[str] = []
                if task and len(task) > _MAX_DELEGATION_TASK_LENGTH:
                    task = task[: _MAX_DELEGATION_TASK_LENGTH - 1] + "…"
                    delegation_warnings.append("task_truncated")
                result = pending_results.get(tool_id) if tool_id else None
                side = sidechain_lookup(agent_id, project_dir) if agent_id else None
                if not result and side:
                    result = side.final_text
                if side and result and side.final_text and _clean_text(result) == _clean_text(side.final_text):
                    result = side.final_text
                if result and len(result) > _MAX_DELEGATION_RESULT_LENGTH:
                    result, _ = bound_block_text(result, _MAX_DELEGATION_RESULT_LENGTH)
                    delegation_warnings.append("result_truncated")
                status = "complete" if result else "partial"
                ref = _source_ref(event)
                delegation: Dict[str, Any] = {
                    "agent_id": agent_id,
                    "agent_path": agent_path,
                    "thread_id": side.session_id if side else None,
                    "child_thread_id": side.session_id if side else None,
                    "turn_id": None,
                    "task": task,
                    "status": status,
                    "result": result,
                    "source_refs": [ref] if ref else [],
                    "at_ms": event.timestamp_ms,
                }
                if delegation_warnings:
                    delegation["warnings"] = delegation_warnings
                out.append(delegation)
        if omitted:
            warnings.append(f"delegations_omitted count={omitted}")
        return out

    # ------------------------------------------------------------------
    # Helpers and model conversion
    # ------------------------------------------------------------------
    def _normalise_includes(self, values: Iterable[Any]) -> set[str]:
        result: set[str] = set()
        for value in values:
            text = str(value)
            source, separator, native = text.partition(":")
            if separator and source == self.name and native:
                result.add(native)
        return result

    @staticmethod
    def _window_bounds(request: SourceScanRequest) -> Tuple[int, int]:
        window = getattr(request, "window", request)
        from_ms = getattr(window, "from_ms", None)
        to_ms = getattr(window, "to_ms", None)
        if from_ms is None:
            from_ms = parse_timestamp_ms(getattr(window, "from_iso", None))
        if to_ms is None:
            to_ms = parse_timestamp_ms(getattr(window, "to_iso", None))
        return int(from_ms or 0), int(to_ms if to_ms is not None else 2**63 - 1)

    def _result(
        self,
        *,
        status: str,
        slices: Sequence[Any] = (),
        omissions: Sequence[Any] = (),
        reused_slice_ids: Sequence[str] = (),
        reused_omission_ids: Sequence[str] = (),
        checkpoint: Any = None,
        warnings: Sequence[str] = (),
        error: Any = None,
        stats: Optional[Mapping[str, Any]] = None,
    ) -> AdapterResult:
        return AdapterResult(
            source=self.name,
            status=status,
            slices=tuple(slices),
            omissions=tuple(omissions),
            reused_slice_ids=tuple(reused_slice_ids),
            reused_omission_ids=tuple(reused_omission_ids),
            checkpoint=checkpoint,
            warnings=tuple(warnings),
            error=error,
            stats=dict(stats or {}),
        )


# ----------------------------------------------------------------------
# Pure parsing helpers
# ----------------------------------------------------------------------
def _session_id(data: Mapping[str, Any], path: Path) -> str:
    for key in ("sessionId", "session_id", "conversationId", "conversation_id"):
        value = data.get(key)
        if value not in (None, ""):
            return str(value)
    return path.stem


def _agent_id_from_path(path: Path) -> Optional[str]:
    stem = path.stem
    for prefix in ("agent-", "agent_", "subagent-"):
        if stem.startswith(prefix):
            return stem[len(prefix) :]
    return stem or None


def _iso_ms(value: Optional[int]) -> str:
    return iso_from_ms(int(value or 0)) or "1970-01-01T00:00:00.000Z"


def _in_window(timestamp_ms: Optional[int], window: Tuple[int, int]) -> bool:
    return timestamp_ms is not None and window[0] <= timestamp_ms < window[1]


def _format_warning(code: str, **fields: Any) -> str:
    """Render a compact, grep-friendly warning with deterministic location."""

    parts = [str(code)]
    for key in sorted(fields):
        value = fields[key]
        if value in (None, ""):
            continue
        text = re.sub(r"\s+", " ", str(value)).strip()
        if len(text) > 240:
            text = text[:239] + "…"
        parts.append(f"{key}={text}")
    return " ".join(parts)


def _warning_field(value: str, name: str) -> str:
    match = re.search(rf"(?:^|\s){re.escape(name)}=([^\s]+)", value)
    return match.group(1) if match else ""


def _contextualise_warning(value: Any, *, session: str, turn: str) -> str:
    text = str(value)
    if "session=" not in text:
        text = f"{text} session={session}"
    if "turn=" not in text:
        text = f"{text} turn={turn}"
    return text


def _aggregate_warnings(values: Sequence[Any], limit: int = _MAX_WARNING_ITEMS) -> List[str]:
    """Aggregate same-class warnings and cap the result with omitted_count."""

    grouped: Dict[Tuple[str, str, str, str], List[Any]] = {}
    order: List[Tuple[str, str, str, str]] = []
    for raw in values:
        text = str(raw)
        code = warning_code(text)
        key = (code, _warning_field(text, "session"), _warning_field(text, "turn"), _warning_field(text, "path"))
        if key not in grouped:
            grouped[key] = [text, 1]
            order.append(key)
        else:
            grouped[key][1] = int(grouped[key][1]) + 1

    rendered: List[str] = []
    for key in order:
        first, count = grouped[key]
        if int(count) > 1:
            rendered.append(f"{first} count={count} omitted_count={int(count) - 1}")
        else:
            rendered.append(str(first))
    if len(rendered) <= limit:
        return rendered
    keep = max(0, limit - 1)
    omitted = len(rendered) - keep
    return [*rendered[:keep], f"warning_summary limit={limit} omitted_count={omitted}"]


def _message(data: Mapping[str, Any]) -> Mapping[str, Any]:
    value = data.get("message")
    return value if isinstance(value, Mapping) else data


def _content_value(data: Mapping[str, Any]) -> Any:
    message = _message(data)
    return message.get("content")


def _content_blocks(data: Mapping[str, Any]) -> List[Any]:
    value = _content_value(data)
    if isinstance(value, list):
        return list(value)
    return []


def _has_tool_block(data: Mapping[str, Any]) -> bool:
    for block in _content_blocks(data):
        if isinstance(block, Mapping) and block.get("type") in {"tool_use", "tool_result"}:
            return True
    return False


def _is_trimmable_noise(data: Mapping[str, Any]) -> bool:
    typ = str(data.get("type") or "").lower()
    if typ in _TRIMMABLE_NOISE_TYPES:
        return True
    if data.get("isCompactSummary") or data.get("compactMetadata") or data.get("isMeta"):
        return True
    subtype = str(data.get("subtype") or "").lower()
    if "compact" in subtype or "file-history" in subtype or "file_history" in subtype or subtype in {"away_summary", "turn_duration"}:
        return True
    return False


def _trim_noise_record(data: Mapping[str, Any]) -> Dict[str, Any]:
    trimmed: Dict[str, Any] = {}
    for key in _STRUCTURAL_KEYS:
        if key in data:
            value = data[key]
            if key == "compactMetadata":
                trimmed[key] = bool(value)
            else:
                trimmed[key] = value
    return trimmed


def _extract_text_parts(data: Mapping[str, Any]) -> List[str]:
    message = _message(data)
    value = message.get("content")
    if value is None and isinstance(data.get("message"), str):
        value = data.get("message")
    if isinstance(value, str):
        cleaned = _clean_text(value)
        return [cleaned] if cleaned else []
    if not isinstance(value, list):
        return []
    parts: List[str] = []
    for item in value:
        if isinstance(item, str):
            cleaned = _clean_text(item)
            if cleaned:
                parts.append(cleaned)
            continue
        if not isinstance(item, Mapping):
            continue
        kind = str(item.get("type") or "").lower()
        if kind in {"text", "output_text", "input_text"}:
            text = item.get("text", item.get("value", ""))
            if isinstance(text, str):
                cleaned = _clean_text(text)
                if cleaned:
                    parts.append(cleaned)
        elif not kind and isinstance(item.get("text"), str):
            cleaned = _clean_text(item["text"])
            if cleaned:
                parts.append(cleaned)
    return parts


def _extract_text(data: Mapping[str, Any]) -> str:
    return _clean_text("\n".join(_extract_text_parts(data)))


def _extract_user_content(data: Mapping[str, Any]) -> Tuple[str, List[str], bool]:
    """Strip host-injected wrapper parts while preserving the real user prompt."""

    parts = _extract_text_parts(data)
    if not parts:
        return "", [], False
    kept: List[str] = []
    stripped_tags: List[str] = []
    injected_parts = 0
    for part in parts:
        remaining, tags = strip_injected_sections(part)
        stripped_tags.extend(tags)
        if not remaining:
            injected_parts += 1
            continue
        if is_injected_text(remaining):
            injected_parts += 1
            continue
        kept.append(remaining)
    if kept:
        return _clean_text("\n".join(kept)), stripped_tags, False
    return "", stripped_tags, injected_parts > 0


def _clean_text(value: Any) -> str:
    if value is None:
        return ""
    return str(value).replace("\r\n", "\n").strip()


def _is_resume_placeholder(data: Mapping[str, Any]) -> bool:
    """Recognise the reply Claude Code writes itself when it resumes a session.

    It closes a turn that was cut short, often hours later, and carries a
    terminal stop reason.  Read as a reply it would replace what the agent
    really said, mark the turn completed and stretch it to the resume time.
    """

    if data.get("type") != "assistant" or _message(data).get("model") != "<synthetic>":
        return False
    return _extract_text(data) == "No response requested."


def _is_compact_or_noise(data: Mapping[str, Any]) -> bool:
    typ = str(data.get("type") or "").lower()
    if typ in {
        "agent-name",
        "agent_name",
        "ai-title",
        "ai_title",
        "custom-title",
        "custom_title",
        "file-history-delta",
        "file-history-snapshot",
        "file_history_delta",
        "file_history_snapshot",
        "compact_boundary",
        "last-prompt",
        "last_prompt",
        "mode",
        "permission-mode",
        "permission_mode",
        "queue-operation",
        "queue_operation",
        "summary",
        "attachment",
        "file-history",
        "file_history",
    }:
        return True
    if data.get("isCompactSummary") or data.get("compactMetadata") or data.get("isMeta"):
        return True
    subtype = str(data.get("subtype") or "").lower()
    if (
        "compact" in subtype
        or "file-history" in subtype
        or "file_history" in subtype
        or subtype in {"away_summary", "turn_duration"}
    ):
        return True
    return _is_resume_placeholder(data)


_SYSTEM_TEXT_MARKERS = (
    "<task-notification",
    "<system-reminder",
    "<task-completed",
    "<local-command",
    "<command-name>",
    "<command-message>",
    "<deferred-tools>",
)


def _is_real_user(data: Mapping[str, Any]) -> bool:
    if str(data.get("type") or "").lower() != "user":
        return False
    if _is_compact_or_noise(data):
        return False
    for key in ("toolUseResult", "tool_use_result", "toolResult", "isMeta", "meta"):
        if key in data and (key not in {"isMeta", "meta"} or data.get(key)):
            return False
    content = _content_value(data)
    blocks = content if isinstance(content, list) else []
    if blocks and all(
        isinstance(block, Mapping)
        and str(block.get("type") or "").lower() in {"tool_result", "toolresult", "thinking", "attachment", "image", "document"}
        for block in blocks
    ):
        return False
    raw_text = _extract_text(data)
    if not raw_text:
        return False
    if _TEXT_CANCEL_RE.match(raw_text):
        return False
    cleaned, _tags, all_injected = _extract_user_content(data)
    if not cleaned or all_injected:
        return False
    lowered = cleaned.lstrip().lower()
    if any(lowered.startswith(marker) for marker in _SYSTEM_TEXT_MARKERS):
        return False
    return True


def _is_assistant_record(data: Mapping[str, Any]) -> bool:
    if str(data.get("type") or "").lower() != "assistant":
        return False
    if _is_compact_or_noise(data):
        return False
    return True


def _has_terminal_reply(events: Sequence[_Event]) -> bool:
    for event in events:
        if _is_assistant_record(event.data) and _stop_reason(event.data) in _TERMINAL_STOP_REASONS:
            return True
    return False


def _is_explicit_cancel(data: Mapping[str, Any]) -> bool:
    """Recognise Claude's structured and textual explicit-cancel markers."""

    record_type = str(data.get("type") or "").lower()
    subtype = str(data.get("subtype") or data.get("status") or "").lower()
    if record_type in {"result", "system", "event"} and subtype in {
        "turn_aborted", "turn_cancelled", "turn_canceled", "cancelled", "canceled",
        "user_cancelled", "user_canceled",
    }:
        return True
    if record_type == "user" and not _is_compact_or_noise(data):
        raw_text = _extract_text(data)
        if raw_text and _TEXT_CANCEL_RE.match(raw_text):
            return True
    message = data.get("message") if isinstance(data.get("message"), Mapping) else {}
    stop = str(
        message.get("stop_reason", message.get("stopReason", data.get("stop_reason", data.get("stopReason", ""))))
        or ""
    ).lower()
    return stop in {"user_cancelled", "user_canceled", "cancelled", "canceled"}


def _stop_reason(data: Mapping[str, Any]) -> Optional[str]:
    message = _message(data)
    value = message.get("stop_reason", message.get("stopReason", data.get("stop_reason", data.get("stopReason"))))
    if value is None and data.get("end_turn") is True:
        return "end_turn"
    return str(value).lower() if value not in (None, "") else None


_DURATION_KEYS = (
    "turn_duration",
    "turnDuration",
    "turn_duration_ms",
    "turnDurationMs",
    "duration_ms",
    "durationMs",
)


def _record_duration_ms(data: Mapping[str, Any]) -> Optional[int]:
    for key in _DURATION_KEYS:
        if key not in data:
            continue
        value = data.get(key)
        if isinstance(value, Mapping):
            value = value.get("ms", value.get("milliseconds", value.get("durationMs")))
        if isinstance(value, bool) or value in (None, ""):
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number < 1000 and isinstance(value, float):
            number *= 1000
        return max(0, int(number))
    return None


def _turn_duration_ms(events: Sequence[_Event]) -> Optional[int]:
    for event in events:
        found = _record_duration_ms(event.data)
        if found is not None:
            return found
    return None


def _is_unknown_record(data: Mapping[str, Any]) -> bool:
    """Return whether a mapping has a source record type we do not model."""

    value = data.get("type")
    if value in (None, ""):
        return False
    return str(value).strip().lower() not in _KNOWN_RECORD_TYPES


def _summary_values(value: Any, keys: Sequence[str]) -> List[str]:
    """Extract bounded, human-readable fields without retaining tool raw."""

    result: List[str] = []
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(("{", "[")):
            try:
                return _summary_values(json.loads(stripped), keys)
            except (TypeError, ValueError):
                return []
        return result
    if isinstance(value, Mapping):
        for key in keys:
            if key not in value:
                continue
            candidate = value.get(key)
            candidates = candidate if isinstance(candidate, (list, tuple, set)) else [candidate]
            for item in candidates:
                if isinstance(item, Mapping):
                    item = _first_value_from_mapping(item, "file_path", "path", "file", "filename", "target", "name")
                text = _clean_text(item)
                if text:
                    result.append(text)
        for key in ("arguments", "input", "result", "data", "output", "content", "details"):
            nested = value.get(key)
            if isinstance(nested, Mapping) or isinstance(nested, (list, tuple, set)):
                result.extend(_summary_values(nested, keys))
            elif isinstance(nested, str) and nested.lstrip().startswith(("{", "[")):
                result.extend(_summary_values(nested, keys))
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            result.extend(_summary_values(item, keys))
    return result


def _shell_command_raw(input_data: Mapping[str, Any]) -> str:
    """Return the untruncated command a shell-style tool was asked to run."""

    for key in ("command", "cmd", "script"):
        value = input_data.get(key)
        if isinstance(value, (list, tuple)):
            value = " ".join(str(part) for part in value)
        text = re.sub(r"\s+", " ", str(value or "")).strip()
        if text:
            return text
    return ""


def _bounded_summary_values(values: Iterable[str], limit: int = MAX_SUMMARY_ITEMS) -> Tuple[List[str], int]:
    seen: set[str] = set()
    output: List[str] = []
    omitted = 0
    for value in values:
        text = re.sub(r"\s+", " ", str(value)).strip()
        if not text:
            continue
        if len(text) > 512:
            text = text[:511] + "…"
        if text in seen:
            continue
        seen.add(text)
        if len(output) >= limit:
            omitted += 1
            continue
        output.append(text)
    return output, omitted


def _tool_observations(events: Sequence[_Event]) -> Tuple[Dict[str, Any], List[str]]:
    """Project raw deterministic tool facts before they are classified."""

    changed: List[str] = []
    other: List[str] = []
    # Each entry carries (display_check, is_command, full_check_for_priority).
    checks: List[Tuple[str, bool, str]] = []
    failures: List[str] = []
    successful_commands: List[str] = []
    unverified_commands: List[str] = []
    unverified_tools: List[str] = []
    refs: List[str] = []
    omitted = 0
    edit_tools = {"edit", "write", "multiedit", "notebookedit", "apply_patch", "patch"}
    shell_tools = {"bash", "shell", "sh", "zsh", "exec", "run_command",
                   "run_terminal_cmd", "terminal"}
    delegation_tools = {"task", "agent", "delegate", "spawn", "subagent", "run_subagent"}
    edit_path_keys = ("changed_targets", "changed_files", "files", "paths", "file_path", "path", "file", "filename", "target")

    results: Dict[str, List[Mapping[str, Any]]] = {}
    result_refs: Dict[str, List[str]] = {}
    for event in events:
        for block in _content_blocks(event.data):
            if not isinstance(block, Mapping) or block.get("type") != "tool_result":
                continue
            identity = str(block.get("tool_use_id") or "")
            if not identity:
                omitted += 1
                continue
            envelope = dict(block)
            envelope.setdefault("is_error", False)
            details = event.data.get("toolUseResult")
            if isinstance(details, Mapping):
                envelope["details"] = details
            results.setdefault(identity, []).append(envelope)
            result_refs.setdefault(identity, []).append(_source_ref(event))

    seen: set[str] = set()
    for event in events:
        if not _is_assistant_record(event.data):
            continue
        for block in _content_blocks(event.data):
            if not isinstance(block, Mapping) or block.get("type") != "tool_use":
                continue
            name = str(block.get("name") or "tool").strip()
            lowered = name.lower()
            identity = str(block.get("id") or "")
            if identity:
                seen.add(identity)
            if lowered in delegation_tools or lowered == "askuserquestion":
                continue
            input_data = block.get("input") if isinstance(block.get("input"), Mapping) else {}
            matched = results.get(identity, []) if identity else []
            state = paired_status(block, matched)
            raw_command = _shell_command_raw(input_data) if lowered in shell_tools else ""
            display_command = raw_command[:_MAX_COMMAND_LENGTH] if raw_command else ""
            label = display_command or name
            full_label = raw_command or name
            checks.append((f"{label}: {state}", bool(raw_command), f"{full_label}: {state}"))
            refs.extend([_source_ref(event), *result_refs.get(identity, [])])
            if state == "passed":
                if raw_command:
                    successful_commands.append(f"{raw_command}: passed")
                else:
                    unverified_tools.append(name)
                if lowered in edit_tools:
                    changed.extend(_summary_values(input_data, edit_path_keys))
                changed.extend(_summary_values(input_data, ("changed_targets", "changed_files")))
            elif state in {"unknown", "pending"}:
                if raw_command:
                    unverified_commands.append(f"{raw_command}: {state}")
                else:
                    unverified_tools.append(name)
                if lowered in edit_tools:
                    other.extend(_summary_values(input_data, edit_path_keys))
            if state in {"failed", "interrupted"}:
                result = next((r for r in matched if paired_status(r, []) == state), matched[-1] if matched else block)
                failures.append(f"{label}: {state}: {failure_text(result)}")
    for identity, values in results.items():
        if identity not in seen:
            omitted += 1
            if paired_status(values[-1], []) in {"failed", "interrupted"}:
                failures.append(f"unmatched tool result {identity}: {failure_text(values[-1])}")
                refs.extend(result_refs[identity])

    clean_changed, non_path_changed, dropped_changed = partition_targets(changed)
    other.extend(non_path_changed)
    changed_values, changed_omitted = _bounded_summary_values(clean_changed)
    other_values, other_omitted = _bounded_summary_values(other)
    checks.sort(key=lambda item: evidence_priority(item[2], command=item[1]))
    check_values, check_omitted = _bounded_summary_values(item[0] for item in checks)
    failure_values, failure_omitted = _bounded_summary_values(failures)
    summary = {
        "changed_targets": changed_values,
        "other_targets": other_values,
        "checks": check_values,
        "failures": failure_values,
        "successful_commands": list(dict.fromkeys(successful_commands)),
        "unverified_commands": list(dict.fromkeys(unverified_commands)),
        "unverified_tools": list(dict.fromkeys(unverified_tools)),
        "omitted_count": omitted + dropped_changed + changed_omitted + other_omitted + check_omitted + failure_omitted,
    }
    return summary, list(dict.fromkeys(refs))


def _ask_question_tools(data: Mapping[str, Any]) -> Dict[str, List[str]]:
    result: Dict[str, List[str]] = {}
    if not _is_assistant_record(data):
        return result
    for block in _content_blocks(data):
        if not isinstance(block, Mapping) or str(block.get("type") or "").lower() != "tool_use":
            continue
        name = str(block.get("name") or block.get("function", {}).get("name") or "")
        if name.lower() != "askuserquestion":
            continue
        tool_id = block.get("id") or block.get("tool_use_id") or block.get("toolUseId")
        if not tool_id:
            continue
        input_data = block.get("input") if isinstance(block.get("input"), Mapping) else {}
        questions: List[str] = []
        raw_questions = input_data.get("questions", input_data.get("question"))
        if isinstance(raw_questions, Mapping):
            raw_questions = [raw_questions]
        if isinstance(raw_questions, list):
            for item in raw_questions:
                if isinstance(item, Mapping):
                    text = item.get("question") or item.get("header")
                else:
                    text = item
                if text:
                    questions.append(_clean_text(text))
        result[str(tool_id)] = questions
    return result


def _ask_answer_blocks(
    event: _Event,
    pending: Mapping[str, Sequence[str]],
    warnings: List[str],
) -> List[Dict[str, Any]]:
    data = event.data
    if str(data.get("type") or "").lower() != "user":
        return []
    candidates: List[Tuple[Optional[str], Any]] = []
    direct = data.get("toolUseResult", data.get("tool_use_result"))
    if direct is not None:
        direct_id = None
        if isinstance(direct, Mapping):
            direct_id = direct.get("tool_use_id") or direct.get("toolUseId") or direct.get("id")
        candidates.append((str(direct_id) if direct_id is not None else None, direct))
    for block in _content_blocks(data):
        if not isinstance(block, Mapping):
            continue
        if str(block.get("type") or "").lower() not in {"tool_result", "toolresult"}:
            continue
        tool_id = block.get("tool_use_id") or block.get("toolUseId")
        if tool_id is not None:
            tool_id = str(tool_id)
        candidates.append((tool_id, block.get("content")))

    blocks: List[Dict[str, Any]] = []
    for tool_id, value in candidates:
        if tool_id is not None and tool_id not in pending:
            continue
        if tool_id is None and not _looks_like_ask_answer(value):
            continue
        answers = _extract_answers(value)
        if not answers:
            continue
        lines: List[str] = []
        if isinstance(answers, Mapping):
            for key, answer in answers.items():
                answer_text = _clean_text(answer)
                if not answer_text:
                    continue
                label = _clean_text(key)
                lines.append(f"{label}: {answer_text}" if label else answer_text)
        elif isinstance(answers, list):
            lines.extend(_clean_text(item) for item in answers if _clean_text(item))
        else:
            lines.append(_clean_text(answers))
        if not lines:
            continue
        bounded, dropped = bound_block_text("\n".join(lines), MAX_BLOCK_TEXT)
        if dropped:
            warnings.append(f"block_text_omitted chars={dropped}")
        blocks.append(
            _block(
                kind="message",
                author_role="self",
                at_ms=event.timestamp_ms,
                text=bounded,
                source_ref=_source_ref(event),
            )
        )
    return blocks


def _looks_like_ask_answer(value: Any) -> bool:
    if isinstance(value, Mapping):
        return any(key in value for key in ("answers", "answer", "responses", "response", "selected"))
    if isinstance(value, list):
        return any(_looks_like_ask_answer(item) for item in value)
    if isinstance(value, str):
        lowered = value.lower()
        return "answers" in lowered or bool(re.search(r"\banswered\s*:", lowered))
    return False


def _extract_answers(value: Any) -> Any:
    if isinstance(value, Mapping):
        for key in ("answers", "answer", "responses", "response", "selected"):
            if key in value:
                return value[key]
        for key in ("result", "data", "output"):
            if key in value:
                nested = _extract_answers(value[key])
                if nested not in (None, "", {}, []):
                    return nested
        return value if value else None
    if isinstance(value, list):
        text_parts: List[str] = []
        for item in value:
            if isinstance(item, Mapping) and str(item.get("type") or "").lower() in {"text", "output_text"}:
                text_parts.append(_clean_text(item.get("text", "")))
            else:
                text_parts.append(_clean_text(item))
        text = "\n".join(part for part in text_parts if part)
        return _extract_answers(text) if text else None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        candidates = [text]
        match = re.search(r"(\{.*\})", text, flags=re.DOTALL)
        if match:
            candidates.insert(0, match.group(1))
        for candidate in candidates:
            try:
                decoded = json.loads(candidate)
            except (TypeError, ValueError):
                continue
            extracted = _extract_answers(decoded)
            if extracted not in (None, "", {}, []):
                return extracted
        match = re.match(r"(?:user\s+)?answered(?:\s+the\s+questions?)?\s*:\s*(.*)$", text, re.I | re.S)
        if match:
            return match.group(1).strip()
        return text
    return value


def _flatten_tool_result(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, str):
        return _clean_text(value)
    if isinstance(value, Mapping):
        kind = str(value.get("type") or "").lower()
        if kind in {"text", "output_text", "input_text"}:
            text = value.get("text", value.get("value"))
            if isinstance(text, str):
                return _clean_text(text)
        for key in ("text", "content", "result", "output", "message"):
            if key in value:
                flattened = _flatten_tool_result(value[key])
                if flattened:
                    return flattened
        answers = _extract_answers(value)
        if answers is not value:
            return _flatten_tool_result(answers)
        return ""
    if isinstance(value, list):
        parts = [part for part in (_flatten_tool_result(item) for item in value) if part]
        return _clean_text("\n".join(parts))
    return _clean_text(value)


def _is_delegation_tool(name: str, input_data: Mapping[str, Any]) -> bool:
    """True only when a tool hands work to a sub-agent.

    Carrying a ``prompt`` or ``description`` proves nothing -- ``TaskCreate``
    describes a todo item and delegates to no one -- so identity is what
    counts: a known delegation tool, or an input naming the agent to run.
    """

    if name.lower() in {"task", "agent", "delegate", "spawn", "subagent", "run_subagent"}:
        return True
    return any(
        input_data.get(key)
        for key in ("agentId", "agent_id", "agentID", "subagent_type", "agent_type")
    )


def _session_title(events: Sequence[_Event]) -> Optional[str]:
    custom: Optional[str] = None
    generated: Optional[str] = None
    for event in events:
        record_type = str(event.data.get("type") or "").lower()
        if record_type in {"custom-title", "custom_title"}:
            candidate = normalize_title(
                _first_value_from_mapping(event.data, "customTitle", "custom_title")
            )
            if candidate is not None:
                custom = candidate
        elif record_type in {"ai-title", "ai_title"}:
            candidate = normalize_title(
                _first_value_from_mapping(event.data, "aiTitle", "ai_title")
            )
            if candidate is not None:
                generated = candidate
    return custom or generated


def _source_ref(event: _Event) -> str:
    native = event.uuid or str(event.line_no)
    return f"{event.source}:{event.session_id}:{native}"


def _payload_hash(value: Any) -> str:
    try:
        encoded = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    except (TypeError, ValueError):
        encoded = repr(value)
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _first_value(events: Sequence[_Event], *keys: str) -> Any:
    for event in events:
        value = _first_value_from_mapping(event.data, *keys)
        if value not in (None, ""):
            return value
    return None


def _first_value_from_mapping(mapping: Mapping[str, Any], *keys: str) -> Any:
    for key in keys:
        value = mapping.get(key)
        if value not in (None, ""):
            return value
    return None


def _block(
    *,
    kind: str,
    author_role: str,
    at_ms: Optional[int],
    text: str,
    source_ref: Optional[str],
) -> Dict[str, Any]:
    cleaned = _clean_text(text)
    return {
        "kind": kind,
        "author_role": author_role,
        "origin": classify_origin(author_role, cleaned),
        "at": _iso_ms(at_ms),
        "text": cleaned,
        "context": False,
        "source_refs": [source_ref] if source_ref else [],
    }


__all__ = ["ClaudeAdapter"]
