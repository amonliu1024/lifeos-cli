"""The complete conversation record of one natural day, page by page.

``index`` and ``pack`` answer "what happened" within a budget, so they rank
and sample.  This view answers "what was said", so it does neither: every
slice that touches the day is one turn here, or is counted in
``approval_reviews``.  Each turn is reduced to five things -- what the person
said, what they chose, how the agent finally answered, what was done, and
when -- by rules that depend only on that turn.  A budget therefore moves the
page break and nothing else, and joining the pages gives the unpaged record.

What a turn shortens it says so: ``text_chars`` is the stored length and
``slice_id`` is where ``sessions show`` reads the rest.
"""

from __future__ import annotations

import hashlib
from datetime import date, datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple
from zoneinfo import ZoneInfo

from .core import TimeWindow
from .projects import ProjectMap
from .semantics import (
    BRANCH_LEFT_FLAG,
    INTERRUPTED_FLAG,
    action_labels,
    is_allow_approval_verdict,
    is_approval_verdict,
    is_injected_text,
    is_program_thread,
    readable_blocks,
)

LOCAL_TIMEZONE = ZoneInfo("Asia/Shanghai")


def _epoch_ms(value: str) -> int:
    text = value[:-1] + "+00:00" if value.endswith("Z") else value
    return int(datetime.fromisoformat(text).astimezone(timezone.utc).timestamp() * 1000)


def _local_iso(value: Any) -> Any:
    text = str(value)
    try:
        parsed = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
    except (TypeError, ValueError):
        return value
    return parsed.astimezone(LOCAL_TIMEZONE).isoformat(timespec="seconds")


def _is_mechanism_delegation(value: Mapping[str, Any]) -> bool:
    return (
        is_injected_text(value.get("task"))
        and (is_approval_verdict(value.get("result")) or not str(value.get("result") or "").strip())
    )


def _load_slices(
    store: Any,
    window: TimeWindow,
) -> Tuple[List[Mapping[str, Any]], Dict[str, int], Dict[str, int]]:
    if hasattr(store, "query_slices"):
        slices = store.query_slices(window)
    else:
        metadata = store.list_slices({"from_ms": window.from_ms, "to_ms": window.to_ms})
        slices = [store.show(item["slice_id"], item.get("revision")) for item in metadata]
    source_counts: Dict[str, int] = {}
    coverage_counts = {"complete": 0, "partial": 0, "truncated": 0}
    for item in slices:
        source = str(item.get("source") or "unknown")
        source_counts[source] = source_counts.get(source, 0) + 1
        completeness = str(item.get("content_completeness") or "partial")
        coverage_counts[completeness if completeness in coverage_counts else "partial"] += 1
    return slices, coverage_counts, source_counts


# Characters of rendered text.  Agent shells commonly cut a command's output
# at about 30,000 characters, and a cut page is a silent omission.
DEFAULT_MAX_CHARS = 24_000
MIN_MAX_CHARS = 2_000
# A long message is a paste with a request around it, and the request is as
# often after the paste as before it.
MESSAGE_HEAD = 1_200
MESSAGE_TAIL = 300
REPLY_CHARS = 600
LINE_CHARS = 200
MAX_LISTED = 10
MAX_OTHER_TARGETS = 5
_STATUS_KEYS = {"failed": "failed", "unknown": "unknown", "pending": "unknown"}


def _excerpt(text: str, head: int, tail: int = 0) -> Dict[str, Any]:
    if len(text) <= head + tail:
        return {"text": text, "text_chars": len(text), "truncated": False}
    dropped = len(text) - head - tail
    kept = f"{text[:head]}…〔略 {dropped} 字〕…{text[-tail:] if tail else ''}"
    return {"text": kept, "text_chars": len(text), "truncated": True}


def _line(value: Any, limit: int = LINE_CHARS) -> str:
    text = " ".join(str(value or "").split())
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _failure(value: Any) -> str:
    """``<command>: failed: <reason>`` as what ran and why, not how it was typed."""

    command, separator, reason = " ".join(str(value or "").split()).partition(": failed: ")
    if not separator:
        return _line(command)
    labels, _ = action_labels(f"{command}: failed")
    return f"{'、'.join(labels) or _line(command, 60)}：{_line(reason, 120)}"


def _listed(lines: Iterable[str]) -> Tuple[List[str], int]:
    unique = list(dict.fromkeys(line for line in lines if line))
    return unique[:MAX_LISTED], max(0, len(unique) - MAX_LISTED)


