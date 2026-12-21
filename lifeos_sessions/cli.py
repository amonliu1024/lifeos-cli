"""Argument parsing and presentation for the LifeOS sessions domain."""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List

from lifeos_config.core import ConfigError, load_config
from lifeos_projects.manifest import ProjectManifestError
from lifeos_projects.registry import project_map_payload

from .adapters import (
    SESSION_SOURCE_NAMES,
    build_adapters,
    resolve_selected_sources,
)
from .core import SessionError, SessionsService, TimeWindow, canonical_json
from .projects import ProjectMap
from .store import SessionNotFound, SessionsStore, StoreError
from .transcript import DEFAULT_MAX_CHARS, MIN_MAX_CHARS, build_transcript, render_transcript


SOURCES = SESSION_SOURCE_NAMES


def _fail(message: str, exit_code: int = 2) -> None:
    print(f"lifeos: {message}", file=sys.stderr)
    raise SystemExit(exit_code)


def _json(value: Any) -> None:
    print(json.dumps(value, ensure_ascii=False, indent=2))


def _bound_ms(value: str) -> int:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        _fail("时间必须使用带时区的 ISO 8601 格式")
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        _fail("时间必须显式包含时区")
    return int(parsed.astimezone(timezone.utc).timestamp() * 1000)


def _sources(values: Iterable[str]) -> List[str]:
    try:
        enabled = load_config().session_sources
        selected = list(resolve_selected_sources(values, enabled))
        if not selected:
            raise ValueError("没有启用的 Sessions source")
        return selected
    except (ConfigError, ValueError) as exc:
        _fail(str(exc))
    return []


def _includes(values: Iterable[str], selected: Iterable[str]) -> List[str]:
    allowed = set(selected)
    result: List[str] = []
    for value in values:
        source, separator, conversation_id = value.partition(":")
        if not separator or not source or not conversation_id:
            _fail("--include 必须使用 source:conversation-id 格式")
        if source not in SOURCES:
            _fail(f"--include source 必须是 {', '.join(SOURCES)} 之一")
        if source not in allowed:
            _fail("--include source 必须同时出现在 --source 中")
        if value not in result:
            result.append(value)
    return result


def _service(data_dir: Path, selected: Iterable[str]) -> SessionsService:
    return SessionsService(build_adapters(selected), SessionsStore(data_dir))


def command_scan(args: Any) -> None:
    try:
        window = TimeWindow.from_values(args.from_value, args.to_value)
    except (TypeError, ValueError) as exc:
        _fail(str(exc))
    selected = _sources(args.source)
    includes = _includes(args.include, selected)
    try:
        result = _service(args.data_dir, selected).scan(
            window=window,
            sources=selected,
            includes=tuple(includes),
        )
    except (OSError, SessionError, StoreError, ValueError) as exc:
        _fail(str(exc), 1)
    if args.json:
        _json(result)
    else:
        print(f"{result.get('scan_id', 'unknown')} 会话扫描 {result.get('status', 'unknown')}")
        source_results = result.get("sources") or result.get("source_results") or []
        if isinstance(source_results, dict):
            source_results = source_results.values()
        for item in source_results:
            stats = item.get("stats") or {}
            print(
                f"- {item.get('source')}: {item.get('status')}；"
                f"matched {stats.get('matched', 0)}，created {stats.get('created', 0)}，"
                f"reused {stats.get('reused', 0)}，revised {stats.get('revised', 0)}"
            )
    if result.get("status") != "complete":
        raise SystemExit(1)


def command_scans(args: Any) -> None:
    try:
        window = TimeWindow.from_values(args.from_value, args.to_value)
    except (TypeError, ValueError) as exc:
        _fail(str(exc))
    if args.limit < 1:
        _fail("--limit 必须是正整数")
    try:
        scans = SessionsStore(args.data_dir).list_scans(
            window=window,
            status=args.status,
            limit=args.limit,
        )
    except (OSError, SessionError, StoreError, ValueError) as exc:
        _fail(str(exc), 1)
    if args.json:
        _json(scans)
        return
    for item in scans:
        source_statuses = ", ".join(
            f"{source.get('source')}: {source.get('status')}"
            for source in item.get("sources") or []
        ) or "-"
        print(
            f"{item.get('scan_id')} · {item.get('status')} · "
            f"{item.get('created_at')} · {source_statuses}"
        )


