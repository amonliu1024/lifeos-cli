"""Public commands for the personal company time ledger."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

from .store import LEAVE_LABELS, CompanyTimeError, parse_day, read_records, set_record


def command_company_time(args: argparse.Namespace) -> None:
    try:
        if args.command == "show":
            record = read_records(args.data_dir).get(args.day)
        else:
            record = set_record(args.data_dir, args.day, start=args.start, end=args.end, leave=args.leave)
    except (CompanyTimeError, OSError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(1) from exc
    fields = [args.day]
    if not record:
        fields.append("未记录")
    else:
        if "leave" in record:
            fields.append(LEAVE_LABELS[record["leave"]])
        if record["started_at"] or record["ended_at"]:
            for key, label in (("started_at", "上班"), ("ended_at", "下班")):
                value = record[key]
                fields.append(f"{label} {value[:16].replace('T', ' ') if value else '未记录'}")
    print("  ".join(fields))


def register_company_time_parser(domains: argparse._SubParsersAction, data_dir: Path) -> None:
    domain = domains.add_parser("company-time", help="查看和记录上下班时间与请假")
    commands = domain.add_subparsers(dest="command", required=True)
    show = commands.add_parser("show", help="查看一天的实际记录")
    write = commands.add_parser("set", help="新增、补记或修改上下班时间与请假")
    for parser in (show, write):
        parser.add_argument("day", type=parse_day, help="归属日期（YYYY-MM-DD，北京时间）")
        parser.set_defaults(handler=command_company_time, data_dir=data_dir)
    write.add_argument("--start", help="上班时间（HH:MM 或 YYYY-MM-DD HH:MM）")
    write.add_argument("--end", help="下班时间；跨天时填写实际日期和时间")
    write.add_argument("--leave", choices=[*LEAVE_LABELS, "none"], help="请假时段：全天、上午、下午，none 撤销请假")
