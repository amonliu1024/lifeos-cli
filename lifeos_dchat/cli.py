"""``lab lifeos dchat`` public command composition."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, Sequence

from lifeos_config.core import ConfigError, configure_dchat, load_config
from lifeos_projects.catalog import ProjectCatalog, discover_projects
from lifeos_projects.groups import add_group, delete_group, list_groups, require_project
from lifeos_projects.manifest import ProjectManifestError
from lifeos_projects.registry import dchat_project_rows, project_map_payload
from lifeos_sessions.projects import ProjectMap

from .client import DChatClientError, DwsDChatAdapter
from .core import ALL_SKIPPED_WARNING, DChatError, DChatService, TimeWindow
from .evidence import build_index, build_pack
from .model import GROUP_TYPES, conversation_id, conversation_type
from .store import DChatStore, DChatStoreError


def _fail(message: str) -> None:
    print(f"错误：{message}", file=sys.stderr)
    raise SystemExit(1)


def _emit(args: Any, payload: Dict[str, Any], lines: Sequence[str]) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for line in lines:
        print(line)


def _store(args: Any) -> DChatStore:
    return DChatStore(args.data_dir)


def _project_map(args: Any) -> ProjectMap:
    return ProjectMap.from_dict(project_map_payload(args.data_dir))


def _project_rows(args: Any) -> list[Dict[str, Any]]:
    return dchat_project_rows(args.data_dir)


def _known_projects(args: Any) -> set[str]:
    return {str(item["key"]) for item in _project_map(args).projects}


def _window(args: Any) -> TimeWindow:
    return TimeWindow.from_values(args.from_value, args.to_value)


def command_configure(args: Any) -> None:
    try:
        payload = configure_dchat(args.dws_wrapper)
    except ConfigError as exc:
        _fail(str(exc))
    _emit(args, payload, ["DChat 已配置。" if payload["changed"] else "DChat 配置未变化。"])


def _scan_progress(event: Dict[str, Any]) -> None:
    running = "、".join(
        f"{row['conversation_id']}（{row['elapsed_seconds']:.1f}s）"
        for row in event["running"]
    ) or "无"
    print(
        f"[DChat] 已完成 {event['completed']}/{event['total']} · "
        f"失败 {event['failed']} · 部分缺失 {event['partial']} · "
        f"耗时 {event['elapsed_seconds']:.1f}s · 正在读取 {running}",
        file=sys.stderr, flush=True,
    )


def command_scan(args: Any) -> None:
    try:
        store = _store(args)
        config = load_config(allow_missing=False)
        if not config.dchat.enabled:
            raise ConfigError("DChat 未启用；先运行 lab lifeos dchat configure")
        project_rows = dchat_project_rows(args.data_dir, active_only=True)
        service = DChatService(
            DwsDChatAdapter(str(config.dchat.dws_wrapper)),
            {row["conversation_id"] for row in project_rows},
            limit=args.limit,
        )
        window = _window(args)
        print("[DChat] 正在读取会话目录…", file=sys.stderr, flush=True)
        result = service.scan(window, progress=_scan_progress)
        print("[DChat] 读取结束，正在保存扫描结果…", file=sys.stderr, flush=True)
        payload = store.write_scan(result)
    except (ConfigError, DChatError, DChatStoreError, ValueError) as exc:
        _fail(str(exc))
    summary = payload["summary"]
    if ALL_SKIPPED_WARNING in payload["warnings"]:
        print(
            "[DChat] 会话目录重读后仍显示，窗口开始以来所有会话都没有新消息，所以一条消息都没读。"
            "多半是 D-Chat 还没刷新，不能当成没人说话；稍后重扫同一窗口。",
            file=sys.stderr, flush=True,
        )
    _emit(args, payload, [
        f"{payload['scan_id']} · {payload['status']} · 会话 {summary['conversations_total']} · 消息 {summary['messages']}"
    ])
    if payload["status"] != "complete":
        raise SystemExit(1)


def command_scans(args: Any) -> None:
    try:
        if args.from_value or args.to_value:
            values = _window(args).to_dict()
            rows = _store(args).list_scans(values["from"], values["to"])
        else:
            rows = _store(args).list_scans()
    except (DChatError, DChatStoreError) as exc:
        _fail(str(exc))
    _emit(args, {"scans": rows, "total": len(rows)}, [
        f"{row['scan_id']} · {row['status']} · {row['from_value']} → {row['to_value']}" for row in rows
    ] or ["没有符合条件的 DChat scan。"])


def command_index(args: Any) -> None:
    try:
        window = _window(args)
        start, end = window.query_bounds()
        display_window = window.to_dict()
        project_map = _project_map(args)
        payload = build_index(
            _store(args), start, end, args.conversation,
            source_window=(display_window["from"], display_window["to"]),
            project_rows=_project_rows(args),
        )
        payload["window"] = display_window
        payload["project_catalog"] = project_map.to_dict()["catalog"]
    except (ConfigError, DChatError, DChatStoreError, ProjectManifestError, ValueError) as exc:
        _fail(str(exc))
    _emit(args, payload, [
        f"DChat supporting evidence · 会话 {payload['summary']['conversations']} · 消息 {payload['summary']['messages']}"
    ])


def command_pack(args: Any) -> None:
    try:
        window = _window(args)
        start, end = window.query_bounds()
        display_window = window.to_dict()
        payload = build_pack(
            _store(args), start, end, args.conversation, args.max_bytes,
            source_window=(display_window["from"], display_window["to"]),
        )
        payload["window"] = display_window
    except (DChatError, DChatStoreError, ValueError) as exc:
        _fail(str(exc))
    _emit(args, payload, [
        f"DChat supporting evidence · 原文 {len(payload['messages'])} · 省略 {payload['budget']['omitted_messages']}"
    ])


def command_projects_list(args: Any) -> None:
    try:
        rows = _project_rows(args)
        if args.conversation:
            rows = [row for row in rows if row["conversation_id"] == args.conversation]
    except (ConfigError, ProjectManifestError, ValueError) as exc:
        _fail(str(exc))
    _emit(args, {"projects": rows, "total": len(rows)}, [
        f"{row['conversation_id']} · {'、'.join(row['projects']) or '空集合'}" for row in rows
    ] or ["项目清单中没有匹配的 DChat 群聊关联。"])


def _group_projects(catalog: ProjectCatalog, vid: str) -> list[str]:
    return [
        item["project_key"]
        for row in list_groups(catalog) if row["vid"] == vid
        for item in row["projects"]
    ]


def command_groups_list(args: Any) -> None:
    try:
        catalog = discover_projects()
        rows = list_groups(catalog, project_key=args.project, query=args.query)
    except (ConfigError, ProjectManifestError) as exc:
        _fail(str(exc))
    findings = [item.to_dict() for item in catalog.hard_findings]
    if findings and not args.json:
        for item in findings:
            print(f"提示：{item['message']}，这部分群聊没有列出。", file=sys.stderr)
    lines = []
    for row in rows:
        lines.append(
            f"{' / '.join(row['names'])} · {row['vid']} · "
            f"{'、'.join(item['project_key'] for item in row['projects'])}"
        )
        if args.project:
            lines.extend(
                f"  {item['description']}" for item in row["projects"]
                if item["project_key"] == args.project
            )
    _emit(
        args,
        {"groups": rows, "total": len(rows), "findings": findings},
        lines or [
            "项目已归档，不再采集群聊。"
            if args.project and catalog.by_key[args.project].archived
            else "没有符合条件的已登记群聊。"
        ],
    )


def _live_group(vid: str) -> tuple[DwsDChatAdapter, Dict[str, Any]]:
    """Confirm the VID is a named group the local DChat client can see."""

    config = load_config(allow_missing=False)
    if not config.dchat.enabled:
        raise ConfigError("DChat 未启用；先运行 lab lifeos dchat configure")
    client = DwsDChatAdapter(str(config.dchat.dws_wrapper))
    chat = next((item for item in client.list_chats() if conversation_id(item) == vid), None)
    if chat is None:
        raise DChatError(f"D-Chat 会话目录里没有这个群：{vid}")
    if conversation_type(chat) not in GROUP_TYPES:
        raise DChatError(f"这个会话不是群聊，不能登记到项目：{vid}（{conversation_type(chat)}）")
    if not str(chat.get("name") or "").strip():
        raise DChatError(f"D-Chat 没有返回群名：{vid}")
    return client, dict(chat)


def _backfill(args: Any, client: DwsDChatAdapter, chat: Dict[str, Any]) -> tuple[Dict[str, Any], str]:
    """Collect one group's recent history and describe the outcome in one line."""

    try:
        payload = _store(args).write_backfill(DChatService(client, set()).backfill(chat))
    except DChatStoreError as exc:
        payload = {"status": "failed", "warnings": [str(exc)]}
    if payload["status"] == "complete":
        return payload, (
            f"已补采最近 30 天（{payload['window']['from'][:10]} 起）的消息：共 {payload['messages']} 条，"
            f"新增 {payload['added']} 条。"
        )
    return payload, (
        f"最近 30 天的消息没补全（{'、'.join(payload['warnings'])}）；"
        f"稍后重跑 lab lifeos dchat groups backfill {conversation_id(chat)}"
    )