def command_rebuild(args: Any) -> None:
    try:
        window = TimeWindow.from_values(args.from_value, args.to_value)
    except (TypeError, ValueError) as exc:
        _fail(str(exc))
    selected = _sources(args.source)
    includes = _includes(args.include, selected)
    configured = set(_sources(["all"]))
    if args.apply and (set(selected) != configured or includes):
        _fail("rebuild --apply 必须同时重扫全部已启用来源，且不能使用 --include")
    service = _service(args.data_dir, selected)
    try:
        result = service.rebuild(
            window,
            sources=selected,
            includes=tuple(includes),
            apply=bool(args.apply),
        )
    except (OSError, SessionError, StoreError, ValueError) as exc:
        _fail(str(exc), 1)
    if args.json:
        _json(result)
    else:
        rebuild = result.get("rebuild") or {}
        mode = "已原子切换" if rebuild.get("applied") else "预演/未切换"
        print(f"全量重建 {mode} · 按天 {len(result.get('scan_ids') or [])} 段扫描 · 扫描 {result.get('status', 'unknown')}")
        carried = rebuild.get("carried_forward") or {}
        for kind, label in (("slices", "Slice"), ("omissions", "空 Turn 记录")):
            counts = carried.get(kind) or {}
            if any(counts.values()):
                print(
                    f"带入既有{label}：窗口外 {counts.get('outside_window', 0)}，"
                    f"来源已不可重扫 {counts.get('source_unavailable', 0)}"
                )
        for error in rebuild.get("validation_errors") or []:
            print(f"! {error}", file=sys.stderr)
    rebuild = result.get("rebuild") or {}
    if (
        result.get("status") == "failed"
        or rebuild.get("validation_errors")
        or rebuild.get("failed_sources")
        or (rebuild.get("apply_requested") and not rebuild.get("applied"))
    ):
        raise SystemExit(1)


def command_list(args: Any) -> None:
    filters: Dict[str, Any] = {}
    for argument, key in (
        (args.source, "source"),
        (args.conversation, "conversation"),
        (args.workspace, "workspace"),
        (args.query, "query"),
        (args.completeness, "content_completeness"),
        (args.adapter_version, "adapter_version"),
        (args.scan, "scan"),
    ):
        if argument is not None:
            filters[key] = argument
    if args.from_value:
        filters["from_ms"] = _bound_ms(args.from_value)
    if args.to_value:
        filters["to_ms"] = _bound_ms(args.to_value)
    if filters.get("from_ms") is not None and filters.get("to_ms") is not None:
        if filters["from_ms"] >= filters["to_ms"]:
            _fail("--from 必须早于 --to")
    store = SessionsStore(args.data_dir)
    try:
        items = store.list_slices(filters)
    except (FileNotFoundError, SessionError, StoreError, ValueError) as exc:
        _fail(str(exc), 1)
    if args.json:
        _json(items)
        return
    for item in items:
        conversation = item.get("conversation") or {}
        title = conversation.get("title") or item.get("title") or "-"
        print(
            f"{item.get('slice_id')}  {item.get('source')}  "
            f"{item.get('started_at')}  {conversation.get('id') or item.get('conversation_id')}  "
            f"{item.get('content_completeness')}  {title}"
        )


