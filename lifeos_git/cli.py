"""``lab lifeos git`` -- local Git commit evidence for Daily."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from lifeos_config.core import ConfigError
from lifeos_projects.catalog import ProjectCatalog, discover_projects

from .activity import read_activity
from .core import GitEvidenceError, GitScanner, GitWindow, own_emails
from .repositories import collected_repositories, discovered_repositories
from .store import GitStore, GitStoreError


def _fail(message: str) -> None:
    print(f"错误：{message}", file=sys.stderr)
    raise SystemExit(1)


def _emit(args: Any, payload: Dict[str, Any], lines: Sequence[str]) -> None:
    if getattr(args, "json", False):
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    for line in lines:
        print(line)


def _store(args: Any) -> GitStore:
    return GitStore(args.data_dir)


def _catalog() -> ProjectCatalog:
    try:
        return discover_projects()
    except ConfigError as exc:
        _fail(str(exc))


def command_repos_list(args: Any) -> None:
    try:
        rows = [item.to_dict() for item in discovered_repositories(_catalog())]
    except (GitEvidenceError, ValueError) as exc:
        _fail(str(exc))
    _emit(
        args,
        {"repositories": rows, "total": len(rows)},
        [
            f"{item['key']} · {item['project_key']}"
            f"{' · 项目已归档，不采集' if item['archived'] else ''} · {item['root']}"
            for item in rows
        ] or ["项目目录下没有 Git 仓库。"],
    )


def command_scan(args: Any) -> None:
    try:
        window = GitWindow.from_values(args.from_value, args.to_value)
        catalog = _catalog()
        repositories = collected_repositories(catalog, args.repo_keys)
        mine = own_emails(catalog.repositories)
        if repositories and not mine:
            _fail("所有仓库都没有配置 user.email，分不出哪些是本人提交")
        payload = _store(args).write_scan(GitScanner().scan(repositories, window, mine))
    except (GitEvidenceError, GitStoreError, ValueError) as exc:
        _fail(str(exc))
    summary = payload["summary"]
    _emit(
        args,
        payload,
        [
            f"{payload['scan_id']} · {payload['status']} · 仓库 {summary['repos_total']}"
            f" · 提交 {summary['commits']}"
        ],
    )
    if payload["status"] != "complete":
        raise SystemExit(1)


def command_list(args: Any) -> None:
    try:
        if (args.from_value is None) != (args.to_value is None):
            _fail("--from 与 --to 必须同时提供")
        window = (
            GitWindow.from_values(args.from_value, args.to_value).to_dict()
            if args.from_value and args.to_value
            else None
        )
        commits = _store(args).query_commits(
            window["from"] if window else None,
            window["to"] if window else None,
            project_key=args.project,
            repo_key=args.repo_key,
        )
    except (GitEvidenceError, GitStoreError, ValueError) as exc:
        _fail(str(exc))
    payload = {
        "window": window,
        "total": len(commits),
        "commits": commits,
    }
    lines = [
        f"{item['committed_at']} · {item['repo_key']} · {item['sha'][:8]} · "
        f"{item['commit_message'].splitlines()[0]}"
        for item in commits
    ] or ["没有符合条件的 Git 提交。"]
    _emit(args, payload, lines)


FRESHNESS_LABELS = {
    "fetched": "刚拉取，代码更新到 {updated_to}",
    "not_fetched": "没有拉取，代码停在 {updated_to}",
    "fetch_failed": "拉取失败，代码停在 {updated_to}：{error}",
    "local_only": "没有远端，只有本机的提交",
    "unreadable": "读取失败：{error}",
}


def _activity_lines(payload: Dict[str, Any]) -> List[str]:
    if not payload["repositories"]:
        return [f"{payload['project_key']} 的目录下没有代码仓。"]
    lines = ["代码更新情况："]
    for row in payload["repositories"]:
        label = FRESHNESS_LABELS[row["freshness"]].format(
            updated_to=row["updated_to"] or "不明时间（没有成功拉取的记录）",
            error=row["error"],
        )
        lines.append(f"- {row['repo_key']} · 提交 {row['commits']} · {label}")
    failed = payload["summary"]["repos_failed"]
    if failed:
        lines.append(f"! 有 {failed} 个仓不是最新代码，不能据此判断没有新提交。")
    if not payload["commits"]:
        lines += ["", "已有代码里，这段时间没有提交。" if failed else "这段时间没有提交。"]
        return lines
    names = [item["author"] for item in payload["authors"]]
    lines += ["", "按人汇总："]
    lines += [
        f"- {item['author']}{'（' + item['author_email'] + '）' if names.count(item['author']) > 1 else ''}"
        f" · {item['commits']} 次 · 最近 {item['last_committed_at']}"
        f" · {'、'.join(item['repositories'])}"
        for item in payload["authors"]
    ]
    lines += ["", "提交："]
    lines += [
        f"{item['committed_at']} · {item['author']} · {'、'.join(item['repositories'])}"
        f" · {item['sha'][:8]} · {(item['commit_message'].splitlines() or ['（无说明）'])[0]}"
        for item in payload["commits"]
    ]
    return lines


def command_activity(args: Any) -> None:
    catalog = _catalog()
    try:
        window = GitWindow.from_values(args.from_value, args.to_value)
        repositories = discovered_repositories(catalog)
    except (GitEvidenceError, ValueError) as exc:
        _fail(str(exc))
    project = catalog.by_key.get(args.project)
    if project is None:
        _fail(f"找不到这个项目：{args.project}；用 lab lifeos project discover 查看现有项目")
    payload = {
        "project_key": project.project_key,
        **read_activity(
            [item for item in repositories if Path(item.root).is_relative_to(project.root)],
            window,
            fetch=not args.no_fetch,
        ),
    }
    _emit(args, payload, _activity_lines(payload))
    if not payload["complete"]:
        raise SystemExit(1)


def command_scans(args: Any) -> None:
    try:
        if (args.from_value is None) != (args.to_value is None):
            _fail("--from 与 --to 必须同时提供")
        if args.from_value and args.to_value:
            window = GitWindow.from_values(args.from_value, args.to_value).to_dict()
            rows = _store(args).list_scans(window["from"], window["to"])
        else:
            rows = _store(args).list_scans()
    except (GitEvidenceError, GitStoreError) as exc:
        _fail(str(exc))
    _emit(
        args,
        {"scans": rows, "total": len(rows)},
        [
            f"{row.get('scan_id')} · {row.get('status', 'invalid')}"
            f" · 提交 {((row.get('summary') or {}).get('commits', '?'))}"
            for row in rows
        ] or ["没有符合条件的 Git scan。"],
    )


def command_show(args: Any) -> None:
    try:
        payload = _store(args).read_scan(args.scan_id)
    except GitStoreError as exc:
        _fail(str(exc))
    _emit(
        args,
        payload,
        [
            f"{payload['scan_id']} · {payload['status']} · "
            f"窗口 {payload['window']['from']} → {payload['window']['to']}",
            *[
                f"  {repository['repo_key']} · 提交 {len(repository['commits'])}"
                for repository in payload["repositories"]
            ],
        ],
    )


def command_validate(args: Any) -> None:
    store = _store(args)
    try:
        findings = store.validate(args.scan_id)
    except GitStoreError as exc:
        _fail(str(exc))
    catalog = _catalog()
    findings.extend(
        {"scope": "project_catalog", "problem": item.message}
        for item in catalog.hard_findings
    )
    if catalog.complete:
        findings.extend(
            {"scope": f"repo:{item.key}", "problem": item.problem}
            for item in collected_repositories(catalog)
            if item.problem
        )
    payload = {"ok": not findings, "findings": findings}
    _emit(
        args,
        payload,
        ["Git evidence 校验通过。"] if not findings else [
            f"! {item['scope']}：{item['problem']}" for item in findings
        ],
    )
    if findings:
        raise SystemExit(1)


def _add_json(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--json", action="store_true", help="以 JSON 输出")


def register_git_parser(domains: Any, data_dir: Path) -> None:
    git = domains.add_parser(
        "git",
        help="读取本地 Git 提交作为日报辅助证据",
        description=(
            "自动发现项目目录下的 Git 仓库，把本人的提交归档进统一本地证据库；"
            "同事的提交用 activity 拉最新代码现查，不归档。不写 Work。"
        ),
        epilog=(
            "仓库不需要登记，名字就是目录名；已归档项目的仓库不再采集。"
            "scan 只读本地历史，任一仓库配置过的 user.email 都算本人，写入去重提交与扫描记录；"
            "提交只证明 commit 阶段，不能推出测试、推送或部署状态。"
        ),
    )
    git.set_defaults(data_dir=data_dir)
    commands = git.add_subparsers(dest="command", required=True)

    repos = commands.add_parser("repos", help="查看自动发现的本地 Git 仓库（只读）")
    repos.set_defaults(command_group="repos")
    repo_commands = repos.add_subparsers(dest="repo_command", required=True)

    command = repo_commands.add_parser("list", help="列出发现的仓库、所属项目和是否采集")
    _add_json(command)
    command.set_defaults(handler=command_repos_list)

    command = commands.add_parser(
        "scan", help="扫描窗口内本人的提交并写入统一本地证据库"
    )
    command.add_argument("--from", dest="from_value", required=True, help="窗口起点（YYYY-MM-DD 或带时区 ISO）")
    command.add_argument("--to", dest="to_value", required=True, help="窗口终点（YYYY-MM-DD 或带时区 ISO）")
    command.add_argument("--repo-key", dest="repo_keys", action="append", default=[], help="只扫描指定仓库；可重复")
    _add_json(command)
    command.set_defaults(handler=command_scan)

    command = commands.add_parser("list", help="按时间窗口或项目直接列出已归档提交（只读）")
    command.add_argument("--from", dest="from_value", help="窗口起点（YYYY-MM-DD 或带时区 ISO）")
    command.add_argument("--to", dest="to_value", help="窗口终点（YYYY-MM-DD 或带时区 ISO）")
    command.add_argument("--project", help="按 project_key 过滤")
    command.add_argument("--repo-key", dest="repo_key", help="按 repo_key 过滤")
    _add_json(command)
    command.set_defaults(handler=command_list)

    command = commands.add_parser(
        "activity",
        help="拉取最新代码，列出一个项目里所有人的提交（不归档）",
        description=(
            "核对进度时用：先对项目目录下的每个仓库执行 git fetch，再列出窗口内所有人的提交，"
            "并注明每个仓库的代码更新到何时。不改工作区和本地分支，不写证据库。"
            "有仓库拉取失败时照常列出已有提交、标明失败，并以退出码 1 结束。"
        ),
    )
    command.add_argument("--project", required=True, metavar="KEY", help="项目的 project_key；项目群包含其下所有子项目")
    command.add_argument("--from", dest="from_value", required=True, help="窗口起点（YYYY-MM-DD 或带时区 ISO）")
    command.add_argument("--to", dest="to_value", required=True, help="窗口终点，不含（YYYY-MM-DD 或带时区 ISO）")
    command.add_argument("--no-fetch", action="store_true", help="不拉取，只看本机已有的代码")
    _add_json(command)
    command.set_defaults(handler=command_activity)

    command = commands.add_parser("scans", help="列出已写入的 Git 扫描记录")
    command.add_argument("--from", dest="from_value", help="精确窗口起点")
    command.add_argument("--to", dest="to_value", help="精确窗口终点")
    _add_json(command)
    command.set_defaults(handler=command_scans)

    command = commands.add_parser("show", help="按 scan_id 查看该次扫描摘要及窗口内提交")
    command.add_argument("scan_id")
    _add_json(command)
    command.set_defaults(handler=command_show)

    command = commands.add_parser("validate", help="校验仓库发现与 Git 证据库")
    command.add_argument("--scan", dest="scan_id", help="校验指定 scan_id 是否存在")
    _add_json(command)
    command.set_defaults(handler=command_validate)