def _is_approval_delegation(value: Mapping[str, Any]) -> bool:
    return is_allow_approval_verdict(value.get("result")) or _is_mechanism_delegation(value)


def _relative(path: str, workspace: Any) -> str:
    root = str(workspace or "").rstrip("/")
    return path[len(root) + 1:] if root and path.startswith(root + "/") else path


def _message(block: Mapping[str, Any], program_thread: bool) -> Dict[str, Any]:
    text = str(block["text"]).strip()
    own = block.get("origin") == "user" and not program_thread
    return {
        "by": "self" if own else "program",
        "at": _local_iso(block.get("at")),
        **(_excerpt(text, MESSAGE_HEAD, MESSAGE_TAIL) if own else _excerpt(text, REPLY_CHARS)),
        "source_ref": next(iter(block.get("source_refs") or []), None),
    }


def _actions(item: Mapping[str, Any]) -> Dict[str, Any]:
    evidence = item.get("execution_evidence") or {}
    workspace = item.get("workspace")
    commands: Dict[str, Dict[str, int]] = {}
    read_only = 0
    for value in evidence.get("tool_calls") or []:
        labels, status = action_labels(value)
        read_only += not labels
        for label in labels:
            entry = commands.setdefault(label, {"calls": 0, "failed": 0, "unknown": 0})
            entry["calls"] += 1
            if status in _STATUS_KEYS:
                entry[_STATUS_KEYS[status]] += 1
    verifications, more_verifications = _listed(map(_line, evidence.get("verifications") or []))
    failures, more_failures = _listed(map(_failure, evidence.get("failures") or []))
    others = [_relative(str(value), workspace) for value in evidence.get("other_targets") or []]
    delegations = [value for value in item.get("delegations") or [] if isinstance(value, Mapping)]
    real = [value for value in delegations if not _is_approval_delegation(value)]
    return {
        "changed_targets": [_relative(str(value), workspace) for value in evidence.get("changed_targets") or []],
        "commands": [{"label": label, **counts} for label, counts in commands.items()],
        "read_only_calls": read_only,
        "verifications": verifications,
        "failures": failures,
        "other_targets": others[:MAX_OTHER_TARGETS],
        "delegations": [
            {
                "agent": _line(value.get("agent_path") or value.get("agent_id")),
                "status": _line(value.get("status")),
                "task": _line(value.get("task")),
                "result": _excerpt(str(value.get("result") or "").strip(), REPLY_CHARS)["text"],
            }
            for value in real
        ],
        "omitted": {
            "verifications": more_verifications,
            "failures": more_failures,
            "other_targets": max(0, len(others) - MAX_OTHER_TARGETS),
            "approval_reviews": len(delegations) - len(real),
            "at_scan": int(evidence.get("omitted_count") or 0),
        },
    }


def _turn(item: Mapping[str, Any], project_map: ProjectMap) -> Dict[str, Any]:
    conversation = item.get("conversation") or {}
    resolution = project_map.resolve(item.get("workspace"))
    program_thread = is_program_thread(item)
    blocks = readable_blocks(item)
    asked = [block for block in blocks if block.get("author_role") == "self"]
    replies = [block for block in blocks if block.get("author_role") != "self"]
    reply = None
    if replies:
        reply = {
            "at": _local_iso(replies[-1].get("at")),
            **_excerpt(str(replies[-1]["text"]).strip(), REPLY_CHARS),
            "source_ref": next(iter(replies[-1].get("source_refs") or []), None),
        }
    return {
        "slice_id": item["slice_id"],
        "revision": item["revision"],
        "source": item["source"],
        "conversation_id": conversation.get("id"),
        "conversation_title": conversation.get("title"),
        "project_key": resolution.project_key,
        "project_kind": resolution.kind,
        "workspace": item.get("workspace"),
        "program_thread": program_thread,
        "started_at": _local_iso(item["started_at"]),
        "ended_at": _local_iso(item["ended_at"]),
        "duration_seconds": (_epoch_ms(str(item["ended_at"])) - _epoch_ms(str(item["started_at"]))) // 1000,
        "messages": [_message(block, program_thread) for block in asked],
        "interrupts": _listed(map(_line, (item.get("execution_evidence") or {}).get("user_interrupts") or []))[0],
        "reply": reply,
        "actions": _actions(item),
        "turn_completion": item.get("turn_completion"),
        "interrupted": INTERRUPTED_FLAG in (item.get("quality_flags") or [])
        or item.get("turn_completion") == "interrupted_with_result",
        "branch_left": BRANCH_LEFT_FLAG in (item.get("quality_flags") or []),
        "content_completeness": item.get("content_completeness"),
    }


