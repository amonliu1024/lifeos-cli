"""``lab lifeos backup`` public command composition."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from .backup import create_backup
from .db import EvidenceDBError


DEFAULT_DIRECTORY = Path("~/Backups/amon-lab/lifeos")


def _days(value: str) -> int:
    try:
        days = int(value)
    except ValueError:
        days = 0
    if days < 1:
        raise argparse.ArgumentTypeError("须为不小于 1 的整数")
    return days


def command_backup(args: Any) -> None:
    try:
        result = create_backup(
            args.data_dir, args.to.expanduser(), if_older_days=args.if_older
        )
    except EvidenceDBError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    if args.json:
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return
    if not result["created"]:
        print(f"最近一份备份还不满 {args.if_older} 天，这次不备：{result['path']}")
        return
    print(
        f"备份完成并通过检查：会话 {result['session_turns']} 轮、聊天 {result['dchat_messages']} 条，"
        f"{result['bytes'] / 1_000_000:.0f} MB → {result['path']}"
    )
    if result["removed"]:
        print(f"已清理旧备份 {len(result['removed'])} 份")
    if result["fewer_than"]:
        print(f"注意：这一份的记录比 {result['fewer_than']} 少，那一份会一直保留；请先查清原因")


def register_backup_parser(domains: argparse._SubParsersAction, data_dir: Path) -> None:
    command = domains.add_parser(
        "backup",
        help="在本机另存一份证据库（会话、聊天、提交与日程）",
        description=(
            "把 evidence.sqlite 复制成一份通过完整性检查的单文件备份，再清理旧备份："
            "保留最近两份，以及会话或聊天记录最全的一份。备份与原库一样只留在本机。"
        ),
        epilog="Work、上班簿与报告由 lab lifeos push 镜像，不在这份备份里。",
    )
    command.add_argument(
        "--to",
        type=Path,
        default=DEFAULT_DIRECTORY,
        metavar="DIR",
        help=f"存放备份的目录（默认 {DEFAULT_DIRECTORY}）",
    )
    command.add_argument(
        "--if-older",
        type=_days,
        metavar="DAYS",
        help="最近一份备份满这么多天才备，否则跳过",
    )
    command.add_argument("--json", action="store_true", help="以 JSON 输出结果")
    command.set_defaults(handler=command_backup, data_dir=data_dir)


__all__ = ["register_backup_parser"]