def command_groups_add(args: Any) -> None:
    try:
        catalog = discover_projects()
        require_project(catalog, args.project)
        shared = _group_projects(catalog, args.vid)
        if args.project in shared:
            raise ProjectManifestError(f"{args.project} 已登记这个群：{args.vid}")
        client, chat = _live_group(args.vid)
        name = str(chat["name"]).strip()
        path = add_group(
            catalog, args.project, vid=args.vid, name=name, description=args.description
        )
    except (ConfigError, DChatClientError, DChatError, ProjectManifestError) as exc:
        _fail(str(exc))
    lines = [f"已登记：{name} · {args.vid} → {args.project}"]
    backfill = None
    if shared:
        lines.append(f"同时登记在：{'、'.join(shared)}，消息已在采集。")
    else:
        backfill, line = _backfill(args, client, chat)
        lines.append(line)
    _emit(args, {
        "vid": args.vid, "name": name, "project_key": args.project,
        "manifest_path": path, "other_projects": shared, "backfill": backfill,
    }, lines)
    if backfill and backfill["status"] != "complete":
        raise SystemExit(1)


def command_groups_backfill(args: Any) -> None:
    try:
        if not _group_projects(discover_projects(), args.vid):
            raise ProjectManifestError(
                f"这个群还没登记到任何项目：{args.vid}；用 lab lifeos dchat groups add 登记时会一并补采"
            )
        client, chat = _live_group(args.vid)
    except (ConfigError, DChatClientError, DChatError, ProjectManifestError) as exc:
        _fail(str(exc))
    backfill, line = _backfill(args, client, chat)
    _emit(args, {"vid": args.vid, "name": chat["name"], "backfill": backfill}, [f"{chat['name']}：{line}"])
    if backfill["status"] != "complete":
        raise SystemExit(1)