def _is_approval_review(item: Mapping[str, Any]) -> bool:
    """An automatic reviewer's thread that let an action through and did nothing else."""

    if not is_program_thread(item) or (item.get("execution_evidence") or {}).get("changed_targets"):
        return False
    replies = [block for block in readable_blocks(item) if block.get("author_role") != "self"]
    return bool(replies) and is_allow_approval_verdict(replies[-1].get("text"))


def _ordered(slices: Sequence[Mapping[str, Any]]) -> List[Mapping[str, Any]]:
    """Conversations by when they first speak, turns by time inside each."""

    def conversation(item: Mapping[str, Any]) -> Tuple[str, str]:
        return str(item.get("source")), str((item.get("conversation") or {}).get("id"))

    opened: Dict[Tuple[str, str], int] = {}
    for item in slices:
        key, started = conversation(item), _epoch_ms(str(item["started_at"]))
        opened[key] = min(opened.get(key, started), started)
    return sorted(slices, key=lambda item: (
        opened[conversation(item)], conversation(item), _epoch_ms(str(item["started_at"])), str(item["slice_id"]),
    ))


def build_transcript(
    store: Any,
    day: date,
    *,
    offset: int = 0,
    max_chars: Optional[int] = DEFAULT_MAX_CHARS,
    project_map: Optional[ProjectMap] = None,
) -> Dict[str, Any]:
    """Return one page of the day's turns; ``max_chars=None`` returns them all."""

    if offset < 0:
        raise ValueError("offset must not be negative")
    if max_chars is not None and max_chars < MIN_MAX_CHARS:
        raise ValueError(f"max_chars must be at least {MIN_MAX_CHARS}")
    opens = datetime(day.year, day.month, day.day, tzinfo=LOCAL_TIMEZONE)
    window = TimeWindow.from_values(opens.isoformat(), (opens + timedelta(days=1)).isoformat())
    slices, coverage, source_counts = _load_slices(store, window)
    resolved_map = project_map if project_map is not None else ProjectMap.default()
    reviews = [item for item in slices if _is_approval_review(item)]
    turns = [
        _turn(item, resolved_map)
        for item in _ordered([item for item in slices if not _is_approval_review(item)])
    ]
    if offset and offset >= len(turns):
        raise ValueError(f"offset {offset} is past the last turn ({len(turns)} turns)")

    end, used = offset, 0
    while end < len(turns):
        size = len(_render_turn(day, turns[end], turns[end - 1] if end > offset else None))
        if max_chars is not None and end > offset and used + size > max_chars:
            break
        used += size
        end += 1
    evidence = "\n".join(sorted(f"{item['slice_id']} {item['revision']}" for item in slices))
    return {
        "schema_version": 1,
        "view": "transcript",
        "day": day.isoformat(),
        "window": window.to_dict(),
        # Pages belong together only while this stays the same: a scan between
        # two pages can add turns and shift every offset after them.
        "transcript_id": "TRN-" + hashlib.sha256(evidence.encode("utf-8")).hexdigest(),
        "slice_total": len(slices),
        "source_slice_counts": source_counts,
        "coverage_summary": coverage,
        "approval_reviews": len(reviews),
        "conversation_total": len({(turn["source"], turn["conversation_id"]) for turn in turns}),
        "turn_total": len(turns),
        "offset": offset,
        "next_offset": end if end < len(turns) else None,
        "turns": turns[offset:end],
    }


# -- text -------------------------------------------------------------------


def _clock(value: Any, day: date) -> str:
    text = str(value or "")
    return text[11:16] if text[:10] == day.isoformat() else f"{text[5:10]} {text[11:16]}"


def _duration(seconds: int) -> str:
    if seconds < 60:
        return f"{seconds} 秒"
    minutes = round(seconds / 60)
    return f"{minutes} 分钟" if minutes < 120 else f"{minutes // 60} 小时 {minutes % 60} 分钟"


def _shortened(value: Mapping[str, Any]) -> str:
    return f"〔全文 {value['text_chars']} 字〕" if value["truncated"] else ""


