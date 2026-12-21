"""Shared file discovery, streaming JSONL reading and checkpoint helpers for adapters."""

from __future__ import annotations

import contextlib
import hashlib
import json
import re
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, BinaryIO, Callable, Dict, Iterable, Iterator, List, Mapping, Optional, Sequence, Tuple

from .core import AdapterResult, MAX_BLOCK_TEXT, canonical_json

UTC = timezone.utc
_NUMERIC_RE = re.compile(r"-?\d+(?:\.\d+)?")
_DAMAGED_SKIP_MARGIN_MS = 24 * 60 * 60 * 1000


def record_locator(locator: str, raw: bytes, offset: int) -> dict[str, Any]:
    return {
        "locator": locator,
        "offset": offset,
        "length": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }


def is_zstd_name(name: str) -> bool:
    return name.endswith((".zst", ".zstd"))


def zstd_available() -> bool:
    return shutil.which("zstd") is not None


@contextlib.contextmanager
def zstd_stream(handle: BinaryIO, *, check: bool = False) -> Iterator[BinaryIO]:
    """Stream-decompress an open zstd file with the installed ``zstd`` binary."""

    process = subprocess.Popen(
        ["zstd", "-dc"],
        stdin=handle,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        assert process.stdout is not None
        yield process.stdout
        if check and process.wait() != 0:
            raise OSError(f"zstd failed with exit code {process.returncode}")
    finally:
        if process.stdout:
            process.stdout.close()
        if process.poll() is None:
            process.terminate()
        process.wait()


def sha256_canonical(value: Any) -> str:
    """Return the hex SHA-256 digest of raw bytes or canonical JSON."""

    payload = value if isinstance(value, bytes) else canonical_json(value).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def parse_timestamp_ms(value: Any) -> Optional[int]:
    """Parse an epoch (seconds or milliseconds) or ISO-8601 value into UTC ms."""

    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
        if abs(number) < 100_000_000_000:
            number *= 1000
        return int(number)
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if _NUMERIC_RE.fullmatch(text):
        return parse_timestamp_ms(float(text))
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (TypeError, ValueError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    try:
        return int(parsed.astimezone(UTC).timestamp() * 1000)
    except (OverflowError, OSError, ValueError):
        return None


def iso_from_ms(value: Optional[int]) -> Optional[str]:
    if value is None:
        return None
    return datetime.fromtimestamp(value / 1000, tz=UTC).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def relative_locator(root: Path, path: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        try:
            return path.resolve().relative_to(root.resolve()).as_posix()
        except (OSError, ValueError):
            return path.name


def stat_matches(path: Path, entry: Mapping[str, Any]) -> bool:
    try:
        current = path.stat()
    except OSError:
        return False
    try:
        if int(entry.get("size")) != current.st_size:
            return False
        if int(entry.get("mtime_ns")) != current.st_mtime_ns:
            return False
        if entry.get("ctime_ns") is None or int(entry.get("ctime_ns")) != current.st_ctime_ns:
            return False
        if entry.get("inode") is not None and int(entry.get("inode")) != current.st_ino:
            return False
        return True
    except (TypeError, ValueError):
        return False


def stat_fields(path: Path) -> Dict[str, int]:
    current = path.stat()
    return {
        "size": current.st_size,
        "mtime_ns": current.st_mtime_ns,
        "ctime_ns": current.st_ctime_ns,
        "inode": current.st_ino,
    }


def _int_or_none(value: Any) -> Optional[int]:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def checkpoint_time_bounds(entry: Mapping[str, Any]) -> Tuple[Optional[int], Optional[int]]:
    min_ms = _int_or_none(entry.get("first_event_ms", entry.get("min_event_ms")))
    max_ms = _int_or_none(
        entry.get("max_ended_ms", entry.get("last_event_ms", entry.get("max_event_ms")))
    )
    if max_ms is None:
        max_ms = parse_timestamp_ms(entry.get("max_event_time", entry.get("last_event_time")))
    return min_ms, max_ms


def can_skip_unchanged_file(
    path: Path,
    entry: Mapping[str, Any],
    from_ms: int,
    to_ms: int,
    *,
    extra_match: Optional[Callable[[Mapping[str, Any]], bool]] = None,
) -> bool:
    """Return True when an unchanged file cannot overlap ``[from_ms, to_ms)``.

    A damaged file (``incomplete_tail`` or ``malformed``) is always re-read
    when it overlaps or may overlap the requested window, but an unchanged
    historical damaged file strictly outside the window (with a 24h mtime
    margin on the trailing side) is skipped so day-by-day rebuilds do not
    re-parse it hundreds of times.
    """

    if extra_match is not None and not extra_match(entry):
        return False
    if not stat_matches(path, entry):
        return False
    min_ms, max_ms = checkpoint_time_bounds(entry)
    outside_before = max_ms is not None and max_ms < from_ms
    outside_after = min_ms is not None and min_ms >= to_ms
    if not (outside_before or outside_after):
        return False
    if entry.get("incomplete_tail") or entry.get("malformed"):
        if outside_after:
            return True
        mtime_ns = _int_or_none(entry.get("mtime_ns"))
        if mtime_ns is None:
            return False
        return (mtime_ns // 1_000_000) < (from_ms - _DAMAGED_SKIP_MARGIN_MS)
    return True


def validate_scan_window(
    request: Any,
    source: str,
    *,
    message: Optional[str] = None,
) -> Tuple[Optional[Tuple[int, int]], Optional[AdapterResult]]:
    window = getattr(request, "window", None)
    from_ms = getattr(window, "from_ms", None)
    to_ms = getattr(window, "to_ms", None)
    if from_ms is None or to_ms is None:
        return None, AdapterResult(
            source=source,
            status="failed",
            error={
                "code": "invalid_window",
                "message": message or f"{source} scan requires a UTC TimeWindow with from_ms and to_ms",
            },
            stats={"files_examined": 0, "records_examined": 0, "slices": 0},
        )
    try:
        bounds = (int(from_ms), int(to_ms))
    except (TypeError, ValueError) as exc:
        return None, AdapterResult(
            source=source,
            status="failed",
            error={"code": "invalid_window", "message": str(exc)},
            stats={"files_examined": 0, "records_examined": 0, "slices": 0},
        )
    if bounds[0] >= bounds[1]:
        return None, AdapterResult(
            source=source,
            status="failed",
            error={"code": "invalid_window", "message": "from_ms must be less than to_ms"},
            stats={"files_examined": 0, "records_examined": 0, "slices": 0},
        )
    return bounds, None


def try_reuse_checkpoint(
    *,
    previous_checkpoint: Mapping[str, Any],
    source: str,
    adapter_version: str,
    cache_generation: str,
    expected_scope: Mapping[str, Any],
    file_paths: Mapping[str, Path],
    extra_match: Optional[Callable[[str, Mapping[str, Any]], bool]] = None,
    extra_stats: Optional[Mapping[str, Any]] = None,
) -> Optional[AdapterResult]:
    """Reuse an exact-scope checkpoint result when all tracked files are unchanged."""

    if not isinstance(previous_checkpoint, Mapping):
        return None
    if (
        previous_checkpoint.get("version") != 2
        or previous_checkpoint.get("source") != source
        or previous_checkpoint.get("adapter_version") != adapter_version
        or previous_checkpoint.get("cache_generation") != cache_generation
        or previous_checkpoint.get("cacheable") is not True
        or previous_checkpoint.get("scope") != expected_scope
    ):
        return None
    previous_files = previous_checkpoint.get("files")
    cached_result = previous_checkpoint.get("result")
    if not isinstance(previous_files, Mapping) or not isinstance(cached_result, Mapping):
        return None
    if set(previous_files) != set(file_paths):
        return None
    for key, path in file_paths.items():
        entry = previous_files.get(key)
        if not isinstance(entry, Mapping) or not stat_matches(path, entry):
            return None
        if extra_match is not None and not extra_match(key, entry):
            return None

    slice_ids = cached_result.get("slice_ids")
    omission_ids = cached_result.get("omission_ids", [])
    cached_warnings = cached_result.get("warnings", [])
    cached_status = cached_result.get("status")
    if (
        cached_status not in {"complete", "partial"}
        or not isinstance(slice_ids, list)
        or any(not isinstance(value, str) or not value.startswith("SLC-") for value in slice_ids)
        or not isinstance(omission_ids, list)
        or any(not isinstance(value, str) or not value.startswith("OMN-") for value in omission_ids)
        or not isinstance(cached_warnings, list)
    ):
        return None
    stats: Dict[str, Any] = {
        "files_examined": len(file_paths),
        "files_read": 0,
        "files_skipped": len(file_paths),
        "records_examined": 0,
        "slices": len(slice_ids),
        "reused_from_checkpoint": len(slice_ids),
    }
    if extra_stats:
        stats.update(extra_stats)
    return AdapterResult(
        source=source,
        status=str(cached_status),
        reused_slice_ids=tuple(slice_ids),
        reused_omission_ids=tuple(omission_ids),
        checkpoint=previous_checkpoint,
        warnings=tuple(cached_warnings),
        stats=stats,
    )


def checkpoint_payload(
    *,
    source: str,
    adapter_version: str,
    cache_generation: str,
    files: Mapping[str, Mapping[str, Any]],
    scope: Mapping[str, Any],
    status: str,
    slices: Sequence[Any],
    omissions: Sequence[Any],
    warnings: Iterable[Any],
    cacheable: bool,
) -> Dict[str, Any]:
    slice_ids = []
    for item in slices:
        sid = getattr(item, "slice_id", None) if not isinstance(item, Mapping) else item.get("slice_id")
        if sid:
            slice_ids.append(str(sid))
    omission_ids = []
    for item in omissions:
        oid = getattr(item, "omission_id", None) if not isinstance(item, Mapping) else item.get("omission_id")
        if oid:
            omission_ids.append(str(oid))
    return {
        "version": 2,
        "source": source,
        "adapter_version": adapter_version,
        "cache_generation": cache_generation,
        "files": dict(files),
        "cacheable": bool(cacheable),
        "scope": dict(scope),
        "result": {
            "status": status,
            "slice_ids": slice_ids,
            "omission_ids": omission_ids,
            "warnings": list(dict.fromkeys(warnings)),
        },
    }


@dataclass
class JsonlScanResult:
    records: List[Dict[str, Any]]
    complete_offset: int
    last_hash: Optional[str]
    min_timestamp_ms: Optional[int]
    max_timestamp_ms: Optional[int]
    incomplete_tail: bool
    malformed: bool
    tail_offset: Optional[int]


def read_jsonl_records(
    path: Path,
    locator: str,
    *,
    timestamp_fn: Callable[[Mapping[str, Any]], Optional[int]] = lambda item: parse_timestamp_ms(item.get("timestamp")),
    allow_zstd: bool = False,
    slim_record: Optional[Callable[[Mapping[str, Any]], Mapping[str, Any]]] = None,
    evidence_filter: Optional[Callable[[Mapping[str, Any]], bool]] = None,
    fast_skip_line: Optional[Callable[[bytes], Optional[Mapping[str, Any]]]] = None,
) -> JsonlScanResult:
    """Stream-read a JSONL (or zstd-compressed JSONL) file with exact byte offsets."""

    records: List[Dict[str, Any]] = []
    complete_offset = 0
    last_raw: Optional[bytes] = None
    last_hash: Optional[str] = None
    min_ts: Optional[int] = None
    max_ts: Optional[int] = None
    incomplete_tail = False
    malformed = False
    tail_offset: Optional[int] = None
    use_zstd = allow_zstd and is_zstd_name(path.name)

    with path.open("rb") as source, (
        zstd_stream(source, check=True) if use_zstd else contextlib.nullcontext(source)
    ) as handle:
        offset = 0
        while True:
            raw_line = handle.readline()
            if not raw_line:
                break
            start = offset
            offset += len(raw_line)
            stripped = raw_line.strip()
            if not stripped:
                complete_offset = offset
                continue
            if fast_skip_line is not None and raw_line.endswith(b"\n") and stripped.endswith(b"}"):
                fast = fast_skip_line(stripped)
                if fast is not None:
                    ts = timestamp_fn(fast)
                    if ts is not None:
                        min_ts = ts if min_ts is None else min(min_ts, ts)
                        max_ts = ts if max_ts is None else max(max_ts, ts)
                    records.append(dict(fast))
                    complete_offset = offset
                    if len(raw_line) > 1_048_576:
                        last_hash = hashlib.sha256(raw_line).hexdigest()
                        last_raw = None
                    else:
                        last_raw = raw_line
                        last_hash = None
                    continue
            try:
                decoded = json.loads(stripped.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                if handle.peek(1) == b"":
                    incomplete_tail = True
                    tail_offset = start
                else:
                    malformed = True
                continue
            if not isinstance(decoded, Mapping):
                malformed = True
                complete_offset = offset
                continue
            ts = timestamp_fn(decoded)
            if ts is not None:
                min_ts = ts if min_ts is None else min(min_ts, ts)
                max_ts = ts if max_ts is None else max(max_ts, ts)
            include_evidence = evidence_filter is None or evidence_filter(decoded)
            kept = slim_record(decoded) if slim_record is not None else decoded
            entry = dict(kept)
            if include_evidence:
                entry["_evidence_record"] = record_locator(locator, raw_line, start)
            records.append(entry)
            complete_offset = offset
            if len(raw_line) > 1_048_576:
                last_hash = hashlib.sha256(raw_line).hexdigest()
                last_raw = None
            else:
                last_raw = raw_line
                last_hash = None

    if last_raw is not None:
        last_hash = hashlib.sha256(last_raw).hexdigest()
    return JsonlScanResult(
        records=records,
        complete_offset=complete_offset,
        last_hash=last_hash,
        min_timestamp_ms=min_ts,
        max_timestamp_ms=max_ts,
        incomplete_tail=incomplete_tail,
        malformed=malformed,
        tail_offset=tail_offset,
    )


def bound_block_text(text: str, limit: int = MAX_BLOCK_TEXT) -> Tuple[str, int]:
    """Keep head and tail when text exceeds ``limit`` so trailing requests survive."""

    if len(text) <= limit:
        return text, 0
    dropped = len(text) - limit
    marker = f"\n…[truncated {dropped} chars]…\n"
    budget = max(0, limit - len(marker))
    head = (budget * 6) // 10
    tail = budget - head
    return (text[:head] + marker + (text[-tail:] if tail else ""))[:limit], dropped