def command_groups_delete(args: Any) -> None:
    try:
        catalog = discover_projects()
        removed = delete_group(catalog, args.project, vid=args.vid)
        remaining = [key for key in _group_projects(catalog, args.vid) if key != args.project]
    except (ConfigError, ProjectManifestError) as exc:
        _fail(str(exc))
    _emit(args, {
        "vid": args.vid, "name": removed["name"], "project_key": args.project,
        "description": removed["description"], "other_projects": remaining,
    }, [
        f"已从 {args.project} 移除：{removed['name']} · {args.vid}（已采集的消息保留）",
        f"仍登记在：{'、'.join(remaining)}，继续采集。" if remaining
        else "没有其他项目登记这个群，之后的扫描不再采集它的消息。",
    ])


def command_usage(args: Any) -> None:
    payload = _store(args).usage()
    _emit(args, payload, [
        f"DChat Runtime · {payload['bytes']} bytes · {payload['messages']} 条消息 · {payload['conversations']} 个会话"
    ])


def command_validate(args: Any) -> None:
    findings = []
    try:
        project_map = _project_map(args)
        findings.extend({
            "scope": "project_catalog",
            "problem": item.get("message", "Project Catalog finding"),
        } for item in project_map.catalog_findings if item.get("severity") == "error")
        try:
            config = load_config(allow_missing=False)
            if not config.dchat.enabled:
                findings.append({"scope": "config", "problem": "DChat 未启用"})
        except ConfigError as exc:
            findings.append({"scope": "config", "problem": str(exc)})
        findings.extend(_store(args).validate(None))
    except (ConfigError, DChatStoreError, ProjectManifestError, ValueError) as exc:
        _fail(str(exc))
    payload = {"ok": not findings, "findings": findings}
    _emit(args, payload, ["DChat evidence 校验通过。"] if not findings else [
        f"! {item['scope']}：{item['problem']}" for item in findings
    ])
    if findings:
        raise SystemExit(1)


def _json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="以 JSON 输出")