def _render_turn(day: date, turn: Mapping[str, Any], previous: Optional[Mapping[str, Any]]) -> str:
    lines: List[str] = []
    place = ("source", "conversation_id", "project_key", "workspace")
    if previous is None or any(turn[key] != previous[key] for key in place):
        title = turn["conversation_title"] or turn["conversation_id"]
        lines += [
            f"## [{turn['source']}] {turn['project_key'] if turn['project_kind'] == 'project' else '未归项目'} · {title}",
            f"工作区 {turn['workspace'] or '未知'}" + (" · 由程序发起，非本人会话" if turn["program_thread"] else ""),
            "",
        ]
    flags = []
    if turn["turn_completion"] != "completed":
        flags.append("被中断" if turn["interrupted"] else "未完成")
    if turn["branch_left"]:
        flags.append("本人后来跳回更早处另起")
    if turn["content_completeness"] != "complete":
        flags.append(f"内容 {turn['content_completeness']}")
    # The id is long and only needed to fetch what this turn left out.
    if any(part["truncated"] for part in (*turn["messages"], *filter(None, [turn["reply"]]))):
        flags.append(f"有截断，全文 {turn['slice_id']}")
    lines.append(" · ".join([
        f"### {_clock(turn['started_at'], day)}", _duration(turn["duration_seconds"]), *flags,
    ]))
    for message in turn["messages"]:
        who = "本人" if message["by"] == "self" else "程序代发"
        lines.append(f"{who} {_clock(message['at'], day)}：{message['text']}{_shortened(message)}")
    if turn["interrupts"]:
        lines.append(f"本人中断：{'；'.join(turn['interrupts'])}")
    if turn["reply"]:
        lines.append(f"答复：{turn['reply']['text']}{_shortened(turn['reply'])}")

    actions = turn["actions"]
    omitted = actions["omitted"]
    more = lambda count: f" 等，另 {count} 项" if count else ""
    if actions["changed_targets"]:
        lines.append(f"改动：{'、'.join(actions['changed_targets'])}")
    ran = []
    for command in actions["commands"]:
        notes = [f"{name} {command[key]}" for key, name in (("failed", "失败"), ("unknown", "结果未知")) if command[key]]
        ran.append(
            command["label"] + (f" ×{command['calls']}" if command["calls"] > 1 else "")
            + (f"（{'，'.join(notes)}）" if notes else "")
        )
    if actions["read_only_calls"]:
        ran.append(f"只读查看 ×{actions['read_only_calls']}")
    if ran:
        lines.append(f"执行：{'、'.join(ran)}")
    if actions["verifications"]:
        lines.append(f"验证：{'；'.join(actions['verifications'])}{more(omitted['verifications'])}")
    if actions["failures"]:
        lines.append(f"失败：{'；'.join(actions['failures'])}{more(omitted['failures'])}")
    if actions["other_targets"]:
        lines.append(f"涉及：{'、'.join(actions['other_targets'])}{more(omitted['other_targets'])}")
    for value in actions["delegations"]:
        lines.append(f"委派 {value['agent']}（{value['status']}）：{value['task']} → {value['result']}")
    if omitted["approval_reviews"]:
        lines.append(f"自动审批复核 ×{omitted['approval_reviews']}")
    if omitted["at_scan"]:
        lines.append(f"扫描时未收录的动作 ×{omitted['at_scan']}")
    return "\n".join(lines) + "\n\n"


def render_transcript(page: Mapping[str, Any]) -> str:
    """Render one page as text; the page break is computed from this rendering."""

    day = date.fromisoformat(page["day"])
    turns = page["turns"]
    head = (
        f"# {page['day']} 对话稿 · {page['conversation_total']} 个会话 {page['turn_total']} 轮"
        f" · 本页第 {page['offset'] + 1}–{page['offset'] + len(turns)} 轮\n"
        if turns else f"# {page['day']} 对话稿 · 会话库里没有这一天的会话；先确认当天已经 sessions scan\n"
    )
    notes = []
    if page["approval_reviews"]:
        notes.append(f"另有 {page['approval_reviews']} 轮自动审批放行，只计数")
    body = "".join(
        _render_turn(day, turn, turns[index - 1] if index else None) for index, turn in enumerate(turns)
    )
    foot = f"[未完，下一页 --offset {page['next_offset']}]\n" if page["next_offset"] is not None else "[完]\n"
    return head + "".join(f"{note}。\n" for note in notes) + "\n" + body + (foot if turns else "")


__all__ = ["DEFAULT_MAX_CHARS", "MIN_MAX_CHARS", "build_transcript", "render_transcript"]
