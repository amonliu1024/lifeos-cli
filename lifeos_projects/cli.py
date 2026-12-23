"""Public ``lab lifeos project`` commands for project manifests and their Cooper entries."""

from __future__ import annotations

import argparse
from datetime import datetime
import json
import sys
from typing import Any

from lifeos_config.core import ConfigError, load_config

from .catalog import discover_projects, init_project
from .cooper import add_resource, delete_resource, list_resources
from .manifest import SCOPES, ProjectManifestError, load_manifest, resolve_manifest_path
from .records import TIMEZONE, project_records


def _emit_catalog(args: Any, *, validation: bool) -> None:
    try:
        catalog = discover_projects(load_config())
    except ConfigError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    payload = catalog.to_dict()
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"项目发现：{len(catalog.active_projects)} 个在用项目 · "
            f"{len(catalog.projects) - len(catalog.active_projects)} 个已归档 · "
            f"{len(catalog.findings)} 个 finding · "
            f"{len(catalog.roots)} 个根目录"
        )
        for project in catalog.projects:
            state = " · 已归档" if project.archived else ""
            print(f"- {project.project_key} · {project.name}{state} · {project.root}")
        for finding in catalog.findings:
            print(f"- [{finding.severity}] {finding.message}")
    if validation and catalog.hard_findings:
        raise SystemExit(1)


def command_discover(args: Any) -> None:
    _emit_catalog(args, validation=False)


def _due_text(request: dict[str, Any]) -> str:
    due = request.get("due")
    if not due:
        return ""
    days = request.get("days_until_due")
    if days is None:
        return f"预计 {due}"
    if days < 0:
        return f"预计 {due}（已过 {-days} 天）"
    if days == 0:
        return f"预计 {due}（今天到期）"
    return f"预计 {due}（剩 {days} 天）"


