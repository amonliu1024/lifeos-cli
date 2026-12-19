"""Source-bound, hash-checked reads of records retained by session adapters."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import stat
import subprocess
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Mapping, Sequence, Union

from .core import SessionError


MAX_RECORD_BYTES = 32 * 1024 * 1024
MAX_PAGE_CHARS = 32_000


def record_locator(locator: str, raw: bytes, offset: int) -> dict[str, Any]:
    return {"locator": locator, "offset": offset, "length": len(raw),
            "sha256": hashlib.sha256(raw).hexdigest()}


def is_zstd_name(name: str) -> bool:
    return name.endswith((".zst", ".zstd"))


def zstd_available() -> bool:
    return shutil.which("zstd") is not None


@contextlib.contextmanager
def zstd_stream(handle: BinaryIO, *, check: bool = False) -> Iterator[BinaryIO]:
    """Stream-decompress an open zstd file with the installed ``zstd`` binary.

    The decompressed bytes are never materialized as a whole, so offsets into
    them address the same records as the original uncompressed JSONL.  With
    ``check`` the caller reads to the end and a failed decompression raises
    instead of passing for a short file.
    """

    process = subprocess.Popen(["zstd", "-dc"], stdin=handle, stdout=subprocess.PIPE,
                               stderr=subprocess.DEVNULL)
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


def _read_from_root(
    root: Path,
    relative: Path,
    entry: Mapping[str, Any],
    item: Mapping[str, Any],
    ref: str,
    *,
    offset: int,
    limit: int,
) -> dict[str, Any]:
    root = root.resolve(strict=True)
    path = (root / relative).resolve(strict=True)
    path.relative_to(root)
    start, length = entry["offset"], entry["length"]
    if type(start) is not int or type(length) is not int or start < 0 or not 0 < length <= MAX_RECORD_BYTES:
        raise ValueError("invalid record range")
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as handle:
        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode):
            raise ValueError("source is not a regular file")
        if is_zstd_name(path.name):
            # Stream only as far as this bounded record, never materialize the file.
            with zstd_stream(handle) as stream:
                remaining = start
                while remaining:
                    chunk = stream.read(min(remaining, 64 * 1024))
                    if not chunk:
                        raise ValueError("source ended before reference")
                    remaining -= len(chunk)
                raw = stream.read(length)
        else:
            handle.seek(start)
            raw = handle.read(length)
    if len(raw) != length or hashlib.sha256(raw).hexdigest() != entry.get("sha256"):
        raise SessionError("evidence source changed since scan; rescan before using it")
    value = json.loads(raw)
    text = json.dumps(value, ensure_ascii=False, indent=2)
    end = min(len(text), offset + limit)
    return {"slice_id": item["slice_id"], "revision": item.get("revision"), "ref": ref,
            "source_verified": True, "offset": offset, "total_chars": len(text),
            "truncated": end < len(text), "next_offset": end if end < len(text) else None,
            "text": text[offset:end]}


def read_evidence(
    item: Mapping[str, Any], ref: str, root: Union[Path, Sequence[Path]], *, offset: int = 0, limit: int = 8_000,
) -> dict[str, Any]:
    if offset < 0 or not 1 <= limit <= MAX_PAGE_CHARS:
        raise SessionError(f"invalid evidence page: offset >= 0, limit 1..{MAX_PAGE_CHARS}")
    entries = (item.get("source_meta") or {}).get("evidence_records") or []
    matches = [entry for entry in entries if isinstance(entry, Mapping) and entry.get("ref") == ref]
    if len(matches) != 1:
        raise SessionError("evidence reference unavailable or ambiguous; rescan this source window")
    entry = matches[0]
    relative = Path(str(entry.get("locator") or ""))
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise SessionError("invalid evidence source path")
    if item.get("source") == "codex" and relative.parts[0] not in {"sessions", "archived_sessions"}:
        raise SessionError("evidence path is outside Codex session directories")
    if not (relative.name.endswith(".jsonl") or relative.name == "session.jsonl.zstd"):
        raise SessionError("unsupported evidence source file")
    candidates = [Path(root)] if isinstance(root, (str, os.PathLike)) else [Path(candidate) for candidate in root]
    if not candidates:
        raise SessionError("evidence source unavailable: no candidate root")
    # Codex compresses a finished rollout in place and may later archive it
    # from ``sessions/...`` into ``archived_sessions/<name>[.zst]``.  The
    # decompressed bytes, so the saved offset and hash, stay unchanged.
    alternates = [relative]
    if item.get("source") == "codex" and relative.name.endswith(".jsonl"):
        alternates.append(relative.with_name(relative.name + ".zst"))
        if relative.parts[0] == "sessions":
            archived = Path("archived_sessions") / relative.name
            alternates.append(archived)
            alternates.append(archived.with_name(archived.name + ".zst"))
    last_unavailable: Exception | None = None
    saw_changed = False
    missing = 0
    for candidate in candidates:
        try:
            for index, alternate in enumerate(alternates):
                try:
                    return _read_from_root(candidate, alternate, entry, item, ref, offset=offset, limit=limit)
                except FileNotFoundError:
                    if index == len(alternates) - 1:
                        raise
        except SessionError as exc:
            if "changed since scan" in str(exc):
                saw_changed = True
                continue
            raise
        except FileNotFoundError as exc:
            missing += 1
            last_unavailable = exc
        except (OSError, ValueError, KeyError, TypeError) as exc:
            last_unavailable = exc
    if saw_changed:
        raise SessionError("evidence source changed since scan; rescan before using it")
    if missing == len(candidates):
        # Sources rotate (Claude Code deletes old transcripts); the stored
        # slice is then the only remaining copy and no rescan can help.
        raise SessionError(
            "evidence source rotated: the source file no longer exists; only the stored slice content remains"
        ) from last_unavailable
    raise SessionError(f"evidence source unavailable: {last_unavailable}") from last_unavailable
