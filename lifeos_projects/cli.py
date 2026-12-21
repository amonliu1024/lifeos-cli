"""Public ``lab lifeos project`` commands: create, validate and discover manifests."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from lifeos_config.core import ConfigError, load_config

from .catalog import discover_projects, init_project
from .manifest import SCOPES, ProjectManifestError, load_manifest, resolve_manifest_path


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


def register_project_parser(domains: Any) -> None:
    project = domains.add_parser(
        "project",
        help="创建、校验和发现项目工作区的 LifeOS 清单",
        description=(
            "创建、校验或发现项目根 lifeos-project.json；该文件只保存项目身份、在用或归档状态与核心 "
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

__all__ = ["register_project_parser"]