def command_records(args: Any) -> None:
    try:
        catalog = discover_projects(load_config())
        payload = project_records(
            catalog,
            project_key=args.project,
            reference_date=datetime.now(TIMEZONE).date(),
        )
    except (ConfigError, ProjectManifestError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    requests = payload["requests"]
    progress = payload["progress"]
    projects = payload["projects"]
    print(
        f"项目推进（截至 {payload['as_of']}）：{len(requests)} 条未完成需求"
        f" · {len(progress)} 条推进项 · {len(projects)} 个项目"
    )
    for project in projects:
        if project.get("warning"):
            print(f"! {project['name']}（{project['key']}）：{project['warning']}")
    if requests:
        print("\n未完成需求：")
        for item in requests:
            parts = [item.get("state") or "待核对"]
            due_part = _due_text(item)
            if due_part:
                parts.append(due_part)
            if item.get("warning"):
                parts.append(f"待核对：{item['warning']}")
            print(f"- [{item['project']['name']}] {item['code']} {item['text']} · {' · '.join(parts)}")
    if progress:
        print("\n当前推进：")
        for item in progress:
            suffix = f" · 下一步：{item['next']}" if item.get("next") else ""
            warn = f" · 待核对：{item['warning']}" if item.get("warning") else ""
            print(f"- [{item['project']['name']}] {item['text']}{suffix}{warn}")


def command_init(args: Any) -> None:
    try:
        config = load_config()
        path = init_project(
            discover_projects(config),
            args.path,
            name=args.name,
            project_key=args.key,
            aliases=args.alias,
            scope=args.scope,
        )
        manifest = load_manifest(path)
        found = discover_projects(config).by_key.get(manifest["project_key"])
    except (ConfigError, ProjectManifestError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    discovered = found is not None and path.samefile(found.manifest_path)
    if args.json:
        payload = {"manifest_path": str(path), "discovered": discovered, **manifest}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    key = manifest["project_key"]
    print(f"已创建项目清单：{key} · {manifest['name']} · {manifest['scope']} · {path}")
    if not discovered:
        print(
            "注意：这个目录不在项目发现范围内，LifeOS 还认不到它；"
            "用 lab lifeos config project-root add <稳定上级目录> 加入。"
        )
    print(
        "登记群聊：lab lifeos dchat groups add <群ID> "
        f"--project {key} --description \"群与项目的关系\""
    )


def command_validate(args: Any) -> None:
    if args.all:
        _emit_catalog(args, validation=True)
        return
    path = resolve_manifest_path(args.path)
    try:
        manifest = load_manifest(path)
    except ProjectManifestError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    payload = {"manifest_path": str(path), **manifest}
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(
            f"项目清单有效：{manifest['project_key']} · {manifest['scope']} · {manifest['status']} · "
            f"DChat {len(manifest['sources'].get('dchat', {}).get('groups', []))} · "
            f"Cooper {len(manifest['sources'].get('cooper', {}).get('resources', []))}"
        )


def _emit_resource(args: Any, payload: dict[str, Any], message: str) -> None:
    if args.json:
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    print(message)
    if payload["other_projects"]:
        print(f"同时登记在：{'、'.join(payload['other_projects'])}")


def command_cooper_list(args: Any) -> None:
    try:
        catalog = discover_projects(load_config())
        rows = list_resources(catalog, project_key=args.project, query=args.query)
    except (ConfigError, ProjectManifestError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    findings = [item.to_dict() for item in catalog.hard_findings]
    if args.json:
        payload = {"resources": rows, "total": len(rows), "findings": findings}
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for item in findings:
        print(f"提示：{item['message']}，这部分 Cooper 入口没有列出。", file=sys.stderr)
    for row in rows:
        print(f"{row['name']} · {row['project_key']} · {row['link']}\n  {row['description']}")
    if not rows:
        print("没有符合条件的已登记 Cooper 入口。")


def command_cooper_add(args: Any) -> None:
    try:
        payload = add_resource(
            discover_projects(load_config()),
            args.project,
            link=args.link,
            name=args.name,
            description=args.description,
        )
    except (ConfigError, ProjectManifestError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    _emit_resource(args, payload, f"已登记：{payload['name']} · {payload['link']} → {args.project}")


def command_cooper_delete(args: Any) -> None:
    try:
        payload = delete_resource(
            discover_projects(load_config()), args.project, link=args.link
        )
    except (ConfigError, ProjectManifestError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    _emit_resource(
        args, payload, f"已从 {args.project} 移除：{payload['name']} · {payload['link']}（Cooper 上的内容不受影响）"
    )


def register_project_parser(domains: Any) -> None:
    project = domains.add_parser(
        "project",
        help="创建、校验和发现项目清单，维护项目的 Cooper 入口",
        description=(
            "创建、校验或发现项目根 lifeos-project.json，维护其中的 Cooper 入口；该文件只保存项目身份、在用或归档状态与核心 "
            "DChat/Cooper 资源，进展仍写在项目自己的文档里。"
        ),
    )
    commands = project.add_subparsers(dest="project_command", required=True)
    command = commands.add_parser(
        "init",
        help="在项目目录创建 lifeos-project.json",
        description=(
            "只创建清单这一个文件，状态为在用，群聊与 Cooper 资源为空；不建目录和其他文档。"
            "已有清单、标识或名称与现有项目（含已归档）重复时不写入。"
        ),
    )
    command.add_argument("path", nargs="?", default=".", help="已存在的项目目录，默认当前目录")
    command.add_argument("--name", required=True, help="项目规范名称")
    command.add_argument("--key", help="project_key，小写 kebab-case，默认取目录名；定下后不要再改")
    command.add_argument("--alias", action="append", help="项目别名，可重复")
    command.add_argument("--scope", choices=sorted(SCOPES), default="project", help="默认 project")
    command.add_argument("--json", action="store_true")
    command.set_defaults(handler=command_init)
    command = commands.add_parser(
        "validate",
        help="只读校验 lifeos-project.json",
        description=(
            "PATH 可以是项目目录或 lifeos-project.json；省略时使用当前目录。"
        ),
    )
    command.add_argument("path", nargs="?", default=".")
    command.add_argument("--all", action="store_true", help="校验全部动态发现项目")
    command.add_argument("--json", action="store_true")
    command.set_defaults(handler=command_validate)
    command = commands.add_parser(
        "discover",
        help="动态发现已配置根目录中的项目清单",
    )
    command.add_argument("--json", action="store_true")
    command.set_defaults(handler=command_discover)
    command = commands.add_parser(
        "records",
        help="只读汇总在用项目的未完成需求与 CURRENT 推进项",
        description=(
            "按 Asia/Shanghai 当日日期现读各在用项目的 docs/product/requests.md 与 CURRENT.md，"
            "返回未完成需求（含 days_until_due）与当前推进项；不写入任何文件。"
        ),
    )
    command.add_argument("--project", metavar="KEY", help="只看某个项目")
    command.add_argument("--json", action="store_true")
    command.set_defaults(handler=command_records)

    cooper = commands.add_parser(
        "cooper",
        help="查看、登记或移除项目的 Cooper 核心入口（只写 lifeos-project.json，不改 Cooper）",
    )
    cooper_commands = cooper.add_subparsers(dest="cooper_command", required=True)
    command = cooper_commands.add_parser("list", help="列出已登记的 Cooper 入口和所属项目（只读）")
    command.add_argument("--project", metavar="KEY", help="只看某个项目")
    command.add_argument("--query", metavar="词", help="按名称关键词、资源 ID 或链接筛选")
    command.add_argument("--json", action="store_true")
    command.set_defaults(handler=command_cooper_list)
    command = cooper_commands.add_parser(
        "add",
        help="把一个 Cooper 链接登记到项目",
        description="只检查链接格式和是否重复，不访问 Cooper；链接能否打开、名称是否准确由登记的人核实。",
    )
    command.add_argument("link", metavar="LINK", help="Cooper 链接，请加引号")
    command.add_argument("--project", metavar="KEY", required=True)
    command.add_argument("--name", required=True, help="资源名称")
    command.add_argument("--description", required=True, help="为什么是项目的核心入口，一句话")
    command.add_argument("--json", action="store_true")
    command.set_defaults(handler=command_cooper_add)
    command = cooper_commands.add_parser("delete", help="从一个项目移除 Cooper 入口登记")
    command.add_argument("link", metavar="LINK", help="已登记的完整链接，请加引号")
    command.add_argument("--project", metavar="KEY", required=True)
    command.add_argument("--json", action="store_true")
    command.set_defaults(handler=command_cooper_delete)


__all__ = ["register_project_parser"]
