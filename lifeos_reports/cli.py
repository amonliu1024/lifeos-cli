"""``lab lifeos reports`` -- structure and state for daily and periodic reports.

The split with the ``lifeos`` skill's Daily branch is deliberate: the skill authors the
prose, while this domain decides where a report lives, what it is called, who
can read it, whether its frontmatter is legal and whether an already confirmed
day may be replaced.  It transports prose into a draft but never generates it
or calls a model.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from lifeos_calendar.store import CalendarStore, CalendarStoreError
from lifeos_config.core import ConfigError, load_config
from lifeos_projects.manifest import ProjectManifestError
from lifeos_projects.registry import project_map_payload
from lifeos_sessions.core import TimeWindow
from lifeos_sessions.pack import build_activity_index
from lifeos_sessions.projects import ProjectMap
from lifeos_sessions.store import SessionsStore, StoreError as SessionsStoreError

from . import prepare as prepare_module
from . import store
from . import timeledger
from .store import ReportError


def _fail(message: str) -> None:
    print(f"错误：{message}", file=sys.stderr)
    raise SystemExit(1)


def _validate_day(value: str) -> date:
    try:
        return date.fromisoformat(value)
    except ValueError:
        raise argparse.ArgumentTypeError("日期必须使用 YYYY-MM-DD")


def _validate_period(value: str) -> str:
    try:
        store.period_window(value)
    except ReportError as exc:
        raise argparse.ArgumentTypeError(str(exc))
    return value


def _validate_nonnegative(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("必须是非负整数")
    if parsed < 0:
        raise argparse.ArgumentTypeError("必须是非负整数")
    return parsed


def _validate_page_size(value: str) -> int:
    parsed = _validate_nonnegative(value)
    if not 1 <= parsed <= 31:
        raise argparse.ArgumentTypeError("必须是 1 到 31 之间的整数")
    return parsed


def _emit(args: Any, payload: Dict[str, Any], lines: List[str]) -> None:
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for line in lines:
        print(line)


def _read_body_file(body_file: Path) -> str:
    try:
        body = (
            sys.stdin.read()
            if str(body_file) == "-"
            else body_file.read_text(encoding="utf-8")
        )
    except OSError as exc:
        _fail(f"无法读取正文：{body_file}（{exc}）")
    if not body.strip():
        _fail("正文不能为空")
    if body.lstrip().startswith("---"):
        _fail("正文不能包含 frontmatter；结构字段由 CLI 管理")
    return body


def command_begin(args: Any) -> None:
    reports_root: Path = args.reports_root
    day: date = args.day
    path = store.report_path(reports_root, day)
    with store.locked(reports_root):
        meta = store.skeleton(day, store.now_text())
        try:
            state, superseded_path = store.prepare_report_draft(
                path,
                meta,
                store.SKELETON_BODY,
                redo=args.redo,
                superseded_filename=store.superseded_name(day),
                label=f"{day.isoformat()} 的日报",
                ensure_directory=lambda: store.ensure_daily_dir(reports_root),
            )
        except ReportError as exc:
            _fail(str(exc))
        superseded = str(superseded_path) if superseded_path else None

    window_from, window_to = store.day_window(day)
    label = {"new": "新建草稿", "overwrite": "覆盖既有草稿", "redo": "重做已确认日报"}[state]
    _emit(
        args,
        {
            "day": day.isoformat(),
            "path": str(path),
            "state": state,
            "window": {"from": window_from.isoformat(), "to": window_to.isoformat()},
            "superseded": superseded,
        },
        [
            str(path),
            f"{label} · 窗口 {window_from.isoformat()} → {window_to.isoformat()}"
            + (f" · 旧文件已另存 {Path(superseded).name}" if superseded else ""),
        ],
    )


def command_confirm(args: Any) -> None:
    reports_root: Path = args.reports_root
    day: date = args.day
    path = store.report_path(reports_root, day)
    with store.locked(reports_root):
        try:
            meta, changed = store.confirm_report_draft(
                path,
                validate=store.check_report,
                label=f"{day.isoformat()} 的日报",
                missing_message=f"{day.isoformat()} 还没有日报：{path}",
            )
        except ReportError as exc:
            _fail(str(exc))
    confirmed_at = meta.get("confirmed_at")
    _emit(
        args,
        {
            "day": day.isoformat(),
            "path": str(path),
            "status": "confirmed",
            "confirmed_at": confirmed_at,
            "changed": changed,
        },
        [
            f"{day.isoformat()} 的日报已确认 · {confirmed_at}"
            if changed
            else f"{day.isoformat()} 的日报已是 confirmed，未写入。"
        ],
    )


def _resolve_sessions_from_scan(
    data_dir: Path,
    day: date,
    scan_id: str,
) -> Tuple[List[str], int, int, int]:
    sessions_root = data_dir / "sessions"
    sessions_store = SessionsStore(sessions_root)
    try:
        errors = sessions_store.validate(scan_id)
    except (OSError, SessionsStoreError, ValueError) as exc:
        _fail(f"Sessions scan 校验失败：{exc}")
    if errors:
        _fail("Sessions scan 校验未通过：" + "；".join(errors[:3]))

    window_from, window_to = store.day_window(day)
    tw = TimeWindow.from_values(window_from.isoformat(), window_to.isoformat())
    matching = [
        item for item in sessions_store.list_scans(window=tw, limit=50)
        if item.get("scan_id") == scan_id
    ]
    if not matching:
        _fail(f"Sessions scan {scan_id} 不存在或窗口不是 {day.isoformat()}")
    scan = matching[0]
    if scan.get("status") not in {"complete", "partial"} or any(
        src.get("status") == "failed" for src in (scan.get("sources") or [])
    ):
        _fail(f"Sessions scan {scan_id} 状态不可用于生成日报（{scan.get('status')}）")

    try:
        project_map = ProjectMap.from_dict(project_map_payload(data_dir))
    except (ConfigError, ProjectManifestError, ValueError) as exc:
        _fail(f"读取项目映射失败：{exc}")

    try:
        index_payload = build_activity_index(
            sessions_store,
            tw,
            max_bytes=2_000_000,
            project_map=project_map,
        )
    except (FileNotFoundError, SessionsStoreError, ValueError) as exc:
        _fail(f"生成 Sessions index 失败：{exc}")

    if index_payload.get("budget_exceeded") or index_payload.get("dropped_by_project"):
        _fail("Sessions index 超出预算，无法完整吸纳全部 Activity ID")

    activity_ids = [item["activity_id"] for item in index_payload.get("activities") or []]
    coverage = index_payload.get("coverage_summary") or {}
    cleaning = index_payload.get("cleaning_summary") or {}
    return (
        activity_ids,
        int(coverage.get("partial") or 0),
        int(cleaning.get("interrupted_with_result") or 0),
        int(cleaning.get("explicit_abort_without_work") or 0),
    )


def _resolve_calendar_events_from_scan(
    data_dir: Path,
    day: date,
    scan_id: str,
) -> List[str]:
    cal_store = CalendarStore(data_dir / "calendar")
    try:
        manifest = cal_store.read_scan(scan_id)
    except CalendarStoreError as exc:
        _fail(str(exc))
    window_from, window_to = store.day_window(day)
    expected_window = {"from": window_from.isoformat(), "to": window_to.isoformat()}
    if manifest.get("window") != expected_window:
        _fail(f"日历 scan {scan_id} 窗口与 {day.isoformat()} 不一致")
    seen: set[str] = set()
    event_ids: List[str] = []
    for ref in manifest.get("event_refs") or []:
        cid = ref.get("instance_id")
        if cid and cid not in seen:
            seen.add(cid)
            event_ids.append(cid)
    return event_ids


def command_write(args: Any) -> None:
    reports_root: Path = args.reports_root
    data_dir: Path = args.data_dir
    day: date = args.day
    path = store.report_path(reports_root, day)
    body = _read_body_file(args.body_file)

    lint_result = store.lint_report_body(body)
    if lint_result["errors"]:
        _fail("正文卫生检查未通过：" + "；".join(lint_result["errors"]))

    manual_sessions_count = any(
        value is not None
        for value in (args.sessions_partial, args.sessions_interrupted, args.sessions_omitted)
    )
    if args.sessions_scan_id:
        if args.activity_ids or manual_sessions_count:
            _fail("--sessions-scan-id 不能与 --activity-id 或 --sessions-* 计数同时使用")
        activity_ids, sessions_partial, sessions_interrupted, sessions_omitted = (
            _resolve_sessions_from_scan(data_dir, day, args.sessions_scan_id)
        )
    else:
        activity_ids = list(args.activity_ids)
        sessions_partial = 0 if args.sessions_partial is None else args.sessions_partial
        sessions_interrupted = 0 if args.sessions_interrupted is None else args.sessions_interrupted
        sessions_omitted = 0 if args.sessions_omitted is None else args.sessions_omitted

    for name, values, prefix in (
        ("--activity-id", activity_ids, "ACT-"),
        ("--work-event-id", args.work_event_ids, "EVT-"),
    ):
        if len(values) != len(set(values)):
            _fail(f"{name} 不能重复")
        invalid = next((value for value in values if not value.startswith(prefix)), None)
        if invalid:
            _fail(f"{name} 前缀非法：{invalid}")
    invalid_activity = next(
        (value for value in activity_ids if not store.ACTIVITY_ID.fullmatch(value)),
        None,
    )
    if invalid_activity:
        _fail(f"--activity-id 格式非法：{invalid_activity}")
    if args.git_commit_ids:
        if len(args.git_commit_ids) != len(set(args.git_commit_ids)):
            _fail("--git-commit-id 不能重复")
        invalid_git_id = next(
            (value for value in args.git_commit_ids if not store.GIT_COMMIT_ID.fullmatch(value)),
            None,
        )
        if invalid_git_id:
            _fail(f"--git-commit-id 格式非法：{invalid_git_id}")
    if args.git_scan_id and not store.GIT_SCAN_ID.fullmatch(args.git_scan_id):
        _fail(f"--git-scan-id 格式非法：{args.git_scan_id}")
    if args.calendar_scan_id and not store.CALENDAR_SCAN_ID.fullmatch(args.calendar_scan_id):
        _fail(f"--calendar-scan-id 格式非法：{args.calendar_scan_id}")
    if args.calendar_event_ids and not args.calendar_scan_id:
        _fail("--calendar-event-id 需要同时给出 --calendar-scan-id")

    calendar_event_ids = list(args.calendar_event_ids)
    if args.calendar_scan_id and not calendar_event_ids:
        calendar_event_ids = _resolve_calendar_events_from_scan(
            data_dir, day, args.calendar_scan_id
        )
    if calendar_event_ids:
        if len(calendar_event_ids) != len(set(calendar_event_ids)):
            _fail("--calendar-event-id 不能重复")
        invalid_calendar_id = next(
            (value for value in calendar_event_ids if not store.CALENDAR_EVENT_ID.fullmatch(value)),
            None,
        )
        if invalid_calendar_id:
            _fail(f"--calendar-event-id 格式非法：{invalid_calendar_id}")
    calendar_updates: Dict[str, Any] = {}
    if args.calendar_scan_id:
        # 日历只在启用并扫描过时进入 frontmatter；没给 scan 时两个字段都不出现。
        calendar_updates = {
            "calendar_scan_id": args.calendar_scan_id,
            "calendar_events": len(calendar_event_ids),
            "calendar_event_ids": calendar_event_ids,
        }

    with store.locked(reports_root):
        try:
            store.write_report_draft(
                path,
                body,
                validate=store.check_report,
                begin_hint="reports begin",
                label=f"{day.isoformat()} 的日报",
                meta_updates={
                    "sessions_activities": len(activity_ids),
                    "sessions_partial": sessions_partial,
                    "sessions_interrupted": sessions_interrupted,
                    "sessions_omitted": sessions_omitted,
                    "work_events": len(args.work_event_ids),
                    "user_notes": args.user_notes,
                    "unresolved": args.unresolved,
                    "git_scan_id": args.git_scan_id,
                    "git_commits": len(args.git_commit_ids),
                    "activity_ids": activity_ids,
                    "work_event_ids": args.work_event_ids,
                    "git_commit_ids": args.git_commit_ids,
                    **calendar_updates,
                },
            )
        except ReportError as exc:
            _fail(str(exc))

    if not args.json:
        for warning in lint_result["warnings"]:
            print(f"! 正文提示：{warning}", file=sys.stderr)

    _emit(
        args,
        {
            "day": day.isoformat(),
            "path": str(path),
            "status": "draft",
            "sessions_activities": len(activity_ids),
            "sessions_partial": sessions_partial,
            "sessions_interrupted": sessions_interrupted,
            "sessions_omitted": sessions_omitted,
            "work_events": len(args.work_event_ids),
            "user_notes": args.user_notes,
            "unresolved": args.unresolved,
            "git_scan_id": args.git_scan_id,
            "git_commits": len(args.git_commit_ids),
            "calendar_scan_id": args.calendar_scan_id,
            "calendar_events": len(calendar_event_ids) if args.calendar_scan_id else None,
            "lint_warnings": lint_result["warnings"],
        },
        [
            f"{day.isoformat()} 的日报草稿已写入 · 会话 {len(activity_ids)}"
            f" · work {len(args.work_event_ids)} · 待确认 {args.unresolved}"
        ],
    )


def command_path(args: Any) -> None:
    reports_root: Path = args.reports_root
    day: date = args.day
    path = store.report_path(reports_root, day)
    window_from, window_to = store.day_window(day)
    payload: Dict[str, Any] = {
        "day": day.isoformat(),
        "path": str(path),
        "window": {"from": window_from.isoformat(), "to": window_to.isoformat()},
        "exists": path.exists(),
        "status": None,
        "origin": None,
        "generated_at": None,
        "confirmed_at": None,
        "superseded": [str(item) for item in store.superseded_paths(reports_root, day)],
    }
    lines = [str(path)]
    if path.exists():
        try:
            meta, _body = store.read_report(path)
        except ReportError as exc:
            lines.append(f"存在但无法解析：{exc}")
        else:
            payload["status"] = meta.get("status")
            payload["generated_at"] = meta.get("generated_at")
            payload["confirmed_at"] = meta.get("confirmed_at")
            lines.append(
                f"{meta.get('status')} · 生成于 {meta.get('generated_at')}"
                + (f" · 确认于 {meta.get('confirmed_at')}" if meta.get("confirmed_at") else "")
            )
    else:
        lines.append("尚未生成")
    if payload["superseded"]:
        lines.append(f"另有 {len(payload['superseded'])} 份 superseded 快照")
    _emit(args, payload, lines)


def command_prune(args: Any) -> None:
    reports_root: Path = args.reports_root
    day: Optional[date] = args.day
    targets = store.prune_superseded(reports_root, day, apply=args.apply)
    scope = f"{day.isoformat()} 的" if day else "全部"
    payload: Dict[str, Any] = {
        "applied": args.apply,
        "day": day.isoformat() if day else None,
        "removed" if args.apply else "planned": [str(item) for item in targets],
    }
    if not targets:
        lines = [f"{scope}日报与周期报没有 superseded 快照"]
    elif args.apply:
        lines = [f"已删除 {scope} superseded 快照 {len(targets)} 份"] + [f"  {item.name}" for item in targets]
    else:
        lines = [f"将删除 {scope} superseded 快照 {len(targets)} 份（加 --apply 执行）"] + [
            f"  {item.name}" for item in targets
        ]
    _emit(args, payload, lines)


def command_list(args: Any) -> None:
    reports_root: Path = args.reports_root
    rows = store.list_reports(reports_root)
    window_from: date = args.from_value
    window_to: date = args.to_value
    if window_from and window_to and window_to <= window_from:
        _fail("--to 必须晚于 --from")
    if window_from:
        rows = [row for row in rows if date.fromisoformat(row["day"]) >= window_from]
    if window_to:
        rows = [row for row in rows if date.fromisoformat(row["day"]) < window_to]
    if args.status:
        rows = [row for row in rows if row.get("status") == args.status]

    missing = (
        store.missing_days(rows, window_from, window_to)
        if window_from and window_to and not args.status
        else []
    )
    payload = {"total": len(rows), "reports": rows, "missing_days": missing}
    lines = []
    for row in rows:
        if row.get("error"):
            lines.append(f"{row['day']} · 无法解析：{row['error']}")
            continue
        detail = (
            f"会话 {row.get('sessions_activities')} · work {row.get('work_events')}"
            f" · 补录 {row.get('user_notes')} · 待确认 {row.get('unresolved')}"
        )
        suffix = f" · superseded {row['superseded']}" if row.get("superseded") else ""
        lines.append(f"{row['day']} · {row.get('status')} · {detail}{suffix}")
    if not rows:
        lines.append("没有符合条件的日报。")
    if missing:
        lines.append(f"缺失日报 {len(missing)} 天：{'、'.join(missing)}")
    _emit(args, payload, lines)


def command_periodic_sources(args: Any) -> None:
    try:
        payload = store.periodic_sources(
            args.reports_root, args.period, offset=args.offset, limit=args.limit
        )
    except ReportError as exc:
        _fail(str(exc))
    lines = [
        f"{payload['period']} · confirmed 日报 {payload['source_total']} 份"
        f" · 本页 {len(payload['reports'])} 份 · offset {payload['offset']}"
    ]
    if payload.get("coverage"):
        lines.append(
            f"缺失 {len(payload['coverage']['missing_days'])} 天"
            f" · draft {len(payload['coverage']['draft_days'])} 天"
        )
    for report in payload["reports"]:
        lines.extend((f"\n--- {report['day']} ---", report["body"].rstrip()))
    _emit(args, payload, lines)


def command_periodic_begin(args: Any) -> None:
    reports_root: Path = args.reports_root
    period: str = args.period
    path = store.periodic_report_path(reports_root, period)
    with store.locked(reports_root):
        try:
            inventory = store.periodic_source_inventory(reports_root, period)
            meta = store.periodic_skeleton(period, store.now_text())
        except ReportError as exc:
            _fail(str(exc))
        if not inventory["source_days"]:
            _fail(f"{period} 没有已确认日报，无法建立周期报草稿")
        try:
            state, superseded_path = store.prepare_report_draft(
                path,
                meta,
                store.PERIODIC_SKELETON_BODY,
                redo=args.redo,
                superseded_filename=store.periodic_superseded_name(period),
                label=f"{period} 的周期报",
                ensure_directory=lambda: store.ensure_periodic_dir(reports_root),
            )
        except ReportError as exc:
            _fail(str(exc))
        superseded = str(superseded_path) if superseded_path else None

    _kind, start, end = store.period_window(period)
    label = {"new": "新建草稿", "overwrite": "覆盖既有草稿", "redo": "重做已确认周期报"}[state]
    _emit(
        args,
        {
            "period": period,
            "period_type": meta["period_type"],
            "path": str(path),
            "state": state,
            "window": {
                "from": store.day_window(start)[0].isoformat(),
                "to": store.day_window(end)[0].isoformat(),
            },
            **inventory,
            "superseded": superseded,
        },
        [
            str(path),
            f"{label} · 来源 {len(inventory['source_days'])} 份 confirmed 日报"
            f" · 缺失 {len(inventory['missing_days'])} 天"
            f" · draft {len(inventory['draft_days'])} 天",
        ],
    )


def command_periodic_write(args: Any) -> None:
    path = store.periodic_report_path(args.reports_root, args.period)
    body = _read_body_file(args.body_file)

    with store.locked(args.reports_root):
        try:
            store.write_report_draft(
                path,
                body,
                validate=lambda item: store.check_periodic_report(
                    item, allow_skeleton=True
                ),
                begin_hint="reports periodic begin",
                label=f"{args.period} 的周期报",
            )
        except ReportError as exc:
            _fail(str(exc))
    _emit(
        args,
        {"period": args.period, "path": str(path), "status": "draft"},
        [f"{args.period} 的周期报草稿已写入 · 状态仍为 draft"],
    )


def command_periodic_confirm(args: Any) -> None:
    path = store.periodic_report_path(args.reports_root, args.period)
    with store.locked(args.reports_root):
        try:
            meta, changed = store.confirm_report_draft(
                path,
                validate=store.check_periodic_report,
                label=f"{args.period} 的周期报",
                missing_message=f"{args.period} 还没有周期报：{path}",
            )
        except ReportError as exc:
            _fail(str(exc))
    confirmed_at = meta.get("confirmed_at")
    _emit(
        args,
        {
            "period": args.period,
            "path": str(path),
            "status": "confirmed",
            "confirmed_at": confirmed_at,
            "changed": changed,
        },
        [
            f"{args.period} 的周期报已确认 · {confirmed_at}"
            if changed
            else f"{args.period} 的周期报已是 confirmed，未写入。"
        ],
    )


def command_periodic_path(args: Any) -> None:
    path = store.periodic_report_path(args.reports_root, args.period)
    kind, start, end = store.period_window(args.period)
    payload: Dict[str, Any] = {
        "period": args.period,
        "period_type": kind,
        "path": str(path),
        "window": {
            "from": store.day_window(start)[0].isoformat(),
            "to": store.day_window(end)[0].isoformat(),
        },
        "exists": path.exists(),
        "status": None,
        "generated_at": None,
        "confirmed_at": None,
        "superseded": [
            str(item)
            for item in store.periodic_superseded_paths(args.reports_root, args.period)
        ],
    }
    lines = [str(path)]
    if path.exists():
        try:
            meta, _body = store.read_report(path)
        except ReportError as exc:
            lines.append(f"存在但无法解析：{exc}")
        else:
            for key in ("status", "generated_at", "confirmed_at"):
                payload[key] = meta.get(key)
            lines.append(str(meta.get("status")))
    else:
        lines.append("尚未生成")
    if payload["superseded"]:
        lines.append(f"另有 {len(payload['superseded'])} 份 superseded 快照")
    _emit(args, payload, lines)


def command_periodic_list(args: Any) -> None:
    rows = store.list_periodic_reports(args.reports_root)
    if args.status:
        rows = [row for row in rows if row.get("status") == args.status]
    payload = {"total": len(rows), "reports": rows}
    lines = []
    for row in rows:
        if row.get("error"):
            lines.append(f"{row['period']} · 无法解析：{row['error']}")
            continue
        lines.append(f"{row['period']} · {row.get('status')}")
    if not rows:
        lines.append("没有符合条件的周期报。")
    _emit(args, payload, lines)


def command_prepare(args: Any) -> None:
    payload = prepare_module.prepare_daily_context(args.data_dir, args.day)
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    report = payload["report"]
    status = report.get("status") or "未生成"
    prev = payload["previous_confirmed"]
    prev_label = prev["day"] if prev else "无"
    sources = payload["sources"]
    ready_flags = ", ".join(
        f"{name}:{'就绪' if sources[name]['ready'] else '未就绪'}"
        for name in ("sessions", "git", "dchat", "calendar")
    )
    print(f"{payload['day']} 日报准备 · 状态 {status} · 上期已确认 {prev_label}")
    print(f"项目：{payload['projects']['valid_count']} 个有效 · findings {len(payload['projects']['findings'])}")
    print(f"证据：{ready_flags}")
    work = payload["work"]
    print(
        f"Work：{'已初始化' if work['initialized'] else '未初始化'}"
        f" · 当日事件 {len(work['window_events'])} · 当日新记 {len(work['same_day_entries'])}"
    )


CATEGORY_LABELS = {
    "work": "工作",
    "personal": "个人",
    "unmapped": "未映射",
    "meeting_unassigned": "会议",
    "meeting_pending": "未定",
}
CONFIDENCE_LABELS = {"high": "高", "medium": "中", "low": "低"}


def _clock(minutes: int) -> str:
    return f"{minutes // 60}:{minutes % 60:02d}"


def command_time(args: Any) -> None:
    try:
        config = load_config(allow_missing=False)
        project_map = ProjectMap.from_dict(project_map_payload(args.data_dir))
        payload = timeledger.compute_time_ledger(args.data_dir, args.day, config, project_map)
    except (ConfigError, ProjectManifestError, ValueError, SessionsStoreError, CalendarStoreError,
            timeledger.TimeLedgerError) as exc:
        _fail(str(exc))
    path = store.time_ledger_path(args.reports_root, args.day)
    changed = None
    if args.write:
        try:
            changed = store.write_time_ledger(args.reports_root, args.day, timeledger.render_ledger(payload))
        except (OSError, ReportError) as exc:
            _fail(f"时间账写入失败：{exc}")
    if args.json:
        print(json.dumps(
            {**payload, "path": str(path), "written": args.write, "changed": changed},
            ensure_ascii=False, indent=2, sort_keys=True,
        ))
        return
    off = payload["off_hours_minutes"]
    print(
        f"{payload['day']} 时间账 · 合计 {_clock(payload['total_minutes'])}"
        + (f" · 上下班外 {_clock(off)}" if off is not None else " · 上下班时间未知")
    )
    for row in payload["projects"]:
        extra = f"（上下班外 {_clock(row['off_hours_minutes'])}）" if row["off_hours_minutes"] else ""
        print(
            f"  {_clock(row['minutes'])} {CATEGORY_LABELS[row['category']]} · {row['title']}{extra}"
            f" · 会话 {row['sources']['sessions']} 分 · 会议 {row['sources']['meetings']} 分"
            f" · 可信度{CONFIDENCE_LABELS[row['confidence']]}"
        )
    pending = [item for item in payload["meetings"] if item["attendance"] is None]
    if pending:
        print(f"未定会议 {len(pending)} 场：" + "；".join(item["summary"] or item["instance_id"] for item in pending))
    if payload["warnings"]:
        print("提示：" + "、".join(payload["warnings"]))
    if args.write:
        print(f"已写入 {path}" if changed else f"{path} 未变化。")


def command_lint(args: Any) -> None:
    reports_root: Path = args.reports_root
    targets: List[Path] = []
    if args.day is not None:
        path = store.report_path(reports_root, args.day)
        if not path.exists():
            _fail(f"{args.day.isoformat()} 还没有日报：{path}")
        targets.append(path)
    else:
        for row in store.list_reports(reports_root):
            if not row.get("error"):
                targets.append(Path(row["path"]))

    results: List[Dict[str, Any]] = []
    has_failure = False
    for path in targets:
        try:
            meta, body = store.read_report(path)
        except ReportError as exc:
            results.append({"path": str(path), "day": path.stem, "errors": [str(exc)], "warnings": []})
            has_failure = True
            continue
        checked = store.lint_report_body(body)
        if checked["errors"] or (args.strict and checked["warnings"]):
            has_failure = True
        results.append({
            "day": meta.get("day") or path.stem,
            "path": str(path),
            "status": meta.get("status"),
            "errors": checked["errors"],
            "warnings": checked["warnings"],
        })

    payload = {
        "checked": len(results),
        "strict": bool(args.strict),
        "ok": not has_failure,
        "reports": results,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for item in results:
            for error in item["errors"]:
                print(f"! {item['day']} [错误] {error}", file=sys.stderr)
            for warning in item["warnings"]:
                print(f"- {item['day']} [提示] {warning}", file=sys.stderr)
        if not has_failure:
            print(f"日报正文检查通过，共检查 {len(results)} 份。")
    if has_failure:
        raise SystemExit(1)


def command_validate(args: Any) -> None:
    reports_root: Path = args.reports_root
    findings = store.check_directory(reports_root)
    daily_rows = store.list_reports(reports_root)
    periodic_rows = store.list_periodic_reports(reports_root)
    payload = {
        "root": str(reports_root),
        "checked": len(daily_rows) + len(periodic_rows),
        "daily_checked": len(daily_rows),
        "periodic_checked": len(periodic_rows),
        "problems": [{"path": str(path), "problem": problem} for path, problem in findings],
        "ok": not findings,
    }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        for path, problem in findings:
            print(f"! {Path(path).name}：{problem}", file=sys.stderr)
        if findings:
            print(
                f"{len(findings)} 项问题，检查了 {len(daily_rows)} 份日报"
                f"和 {len(periodic_rows)} 份周期报。",
                file=sys.stderr,
            )
        else:
            print(
                f"Reports 校验通过，共 {len(daily_rows)} 份日报"
                f"和 {len(periodic_rows)} 份周期报。"
            )
    if findings:
        raise SystemExit(1)


def register_reports_parser(domains: Any, data_dir: Path) -> None:
    reports = domains.add_parser(
        "reports",
        help="日报与周期报的结构和状态（正文由 Skill 写入）",
        description=(
            "管理由 lifeos Skill 生成、本人确认的自然日日报和周期报。"
            "CLI 只拥有落点、命名、权限、frontmatter 与状态；不生成正文、不调用模型。"
        ),
        epilog=(
            "自然日按 Asia/Shanghai 的 [00:00, 24:00) 计算。"
            "begin/write/confirm 会写入日报，time --write 写入时间账，周期报使用 periodic 子命令；"
            "prepare/time/path/list/validate/lint 与 periodic sources/path/list 只读；"
            "所有正文都由 lifeos Skill 生成。"
        ),
    )
    reports.set_defaults(reports_root=data_dir / "reports", data_dir=data_dir)
    commands = reports.add_subparsers(dest="command", required=True)

    command = commands.add_parser(
        "prepare",
        help="只读汇总某自然日的日报上下文与各路证据就绪状态",
        description=(
            "不创建或修改任何文件，一次性返回自然日窗口、当前日报状态、"
            "最近已确认日报、项目清单摘要、各路证据 scan 就绪状态与当日 Work 动态。"
        ),
    )
    command.add_argument(
        "--day",
        type=_validate_day,
        required=True,
        metavar="YYYY-MM-DD",
        help="目标自然日（Asia/Shanghai）",
    )
    command.add_argument("--json", action="store_true", help="以 JSON 输出准备上下文")
    command.set_defaults(handler=command_prepare)

    command = commands.add_parser(
        "time",
        help="计算某自然日按项目的本人时间账（默认只读；--write 落盘）",
        description=(
            "按当天就绪的会话扫描、日历扫描与出席记录、上班簿确定性计算时间账："
            "已出席会议先按实际时长计入所属项目；会话按本人每条消息所在的 15 分钟格计入，"
            "同一格内多个项目平分剩余分钟，不重复计时；未答复的会议只补空闲分钟，记为未定、低可信度。"
            "上下班时间之外的分钟单独标出。只读会话元数据与消息时刻，不读正文。"
        ),
        epilog="--write 写入 reports/daily/<日期>.time.json，内容不变时不改文件。同一输入重复计算结果逐字节一致。",
    )
    command.add_argument(
        "--day",
        type=_validate_day,
        required=True,
        metavar="YYYY-MM-DD",
        help="目标自然日（Asia/Shanghai）",
    )
    command.add_argument("--write", action="store_true", help="写入当天时间账文件")
    command.add_argument("--json", action="store_true", help="以 JSON 输出时间账")
    command.set_defaults(handler=command_time)

    command = commands.add_parser(
        "begin",
        help="准备某自然日的日报草稿（会写入；confirmed 需 --redo）",
        description=(
            "建立目标自然日的日报骨架并返回路径与窗口。"
            "已有 draft 会被重建并覆盖；confirmed 只有显式 --redo 才会先保留 superseded 快照再重做。"
            "正文仍由 lifeos Skill 的 Daily 分支写入。"
        ),
        epilog="这是写入握手，不生成正文；重复 begin 会覆盖 draft 正文，--redo 会为 confirmed 留存旧快照。",
    )
    command.add_argument(
        "--day",
        type=_validate_day,
        required=True,
        metavar="YYYY-MM-DD",
        help="目标自然日（Asia/Shanghai；窗口为 [00:00, 24:00)）",
    )
    command.add_argument(
        "--redo",
        action="store_true",
        help="确认状态时先保留 superseded 快照再重建草稿；draft 不需要此选项",
    )
    command.add_argument("--json", action="store_true", help="以 JSON 输出路径、状态与窗口")
    command.set_defaults(handler=command_begin)

    command = commands.add_parser(
        "write",
        help="原子写入 draft 正文、计数与引用 ID（不确认）",
        description=(
            "把 lifeos Skill 的 Daily 分支已生成的正文和证据清单原子写入既有 draft。"
            "CLI 保留 day/status/generated_at/window，并由唯一 ID 数量计算会话与 Work 计数。"
            "confirmed 日报不会被覆盖。"
        ),
        epilog=(
            "先运行 begin；正文文件只包含 Markdown 正文，不含 frontmatter。"
            "本命令不确认日报，写入后状态仍是 draft；本人明确确认后再运行 confirm。"
        ),
    )
    command.add_argument(
        "--day",
        type=_validate_day,
        required=True,
        metavar="YYYY-MM-DD",
        help="要写入的自然日",
    )
    command.add_argument(
        "--body-file",
        type=Path,
        required=True,
        metavar="PATH|-",
        help="Markdown 正文文件；使用 - 从标准输入读取",
    )
    for option, destination, help_text in (
        ("--sessions-partial", "sessions_partial", "窗口内 partial Slice 数"),
        ("--sessions-interrupted", "sessions_interrupted", "窗口内 interrupted_with_result Slice 数"),
        ("--sessions-omitted", "sessions_omitted", "窗口内 explicit_abort_without_work omission 数"),
    ):
        command.add_argument(
            option,
            dest=destination,
            type=_validate_nonnegative,
            default=None,
            metavar="N",
            help=help_text + "（未传 --sessions-scan-id 时默认 0）",
        )
    for option, destination, help_text in (
        ("--user-notes", "user_notes", "正文采用的本人补录数"),
        ("--unresolved", "unresolved", "正文保留的未决判断数"),
    ):
        command.add_argument(
            option,
            dest=destination,
            type=_validate_nonnegative,
            default=0,
            metavar="N",
            help=help_text + "（默认 0）",
        )
    command.add_argument(
        "--sessions-scan-id",
        dest="sessions_scan_id",
        metavar="SCAN-ID",
        help="从已校验的该自然日完整 Sessions scan 自动吸纳全部 Activity ID 与清洗计数",
    )
    command.add_argument(
        "--activity-id",
        dest="activity_ids",
        action="append",
        default=[],
        metavar="ACT-ID",
        help="正文引用的 Activity ID；可重复，必须唯一",
    )
    command.add_argument(
        "--work-event-id",
        dest="work_event_ids",
        action="append",
        default=[],
        metavar="EVT-ID",
        help="正文引用的 Work event ID；可重复，必须唯一",
    )
    command.add_argument(
        "--git-scan-id",
        dest="git_scan_id",
        metavar="GITSCAN-ID",
        help="Daily 使用的 Git scan 快照 ID（可选）",
    )
    command.add_argument(
        "--calendar-scan-id",
        dest="calendar_scan_id",
        metavar="CALSCAN-ID",
        help="Daily 使用的日历 scan ID（可选；给出时才写入 calendar_events 与 calendar_event_ids）",
    )
    command.add_argument(
        "--calendar-event-id",
        dest="calendar_event_ids",
        action="append",
        default=[],
        metavar="CAL-ID",
        help="窗口内的日程实例 ID（index 的 instance_id）；可重复，必须唯一，需要 --calendar-scan-id",
    )
    command.add_argument(
        "--git-commit-id",
        dest="git_commit_ids",
        action="append",
        default=[],
        metavar="REPO@SHA",
        help="正文引用的 Git commit ID（repo_key@完整 SHA；可重复，必须唯一）",
    )
    command.add_argument("--json", action="store_true", help="以 JSON 输出写入后的状态与计数")
    command.set_defaults(handler=command_write)

    command = commands.add_parser(
        "confirm",
        help="先校验再确认某自然日的日报（需要本人确认）",
        description=(
            "读取并校验目标日报；校验通过后才把 draft 翻为 confirmed。"
            "它不会生成或补写正文；已是 confirmed 时保持不变并幂等返回。"
        ),
        epilog="确认是状态写入，不是交互式询问；只有本人明确确认后才应执行。",
    )
    command.add_argument(
        "--day",
        type=_validate_day,
        required=True,
        metavar="YYYY-MM-DD",
        help="要确认的自然日（Asia/Shanghai）",
    )
    command.add_argument("--json", action="store_true", help="以 JSON 输出校验与状态变化")
    command.set_defaults(handler=command_confirm)

    command = commands.add_parser(
        "path",
        help="只读查询某自然日的落点、状态与 superseded 快照",
        description=(
            "解析目标日报的预期路径、是否存在、当前状态、生成/确认时间和 superseded 快照。"
            "不存在时也只报告状态，不创建目录或文件。"
        ),
        epilog="path 永远只读；正文解析失败时报告错误，不替日报修复内容。",
    )
    command.add_argument(
        "--day",
        type=_validate_day,
        required=True,
        metavar="YYYY-MM-DD",
        help="要查询的自然日（Asia/Shanghai）",
    )
    command.add_argument("--json", action="store_true", help="以 JSON 输出路径、状态与快照列表")
    command.set_defaults(handler=command_path)

    command = commands.add_parser(
        "prune",
        help="删除重做日报或周期报时留下的 superseded 快照（默认只预演）",
        description=(
            "列出并删除 --redo 留下的 superseded 快照。默认只报告将删除的文件；"
            "--apply 才真正删除。当前日报与周期报不在范围内，任何情况下都不会被动过。"
        ),
        epilog="prune 只删快照，不改变任何报告的正文与状态；删除后不可恢复。",
    )
    command.add_argument(
        "--day",
        type=_validate_day,
        metavar="YYYY-MM-DD",
        help="只处理该自然日的日报快照；省略时处理全部日报与周期报快照",
    )
    command.add_argument("--apply", action="store_true", help="真正删除；省略时只列出将删除的快照")
    command.add_argument("--json", action="store_true", help="以 JSON 输出计划或已删除的快照")
    command.set_defaults(handler=command_prune)

    command = commands.add_parser(
        "list",
        help="只读列出日报（日期窗口半开，并报告缺失日）",
        description=(
            "列出日报的日期、状态、生成时间和计数。"
            "--from 左闭、--to 右开；同时提供时按自然日窗口报告缺失日期。"
            "--status 只保留该状态，不进行缺失日审计。"
        ),
        epilog="list 永远只读；未提供窗口时列出所有当前日报。",
    )
    command.add_argument(
        "--from",
        dest="from_value",
        type=_validate_day,
        metavar="YYYY-MM-DD",
        help="窗口起点，含该日（半开区间左边界）",
    )
    command.add_argument(
        "--to",
        dest="to_value",
        type=_validate_day,
        metavar="YYYY-MM-DD",
        help="窗口终点，不含该日（半开区间右边界）",
    )
    command.add_argument(
        "--status",
        choices=store.STATUSES,
        metavar="{draft,confirmed}",
        help="只列出指定状态；启用时不报告窗口缺失日",
    )
    command.add_argument("--json", action="store_true", help="以 JSON 输出日报、总数与缺失日")
    command.set_defaults(handler=command_list)

    periodic = commands.add_parser(
        "periodic",
        help="基于 confirmed 日报管理周、月、季度、半年或年度报告",
        description=(
            "周、月、季度、半年或年度报告只消费目标窗口内的 confirmed 日报，"
            "不重新采集 Sessions、Git、DChat 或 Work。"
            "CLI 负责规范周期、临时返回来源、保存草稿与确认状态；"
            "正文由 lifeos Skill 的 Periodic 分支生成。"
        ),
        epilog=(
            "周期使用 YYYY-Www、YYYY-MM、YYYY-Qn、YYYY-Hn 或 YYYY。"
            "周按 ISO 周一至周日计算，其他周期按自然日历计算。"
        ),
    )
    periodic_commands = periodic.add_subparsers(dest="periodic_command", required=True)

    def add_period_argument(parser: Any) -> None:
        parser.add_argument(
            "--period",
            type=_validate_period,
            required=True,
            metavar="PERIOD",
            help="规范周期：YYYY-Www、YYYY-MM、YYYY-Qn、YYYY-Hn 或 YYYY",
        )

    command = periodic_commands.add_parser(
        "sources",
        help="分页只读返回周期窗口和 confirmed 日报正文",
        description=(
            "按周期逐日检查 Reports Runtime，只分页返回 confirmed 日报正文。"
            "第一页同时返回完整来源、缺失日和 draft 日清单；"
            "按 next_offset 继续可读完长周期且不截断正文。"
        ),
    )
    add_period_argument(command)
    command.add_argument(
        "--offset",
        type=_validate_nonnegative,
        default=0,
        metavar="N",
        help="从第 N 份 confirmed 日报开始（默认 0）",
    )
    command.add_argument(
        "--limit",
        type=_validate_page_size,
        default=7,
        metavar="N",
        help="本页最多返回的日报数，1 到 31（默认 7）",
    )
    command.add_argument("--json", action="store_true", help="以 JSON 输出来源正文与窗口")
    command.set_defaults(handler=command_periodic_sources)

    command = periodic_commands.add_parser(
        "begin",
        help="按当前 confirmed 日报来源建立周期报草稿",
        description=(
            "快照目标周期内的 confirmed、缺失和 draft 日报清单并建立草稿。"
            "没有 confirmed 日报时拒绝建立；confirmed 周期报只有 --redo 才能重做。"
        ),
    )
    add_period_argument(command)
    command.add_argument(
        "--redo",
        action="store_true",
        help="确认状态时先保留 superseded 快照再重建草稿",
    )
    command.add_argument("--json", action="store_true", help="以 JSON 输出路径、来源和状态")
    command.set_defaults(handler=command_periodic_begin)

    command = periodic_commands.add_parser(
        "write",
        help="原子写入周期报 draft 正文（不确认）",
        description=(
            "把 lifeos Skill 的 Periodic 分支生成的 Markdown 正文写入既有 draft；"
            "周期、窗口与状态由 CLI 保留。"
        ),
    )
    add_period_argument(command)
    command.add_argument(
        "--body-file",
        type=Path,
        required=True,
        metavar="PATH|-",
        help="Markdown 正文文件；使用 - 从标准输入读取",
    )
    command.add_argument("--json", action="store_true", help="以 JSON 输出写入后的状态")
    command.set_defaults(handler=command_periodic_write)

    command = periodic_commands.add_parser(
        "confirm",
        help="确认本人已审阅的周期报草稿（需要本人确认）",
        description=(
            "确认只翻转本人已审阅草稿的状态，不重新读取日报；"
            "已确认周期报幂等返回。"
        ),
        epilog="确认是状态写入；只有本人明确确认后才应执行。",
    )
    add_period_argument(command)
    command.add_argument("--json", action="store_true", help="以 JSON 输出校验与状态变化")
    command.set_defaults(handler=command_periodic_confirm)

    command = periodic_commands.add_parser(
        "path",
        help="只读查询周期报落点、状态、窗口与快照",
    )
    add_period_argument(command)
    command.add_argument("--json", action="store_true", help="以 JSON 输出路径和状态")
    command.set_defaults(handler=command_periodic_path)

    command = periodic_commands.add_parser(
        "list",
        help="只读列出周期报及其状态",
    )
    command.add_argument(
        "--status",
        choices=store.STATUSES,
        metavar="{draft,confirmed}",
        help="只列出指定状态",
    )
    command.add_argument("--json", action="store_true", help="以 JSON 输出周期报列表")
    command.set_defaults(handler=command_periodic_list)

    command = commands.add_parser(
        "lint",
        help="只读检查日报正文卫生（禁 ID/长 SHA/本机路径/超限条目）",
        description=(
            "检查指定自然日或全部当前日报的正文卫生。存在内部 ID、完整 SHA、本机路径"
            "或「还做了」超限时退出 1；加上 --strict 时结构提示也视为失败。"
        ),
    )
    command.add_argument(
        "--day",
        type=_validate_day,
        metavar="YYYY-MM-DD",
        help="只检查该自然日的日报；省略时检查全部当前日报",
    )
    command.add_argument("--strict", action="store_true", help="将结构与篇幅提示也视为失败")
    command.add_argument("--json", action="store_true", help="以 JSON 输出检查结果")
    command.set_defaults(handler=command_lint)

    command = commands.add_parser(
        "validate",
        help="只读校验全部日报和周期报的命名、frontmatter、状态与权限",
        description=(
            "检查全部当前日报和周期报的文件名、必填 frontmatter、状态与 confirmed_at、"
            "正文、目录/文件权限及 stray 文件。任何问题都以失败退出并指出路径。"
        ),
        epilog="validate 不创建、不修改、不确认任何报告。",
    )
    command.add_argument("--json", action="store_true", help="以 JSON 输出检查范围、问题与 ok 状态")
    command.set_defaults(handler=command_validate)