def command_show(args: Any) -> None:
    try:
        item = SessionsStore(args.data_dir).show(args.slice_id, args.revision)
    except (FileNotFoundError, SessionNotFound, SessionError, StoreError, ValueError) as exc:
        _fail(str(exc), 1)
    if args.json:
        _json(item)
        return
    conversation = item.get("conversation") or {}
    evidence = item.get("execution_evidence") or {}
    print(f"{item['slice_id']} · {item['source']} · {conversation.get('title') or conversation.get('id')}")
    trimmed = "，引用已裁剪" if item.get("provenance_trimmed") else ""
    print(f"{item['started_at']} → {item['ended_at']} · 内容 {item.get('content_completeness')}{trimmed}")
    for label, key in (("改动文件", "changed_targets"), ("其他目标", "other_targets"),
                       ("验证", "verifications"), ("失败", "failures"),
                       ("用户中断", "user_interrupts")):
        if evidence.get(key):
            print(f"{label}：{'、'.join(evidence[key])}")
    for block in item.get("blocks") or []:
        role = block.get("author_role") or "unknown"
        context = "（上下文）" if block.get("context") else ""
        print(f"\n[{block.get('kind')}] {role}{context}\n{block.get('text', '')}")


def command_validate(args: Any) -> None:
    try:
        errors = SessionsStore(args.data_dir).validate(args.scan)
    except (OSError, StoreError, ValueError) as exc:
        _fail(str(exc), 1)
    if errors:
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        raise SystemExit(1)
    print("LifeOS sessions 证据存储校验通过")


def _mb(value: Any) -> str:
    return f"{int(value) / 1048576:.1f} MB"


def command_usage(args: Any) -> None:
    store = SessionsStore(args.data_dir)
    try:
        report = store.usage()
    except (OSError, StoreError, ValueError) as exc:
        _fail(str(exc), 1)
    if args.json:
        _json(report)
        return
    print(f"{report['db_path']}\n证据库合计 {_mb(report['total_bytes'])}")
    slices = report.get("slices") or {}
    if slices.get("current"):
        print(f"切片 {slices['current']} · {slices['earliest']} → {slices['latest']}")
    for item in report.get("by_source") or []:
        print(f"  {item['source']:<12} {item['slices']}")
    print(f"扫描记录 {report.get('scans', 0)} · 空 Turn 记录 {report.get('omissions', 0)}")


def command_compact(args: Any) -> None:
    store = SessionsStore(args.data_dir)
    try:
        result = store.compact()
    except (OSError, StoreError, ValueError) as exc:
        _fail(str(exc), 1)
    if args.json:
        _json(result)
        return
    print(
        f"证据库 {_mb(result['index_bytes_before'])} → {_mb(result['index_bytes_after'])}"
        f"，回收 {_mb(result['reclaimed_bytes'])}；未删除任何事实"
    )


def _project_map(data_dir: Path) -> ProjectMap:
    try:
        return ProjectMap.from_dict(project_map_payload(data_dir))
    except (ConfigError, ProjectManifestError, ValueError) as exc:
        _fail(str(exc), 1)


def command_projects(args: Any) -> None:
    project_map = _project_map(args.data_dir)
    if args.json:
        _json({"authority": "project-catalog/lifeos-project.json", **project_map.to_dict()})
        return
    print("项目身份：由配置发现根中的 lifeos-project.json 动态派生")
    print(f"一次性会话目录：{'、'.join(project_map.ad_hoc_roots) or '（无）'}")
    print(f"Worktree 根：{'、'.join(project_map.worktree_roots) or '（无）'}")
    if not project_map.projects:
        print("\n当前发现根中没有有效项目清单。")
        return
    print("\n已发现项目：")
    for entry in sorted(project_map.projects, key=lambda item: item["key"]):
        print(f"  {entry['key']}{' · ' + entry['title'] if entry.get('title') else ''}")
        for root_value in entry["roots"]:
            print(f"    {root_value}")


def command_transcript(args: Any) -> None:
    try:
        day = date.fromisoformat(args.day)
    except ValueError:
        _fail("--day 必须是 YYYY-MM-DD")
    if args.offset < 0:
        _fail("--offset 不能为负")
    if args.max_chars < MIN_MAX_CHARS:
        _fail(f"--max-chars 至少为 {MIN_MAX_CHARS}")
    try:
        page = build_transcript(
            SessionsStore(args.data_dir),
            day,
            offset=args.offset,
            max_chars=args.max_chars,
            project_map=_project_map(args.data_dir),
        )
    except (FileNotFoundError, SessionError, StoreError, TypeError, ValueError) as exc:
        _fail(str(exc), 1)
    if args.json:
        sys.stdout.write(canonical_json(page))
    else:
        sys.stdout.write(render_transcript(page))