def _window_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--from", dest="from_value", required=True, help="窗口起点（日期或带时区 ISO）")
    parser.add_argument("--to", dest="to_value", required=True, help="窗口终点（日期或带时区 ISO，不含）")


def register_dchat_parser(domains: Any, data_dir: Path) -> None:
    dchat = domains.add_parser(
        "dchat",
        help="归档 DChat 私聊与项目群聊，提供日报辅助证据",
        description=(
            "结构化类型为 p2p / extp2p 的私聊全部纳入；"
            "群聊只在当前 Project Catalog 的 lifeos-project.json 中声明时读取正文。"
            "原始消息位于 Private Runtime，采集范围与项目关联由同一批项目清单派生。"
        ),
        epilog=(
            "DChat 始终是 supporting evidence，不能单独证明完成、提交、推送、部署或上线。"
            "命令不发送消息、不修改 DChat、不写 Work。"
        ),
    )
    dchat.set_defaults(data_dir=data_dir)
    commands = dchat.add_subparsers(dest="command", required=True)

    command = commands.add_parser("configure", help="配置批准的 dws wrapper（写入）")
    command.add_argument("--dws-wrapper", required=True)
    _json(command)
    command.set_defaults(handler=command_configure)

    command = commands.add_parser("scan", help="读取显式窗口并归档原始消息 revision（写入）")
    _window_arguments(command)
    command.add_argument("--limit", type=int, default=500, help=argparse.SUPPRESS)
    _json(command)
    command.set_defaults(handler=command_scan)

    command = commands.add_parser("scans", help="列出已有 scan（只读）")
    command.add_argument("--from", dest="from_value")
    command.add_argument("--to", dest="to_value")
    _json(command)
    command.set_defaults(handler=command_scans)

    command = commands.add_parser("index", help="读取有界会话活动索引（只读）")
    _window_arguments(command)
    command.add_argument("--conversation")
    _json(command)
    command.set_defaults(handler=command_index)

    command = commands.add_parser("pack", help="读取有字节预算的原始消息包（只读）")
    _window_arguments(command)
    command.add_argument("--conversation")
    command.add_argument("--max-bytes", type=int, default=100_000)
    _json(command)
    command.set_defaults(handler=command_pack)

    projects = commands.add_parser("projects", help="查看由项目清单派生的会话项目关联")
    project_commands = projects.add_subparsers(dest="project_command", required=True)
    command = project_commands.add_parser("list", help="列出项目清单中的群聊关联（只读）")
    command.add_argument("--conversation")
    _json(command)
    command.set_defaults(handler=command_projects_list)

    groups = commands.add_parser(
        "groups",
        help="查看、登记、补采或移除项目群聊（登记写入项目的 lifeos-project.json，不改 DChat）",
    )
    group_commands = groups.add_subparsers(dest="group_command", required=True)
    command = group_commands.add_parser("list", help="列出已登记的群聊和所属项目（只读）")
    command.add_argument("--project", metavar="KEY", help="只看某个项目，并显示群与项目的关系")
    command.add_argument("--query", metavar="词", help="按群名关键词或完整群 ID 筛选")
    _json(command)
    command.set_defaults(handler=command_groups_list)
    command = group_commands.add_parser("add", help="把一个群登记到项目并补采最近 30 天的消息；群名从 DChat 读取")
    command.add_argument("vid", metavar="VID", help="群 ID")
    command.add_argument("--project", metavar="KEY", required=True)
    command.add_argument("--description", required=True, help="群与项目的稳定关系，一句话")
    _json(command)
    command.set_defaults(handler=command_groups_add)
    command = group_commands.add_parser("backfill", help="补采一个已登记群最近 30 天的消息（写入归档）")
    command.add_argument("vid", metavar="VID", help="群 ID")
    _json(command)
    command.set_defaults(handler=command_groups_backfill)
    command = group_commands.add_parser("delete", help="从一个项目移除群聊登记；已采集的消息保留")
    command.add_argument("vid", metavar="VID", help="群 ID")
    command.add_argument("--project", metavar="KEY", required=True)
    _json(command)
    command.set_defaults(handler=command_groups_delete)

    command = commands.add_parser("usage", help="查看 DChat 私有归档占用（只读）")
    _json(command)
    command.set_defaults(handler=command_usage)

    command = commands.add_parser("validate", help="校验权限、revision 与项目引用（只读）")
    _json(command)
    command.set_defaults(handler=command_validate)
