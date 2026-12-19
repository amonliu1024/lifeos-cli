"""Deterministic discovery and checkpointing for Codex rollout JSONL."""

from __future__ import annotations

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


def _read_jsonl(path: Path, root: Path) -> _FileRead:
    locator = _relative_locator(root, path)
    scanned = read_jsonl_records(path, locator, allow_zstd=True)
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
