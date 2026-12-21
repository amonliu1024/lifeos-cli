"""Pure current-schema ledger and audit-event validation.

This module deliberately has no Runtime or command dependencies.  Callers
provide the complete current snapshot and event history; validation returns an
ordered list of errors.
"""

import re
from datetime import date

from .config import (
    CURRENT_TOP_LEVEL_FIELDS,
    ENTRY_ID_PREFIXES,
    ENTRY_KINDS,
    ENTRY_STATUSES,
    NOTE_REQUIRED,
    REF_ALLOWED,
    REF_REQUIRED,
    SCHEDULE_REASON_CODES,
    entry_field_order,
)
from .model import schedule_change


def valid_date_field(item_id, field, value, errors):
    if value is None:
        return
    try:
        date.fromisoformat(value)
    except (TypeError, ValueError):
        errors.append(f"{item_id} {field} 日期非法：{value}")


def _text(value):
    return isinstance(value, str) and bool(value.strip())


def current_data_errors(entries_data, events, *, legacy_task_status=False):
    errors = []
    if not isinstance(entries_data, dict):
        return ["entries.json 必须为对象"]
    unknown = sorted(set(entries_data) - CURRENT_TOP_LEVEL_FIELDS["entries.json"])
    if unknown:
        errors.append(f"entries.json 包含非当前字段：{', '.join(unknown)}")
    if not isinstance(entries_data.get("entries"), list):
        errors.append("entries.json entries 缺少数组")
    if errors:
        return errors

    entries = entries_data["entries"]

    entry_ids = []
    for entry in entries:
        if not isinstance(entry, dict):
            errors.append("entries 必须为对象数组")
            continue
        entry_ids.append(entry.get("id"))
    if any(value is None for value in entry_ids):
        errors.append("entries 存在空 ID")
    if len(entry_ids) != len(set(entry_ids)):
        errors.append("entries ID 重复")
    if errors:
        return errors

    entries_by_id = {item.get("id"): item for item in entries}
    if not legacy_task_status and any(
        entry.get("kind") == "task" and "month" in entry for entry in entries
    ):
        errors.append("待办还有旧的月份字段，请先运行 lab lifeos work migrate-task-status --source <来源>")
        return errors

    for entry in entries:
        item_id = entry.get("id")
        kind = entry.get("kind")
        if kind not in ENTRY_KINDS:
            errors.append(f"{item_id} 类型非法：{kind}")
            continue
        expected_fields = set(entry_field_order(kind))
        legacy_task = legacy_task_status and kind == "task" and "month" in entry
        if legacy_task:
            expected_fields.add("month")
        if set(entry) != expected_fields:
            missing = sorted(expected_fields - set(entry))
            unknown = sorted(set(entry) - expected_fields)
            detail = "；".join(
                part
                for part in (
                    f"缺少 {', '.join(missing)}" if missing else "",
                    f"多出 {', '.join(unknown)}" if unknown else "",
                )
                if part
            )
            errors.append(f"{item_id} 字段不符合 {kind} 的合同：{detail}")
            continue
        prefix = ENTRY_ID_PREFIXES[kind]
        if not item_id or not re.fullmatch(rf"{prefix}-\d{{8}}-\d{{3}}", item_id):
            errors.append(f"ID 格式非法：{item_id}")
        status = entry.get("status")
        if status not in ENTRY_STATUSES[kind] and not (legacy_task and status == "scheduled"):
            errors.append(f"{item_id} 状态非法：{status}")
            continue
        if not _text(entry.get("text")):
            errors.append(f"{item_id} 正文不能为空")
        if entry.get("project") is not None and not _text(entry.get("project")):
            errors.append(f"{item_id} project 不能是空文本")
        for field in ("note", "context"):
            if entry.get(field) is not None and not _text(entry.get(field)):
                errors.append(f"{item_id} {field} 不能是空文本")
        if status in NOTE_REQUIRED[kind] and not _text(entry.get("note")):
            errors.append(f"{item_id} 当前状态必须写 note")
        if kind == "insight" and not _text(entry.get("context")):
            errors.append(f"{item_id} 洞见必须在 context 写来由")
        if not entry.get("created_at") or not entry.get("updated_at"):
            errors.append(f"{item_id} 缺少 created_at 或 updated_at")

        ref = entry.get("ref")
        if status in REF_REQUIRED and not ref:
            errors.append(f"{item_id} 转成别的必须用 ref 指向那一笔")
        if ref is not None:
            target = entries_by_id.get(ref)
            if status not in REF_ALLOWED[kind]:
                errors.append(f"{item_id} 当前状态不得保存 ref")
            elif ref == item_id or target is None:
                errors.append(f"{item_id} ref 指向不存在的记录：{ref}")
            elif status != "converted" and target.get("kind") != "insight":
                errors.append(f"{item_id} ref 只能指向洞见：{ref}")
            elif kind == "insight" and target.get("status") != "open":
                errors.append(f"{item_id} 被取代时 ref 必须指向仍有效的洞见")

        if kind in {"task", "question"} and not isinstance(entry.get("starred"), bool):
            errors.append(f"{item_id} starred 必须为布尔值")
        if kind == "task":
            owner = entry.get("owner")
            if owner is not None and not _text(owner):
                errors.append(f"{item_id} owner 只能为空（本人）或负责人名字")
            valid_date_field(item_id, "due", entry.get("due"), errors)
            if legacy_task and status == "scheduled":
                month = entry["month"]
                if not isinstance(month, str) or not re.fullmatch(
                    r"\d{4}-(0[1-9]|1[0-2])", month
                ):
                    errors.append(f"{item_id} 排到以后必须写 month（YYYY-MM）")
            elif legacy_task and entry["month"] is not None:
                errors.append(f"{item_id} 非 scheduled 状态不得保存 month")

    event_ids = [event.get("event_id") for event in events]
    if len(event_ids) != len(set(event_ids)):
        errors.append("内部审计 ID 重复")
    for event in events:
        if event.get("kind") != "task_schedule_changed":
            continue
        task_id = event.get("entry_id") or event.get("task_id")
        if task_id not in entries_by_id:
            errors.append("计划日期变更事件关联不存在的待办")
        changes = event.get("schedule_changes")
        if not isinstance(changes, list) or not changes:
            errors.append("计划日期变更事件缺少 schedule_changes")
            continue
        reason_code = event.get("reason_code")
        if reason_code is not None and (
            not isinstance(reason_code, str)
            or reason_code not in SCHEDULE_REASON_CODES
        ):
            errors.append("计划日期变更事件 reason_code 非法")
        if event.get("reason_note") and not reason_code:
            errors.append("计划日期变更事件 reason_note 缺少 reason_code")
        for change in changes:
            if (
                not isinstance(change, dict)
                or set(change) != {"field", "from", "to", "direction"}
                or change.get("field") != "due_at"
                or change.get("direction")
                not in {"set", "advanced", "postponed", "cleared"}
            ):
                errors.append("计划日期变更事件 change 结构非法")
                continue
            valid_date_field(task_id, "due_at.from", change.get("from"), errors)
            valid_date_field(task_id, "due_at.to", change.get("to"), errors)
            try:
                expected = schedule_change(
                    change["field"], change.get("from"), change.get("to")
                )
            except (TypeError, ValueError):
                expected = None
            if expected is None or expected["direction"] != change["direction"]:
                errors.append("计划日期变更事件 direction 与 from/to 不一致")
            if change["direction"] in {"postponed", "cleared"} and not reason_code:
                errors.append("延后或清除计划日期的事件缺少 reason_code")

    return errors
