"""Pair tool results and interpret explicit transport evidence, never prose claims."""

from __future__ import annotations

import json
import re
from typing import Any, Mapping, Sequence


def call_id(payload: Mapping[str, Any]) -> str:
    return str(next((payload[key] for key in ("call_id", "tool_use_id", "toolCallId")
                     if payload.get(key)), ""))


def is_result(payload: Mapping[str, Any]) -> bool:
    kind = str(payload.get("type") or "").lower()
    return kind.endswith(("_output", "_end", "_result", "_response")) or kind in {
        "tool_result", "toolresult",
    }


def is_text_block(value: Mapping[str, Any]) -> bool:
    """A text content block; any other shape of ``type`` is not one."""
    kind = value.get("type")
    return isinstance(kind, str) and kind in {"text", "output_text"}


_TRANSPORT_KEYS = frozenset({
    "status", "state", "outcome", "exit_code", "exitCode", "returncode",
    "interrupted", "cancelled", "is_error", "isError", "success", "session_id",
})
_EXIT_LINE_RE = re.compile(r"(?m)^(?:Process exited with code |Exit code:?\s*)(-?\d+)\s*$")
_CODEX_OUTPUT_MARKER_RE = re.compile(r"(?m)^Output:\s*\n")
_BANNER_HEAD_RE = re.compile(
    r"^(?:=+\s*test session starts\s*=+|Chunk ID:|Wall time:|Process exited with code |Original token count:)",
    re.IGNORECASE,
)


def result_status(payload: Mapping[str, Any], *, returned: bool = False) -> str:
    """A call alone is pending; output alone is not proof a shell exited."""
    values: list[Mapping[str, Any]] = []
    texts: list[str] = []
    # Track JSON decode depth so transport envelopes (e.g. a JSON string in
    # ``output`` or a text block) are unpacked once, while arbitrary JSON
    # printed to stdout inside an already-decoded envelope is never treated as
    # transport status.
    pending: list[tuple[Any, int]] = [(payload, 0)]
    while pending:
        value, json_depth = pending.pop()
        if isinstance(value, str):
            if json_depth == 0:
                texts.append(value)
                stripped = value.strip()
                if stripped.startswith("{") and stripped.endswith("}"):
                    try:
                        decoded = json.loads(stripped)
                    except (ValueError, TypeError):
                        continue
                    if isinstance(decoded, Mapping) and (set(decoded) & _TRANSPORT_KEYS):
                        pending.append((decoded, 1))
        elif isinstance(value, list):
            pending.extend(
                (block, json_depth)
                for block in value
                if isinstance(block, Mapping) and is_text_block(block)
            )
        elif isinstance(value, Mapping):
            values.append(value)
            for key in ("output", "content", "result", "details"):
                if key in value:
                    child = value[key]
                    # Once inside a decoded JSON envelope, do not JSON-decode
                    # inner output strings (which hold command stdout/data).
                    if json_depth > 0 and isinstance(child, str):
                        continue
                    pending.append((child, json_depth))
            if is_text_block(value):
                pending.append((value.get("text"), json_depth))

    statuses = {
        str(v.get(k) or "").lower()
        for v in values
        for k in ("status", "state", "outcome")
    }
    if payload.get("type") == "error":
        statuses.add("error")
    structured_codes = [
        v[k]
        for v in values
        for k in ("exit_code", "exitCode", "returncode")
        if v.get(k) is not None and not isinstance(v.get(k), bool)
    ]
    codes = list(structured_codes)
    # Only scan native shell envelope lines when no structured exit code was
    # already reported by the transport envelope, so stdout text cannot spoof
    # an exit code.
    if not structured_codes:
        for text in texts:
            codes.extend(int(match.group(1)) for match in _EXIT_LINE_RE.finditer(text))

    if (
        any(v.get("interrupted") is True or v.get("cancelled") is True for v in values)
        or statuses & {"interrupted", "cancelled", "aborted"}
    ):
        return "interrupted"
    if (
        any(v.get("is_error") is True or v.get("isError") is True or v.get("success") is False for v in values)
        or any(str(code) != "0" for code in codes)
        or statuses & {"failed", "failure", "error", "errored", "rejected", "timeout", "timed_out"}
    ):
        return "failed"
    # An explicit zero exit code or explicit success proves the command exited,
    # even if the payload also carries a session_id field.
    if codes or any(v.get("success") is True for v in values):
        return "passed"
    if statuses & {"running", "pending", "in_progress"} or any(v.get("session_id") is not None for v in values):
        return "pending"
    if statuses & {"success", "succeeded", "complete", "completed", "ok"}:
        return "passed"
    # Claude/Pi result envelopes explicitly carry this native boolean.
    if returned and any(v.get("is_error") is False or v.get("isError") is False for v in values):
        return "passed"
    return "unknown" if returned else "pending"


def paired_status(payload: Mapping[str, Any], results: Sequence[Mapping[str, Any]]) -> str:
    if not results:
        return result_status(payload, returned=is_result(payload))
    states = [result_status(result, returned=True) for result in results]
    # Multiple representations of a result must never hide an explicit failure.
    for state in ("failed", "interrupted", "passed", "pending", "unknown"):
        if state in states:
            return state
    return "unknown"


_ERROR_LINE_RE = re.compile(
    r"(?:^|\b)(?:[A-Za-z0-9_]+(?:Error|Exception)|FAILED|FAIL|fatal|panic|error)\s*[:!]|^E\s+",
    re.IGNORECASE,
)


def _extract_failure_excerpt(raw: str, limit: int = 160) -> str:
    text = raw.strip()
    marker = _CODEX_OUTPUT_MARKER_RE.search(text)
    if marker:
        body = text[marker.end():].strip()
        if body:
            text = body
    lines = [line.strip() for line in text.splitlines() if line.strip()]
    if not lines:
        return ""
    flat = " ".join(lines)
    if len(flat) <= limit:
        return flat
    # For long compiler/test outputs whose head is a banner or progress noise
    # while the actual error summary sits at the tail, prefer the tail.
    if _BANNER_HEAD_RE.match(lines[0]) or (
        not _ERROR_LINE_RE.search(lines[0])
        and any(_ERROR_LINE_RE.search(line) for line in lines[-5:])
    ):
        tail = " ".join(lines[-3:])
        if len(tail) > limit:
            return "…" + tail[-(limit - 1):]
        return tail
    return flat[:limit]


def failure_text(payload: Mapping[str, Any]) -> str:
    for key in ("error", "failure", "reason", "message", "output", "content"):
        value = payload.get(key)
        if not value or isinstance(value, bool):
            continue
        if isinstance(value, list):
            parts = [
                str(block.get("text") or "").strip()
                for block in value
                if isinstance(block, Mapping) and is_text_block(block) and block.get("text")
            ]
            text = "\n".join(parts) if parts else json.dumps(value, ensure_ascii=False)
        elif isinstance(value, str):
            text = value
        else:
            text = json.dumps(value, ensure_ascii=False)
        excerpt = _extract_failure_excerpt(text)
        if excerpt:
            return excerpt
    return "tool returned failure"
