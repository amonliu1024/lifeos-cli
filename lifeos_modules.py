"""Composition root and static registry for built-in LifeOS command modules.

The root parser, home screen and ``main`` live here so every command domain
(including Work) registers through the same ``CommandModule`` seam. The static
registry keeps code review, packaging and the security boundary visible:
configuration cannot specify import paths or load arbitrary code.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

ROOT_DESCRIPTION = "LifeOS CLI：本地运行的个人工作系统，用子弹笔记的方式记录工作，由 Agent 起草日报和周期复盘。"
ROOT_EPILOG = """领域边界：
  project  创建、校验和发现项目工作区的 lifeos-project.json，维护其中的 Cooper 入口；不改 Cooper，不写 Private Runtime。
  work     个人工作记录（按天记的每一笔：• 待办、– 随记、? 疑问、! 洞见，都可以挂在项目上）；查询与写入都在此域。
  company-time  上班簿，按日期记录个人的上下班时间和请假时段。
  sessions 只读 Agent 应用来源，维护私有派生索引；不写来源日志、Work 或日报。
  git      自动发现本地仓库，归档本人的提交作日报证据；同事的提交用 activity 拉最新代码现查。不改工作区、remote、Work 或日报。
  dchat    只读 p2p / extp2p 私聊与项目清单群聊，维护私有原始证据；不发送消息、修改 DChat 或写 Work。
  calendar 只读 D-Chat 日历日程，维护私有快照与循环会议出席名单；不改日程、不回复邀请、不写 Work。
  reports  日报与周期报的结构和状态；正文由 lifeos Skill 的对应分支维护。
  web      只读本地工作台；只监听回环地址，不写 Work、日报或其它 Runtime。
  push     把 Work 数据、上班簿、报告与本机渲染的只读站点推到私有配置的 SSH 目标。
  backup   在本机另存一份证据库；不离开本机，不改原库。

所有时间窗口使用半开区间 [from, to)；具体参数、默认值和写入边界以对应子命令 --help 为准。"""

HOME_LOGO_LINES = (
    "╭────╴  ╶──╮",
    "│ ╭─────╴  │",
    "│ │ ╭──╮   │",
    "│ │ ╵  ╵ ╷ │",
    "│ ╰──────╯ │",
    "╰──────────╯",
)

HOME_TEMPLATE = """{brand}

常用命令
  lab lifeos work brief --mode current   查看当前工作简报
  lab lifeos work brief --mode monthly   月初盘点
  lab lifeos work entries --live         查看仍在进行中的
  lab lifeos work show ID                查看一条记录的原始内容
  lab lifeos web serve --open            在浏览器打开本地工作台
  lab lifeos push                        把工作台同步到自己的服务器
  lab lifeos work task-add --help        记一条待办
  lab lifeos work note-add --help        记一条随记
  lab lifeos work insight-add --help     留下一条洞见

开始使用
  lab lifeos capabilities                检查本机可用能力
  lab lifeos project discover            发现项目工作区
  lab lifeos project init --help         为新项目创建清单
  lab lifeos --help                      查看所有领域
  lifeos <领域> --help               查看领域内的命令
"""


def render_home(version):
    """Render the terminal adaptation of the layered-O brand mark beside the name and tagline."""

    text_lines = ("", f"LifeOS v{version}", "", "做过的有记录，", "想明白的留下来。", "")
    brand = "\n".join(
        f"{mark}   {text}".rstrip() for mark, text in zip(HOME_LOGO_LINES, text_lines)
    )
    return HOME_TEMPLATE.format(brand=brand)


@dataclass(frozen=True)
class ModuleContext:
    data_dir: Path


@dataclass(frozen=True)
class CommandModule:
    name: str
    register: Callable[[Any, ModuleContext], None]


def _work(domains: Any, context: ModuleContext) -> None:
    del context
    from lifeos_work.cli import register_work_parser

    register_work_parser(domains)


def _config(domains: Any, context: ModuleContext) -> None:
    from lifeos_config.cli import register_config_parser

    register_config_parser(domains)


def _company_time(domains: Any, context: ModuleContext) -> None:
    from lifeos_company_time.cli import register_company_time_parser

    register_company_time_parser(domains, context.data_dir)


def _capabilities(domains: Any, context: ModuleContext) -> None:
    del context
    from lifeos_config.cli import register_capabilities_parser

    register_capabilities_parser(domains)


def _git(domains: Any, context: ModuleContext) -> None:
    from lifeos_git.cli import register_git_parser

    register_git_parser(domains, context.data_dir)


def _dchat(domains: Any, context: ModuleContext) -> None:
    from lifeos_dchat.cli import register_dchat_parser

    register_dchat_parser(domains, context.data_dir)


def _calendar(domains: Any, context: ModuleContext) -> None:
    from lifeos_calendar.cli import register_calendar_parser

    register_calendar_parser(domains, context.data_dir)


def _sessions(domains: Any, context: ModuleContext) -> None:
    from lifeos_sessions.cli import register_sessions_parser

    register_sessions_parser(domains, context.data_dir)


def _reports(domains: Any, context: ModuleContext) -> None:
    from lifeos_reports.cli import register_reports_parser

    register_reports_parser(domains, context.data_dir)


def _project(domains: Any, context: ModuleContext) -> None:
    from lifeos_projects.cli import register_project_parser

    register_project_parser(domains)


def _web(domains: Any, context: ModuleContext) -> None:
    from lifeos_web.cli import register_web_parser

    register_web_parser(domains, context.data_dir)


def _push(domains: Any, context: ModuleContext) -> None:
    from lifeos_mirror.cli import register_push_parser

    register_push_parser(domains, context.data_dir)


def _backup(domains: Any, context: ModuleContext) -> None:
    from lifeos_evidence.cli import register_backup_parser

    register_backup_parser(domains, context.data_dir)


COMMAND_MODULES = (
    CommandModule("work", _work),
    CommandModule("company-time", _company_time),
    CommandModule("config", _config),
    CommandModule("capabilities", _capabilities),
    CommandModule("git", _git),
    CommandModule("dchat", _dchat),
    CommandModule("calendar", _calendar),
    CommandModule("sessions", _sessions),
    CommandModule("reports", _reports),
    CommandModule("project", _project),
    CommandModule("web", _web),
    CommandModule("push", _push),
    CommandModule("backup", _backup),
)


def register_command_modules(domains: Any, data_dir: Path) -> None:
    context = ModuleContext(data_dir=data_dir)
    for module in COMMAND_MODULES:
        module.register(domains, context)


def build_parser(version: str) -> argparse.ArgumentParser:
    """Build the root parser with every registered command domain attached."""

    parser = argparse.ArgumentParser(
        prog="lab lifeos",
        description=ROOT_DESCRIPTION,
        epilog=ROOT_EPILOG,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--version", action="version", version=f"LifeOS v{version}")
    domains = parser.add_subparsers(dest="domain")
    from lifeos_work.config import DATA_DIR

    register_command_modules(domains, DATA_DIR)
    return parser


def main(version: str) -> None:
    """Parse argv and dispatch to the selected domain handler."""

    parser = build_parser(version)
    args = parser.parse_args()
    if args.domain is None:
        print(render_home(version))
        return
    args.handler(args)


__all__ = [
    "COMMAND_MODULES",
    "CommandModule",
    "ModuleContext",
    "build_parser",
    "main",
    "register_command_modules",
    "render_home",
]