def register_sessions_parser(domains: Any, data_dir: Path) -> None:
    sessions = domains.add_parser(
        "sessions",
        help="读取 Agent 应用会话来源并维护统一证据库中的会话索引",
        description=(
            "Sessions 只读已启用 Agent 应用会话来源（Codex、Claude Code、SmartWork、"
            "DeepSeek、Pi、AntiGravity），写入统一本地证据库 evidence.sqlite，"
            "不写入来源日志、Work 或日报。"
        ),
        epilog=(
            "窗口使用带时区的 ISO 8601 半开区间 [from, to)：每个 Turn 形成一个 ConversationSlice；"
            "transcript 按自然日输出完整对话稿，list/show 按条件检索或查看单轮完整 Slice。"
            "compact 优化 FTS 与 SQLite 空间但不删任何事实。"
        ),
    )
    sessions.set_defaults(data_dir=data_dir)
    commands = sessions.add_subparsers(dest="command", required=True)

    command = commands.add_parser(
        "scan",
        help="读取来源并写入窗口内的 Slice（Turn 粒度）",
        description=(
            "写入 evidence.sqlite 的会话表，不改来源日志。必须提供带时区 ISO 8601 的"
            "半开窗口 [from, to)；--source 可重复，all 等价于全部已启用 Agent 来源。"
        ),
    )
    command.add_argument(
        "--source", action="append", choices=[*SOURCES, "all"], required=True,
        help=f"可重复；all 展开为全部已启用来源（支持：{', '.join(SOURCES)}）",
    )
    command.add_argument(
        "--from", dest="from_value", required=True, metavar="ISO-8601",
        help="窗口下界（含），必须带时区",
    )
    command.add_argument(
        "--to", dest="to_value", required=True, metavar="ISO-8601",
        help="窗口上界（不含），必须带时区",
    )
    command.add_argument(
        "--include",
        action="append",
        default=[],
        metavar="SOURCE:CONVERSATION-ID",
        help="仅本次扫描限制指定 source 的原生会话；不保存 scope",
    )
    command.add_argument("--json", action="store_true", help="输出扫描结果 JSON")
    command.set_defaults(handler=command_scan)

    command = commands.add_parser(
        "scans",
        help="只读查询已有会话扫描记录",
    )
    command.add_argument("--from", dest="from_value", required=True, metavar="ISO-8601", help="窗口下界（含），必须带时区")
    command.add_argument("--to", dest="to_value", required=True, metavar="ISO-8601", help="窗口上界（不含），必须带时区")
    command.add_argument("--status", choices=("complete", "partial", "failed"), help="只返回指定状态的扫描")
    command.add_argument("--limit", type=int, default=20, help="最多返回的扫描记录数（默认 20）")
    command.add_argument("--json", action="store_true", help="输出扫描记录 JSON")
    command.set_defaults(handler=command_scans)

    command = commands.add_parser(
        "rebuild",
        help="全量重扫到临时库；默认预演，--apply 才原子替换会话表",
        description=(
            "从来源文件重建临时证据库并校验，窗口外及来源已轮换的历史记录原样带入；"
            "--apply 成功后在事务内原子替换 evidence.sqlite 的会话表，不影响其他证据域。"
        ),
    )
    command.add_argument(
        "--source", action="append", choices=[*SOURCES, "all"], required=True,
        help=f"可重复；all 展开为全部已启用来源（支持：{', '.join(SOURCES)}）；--apply 要求全量",
    )
    command.add_argument("--from", dest="from_value", required=True, metavar="ISO-8601", help="窗口下界（含），必须带时区")
    command.add_argument("--to", dest="to_value", required=True, metavar="ISO-8601", help="窗口上界（不含），必须带时区")
    command.add_argument("--include", action="append", default=[], metavar="SOURCE:CONVERSATION-ID", help="仅本次重建限制指定 source；与 --apply 互斥")
    command.add_argument("--apply", action="store_true", help="校验通过后原子替换当前会话表")
    command.add_argument("--json", action="store_true", help="输出重建结果 JSON")
    command.set_defaults(handler=command_rebuild)

    command = commands.add_parser(
        "list",
        help="只读查询 Slice（一个 Agent Turn），支持极轻量全文搜索",
    )
    command.add_argument("--from", dest="from_value", metavar="ISO-8601", help="窗口下界（含），必须带时区")
    command.add_argument("--to", dest="to_value", metavar="ISO-8601", help="窗口上界（不含），必须带时区")
    command.add_argument("--source", choices=SOURCES, help="限定来源")
    command.add_argument("--conversation", metavar="CONVERSATION-ID", help="限定会话")
    command.add_argument("--workspace", metavar="PATH", help="限定 workspace 路径")
    command.add_argument("--query", metavar="TEXT", help="全文索引关键词")
    command.add_argument("--completeness", choices=("complete", "partial", "truncated"), help="限定 content_completeness")
    command.add_argument("--adapter-version", metavar="VERSION", help="限定采集 Adapter 版本")
    command.add_argument("--scan", metavar="SCAN-ID", help="限定某次扫描的时间窗口")
    command.add_argument("--json", action="store_true", help="输出 Slice 元数据 JSON")
    command.set_defaults(handler=command_list)

    command = commands.add_parser(
        "show",
        help="只读查看单个 Slice（单个 Agent Turn）的完整正文与动作证据",
    )
    command.add_argument("slice_id", metavar="SLICE-ID", help="Slice 稳定 ID")
    command.add_argument("--revision", metavar="REVISION", help="可选：核对指定内容哈希")
    command.add_argument("--json", action="store_true", help="输出完整 Slice JSON")
    command.set_defaults(handler=command_show)

    command = commands.add_parser("validate", help="只读校验 evidence.sqlite 权限与完整性")
    command.add_argument("--scan", metavar="SCAN-ID", help="校验指定 scan_id 是否存在")
    command.set_defaults(handler=command_validate)

    command = commands.add_parser("usage", help="只读报告 evidence.sqlite 占用与会话计数")
    command.add_argument("--json", action="store_true", help="输出占用报告 JSON")
    command.set_defaults(handler=command_usage)

    command = commands.add_parser("compact", help="优化 FTS 与 SQLite 空间；不删除任何事实")
    command.add_argument("--json", action="store_true", help="输出压缩前后占用 JSON")
    command.set_defaults(handler=command_compact)

    command = commands.add_parser("projects", help="查看由项目清单派生的 workspace→project 身份映射")
    command.add_argument("--json", action="store_true", help="输出派生映射 JSON")
    command.set_defaults(handler=command_projects)

    command = commands.add_parser(
        "transcript",
        help="只读输出某个自然日的完整对话稿，按会话分组、分页不丢轮次",
        description=(
            "覆盖当天（Asia/Shanghai）全部 Slice，不抽样：每轮给出本人说的话全文、中断、"
            "最终答复开头、动作清单与时间。跨零点的一轮在两天里都会出现。只读 evidence.sqlite，不回源。"
        ),
    )
    command.add_argument("--day", required=True, metavar="YYYY-MM-DD", help="目标自然日（Asia/Shanghai）")
    command.add_argument("--offset", type=int, default=0, metavar="N", help="从第几轮之后开始（默认 0）")
    command.add_argument(
        "--max-chars", type=int, default=DEFAULT_MAX_CHARS, metavar="CHARS",
        help=f"每页对话正文的字数上限（默认 {DEFAULT_MAX_CHARS}）",
    )
    command.add_argument("--json", action="store_true", help="输出当前页 JSON")
    command.set_defaults(handler=command_transcript)
