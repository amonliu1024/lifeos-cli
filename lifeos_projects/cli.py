"""Public ``lab lifeos project`` manifest validation command."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Any

from lifeos_config.core import ConfigError, load_config

from .catalog import discover_projects
from .manifest import ProjectManifestError, load_manifest, resolve_manifest_path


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
        help="校验项目工作区的 LifeOS 清单",
        description=(
            "读取项目根 lifeos-project.json；该文件只保存项目身份、在用或归档状态与核心 "
            "DChat/Cooper 资源，进展仍写在项目自己的文档里。"
        ),
    )
    commands = project.add_subparsers(dest="project_command", required=True)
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
