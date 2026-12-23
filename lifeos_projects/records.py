"""Read-only view of the requests and progress each active project keeps in its own files.

``docs/product/requests.md`` and ``CURRENT.md`` stay the only place these facts
live. Only the structure the workspace needs is interpreted: headings, 状态,
完成日期, 下一步 and the link between a progress item and its request. Other
fields pass through as written. Anything unrecognised becomes a ``warning`` on
that one project or item, never a guess and never a reason to hide the rest.
"""

from __future__ import annotations

import re
from datetime import date, datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from .catalog import CatalogProject, ProjectCatalog
from .groups import require_project

TIMEZONE = ZoneInfo("Asia/Shanghai")

CURRENT_NAME = "CURRENT.md"
REQUESTS_NAME = "docs/product/requests.md"
OPEN_STATES = ("推进中", "已接", "待定")
CLOSED_STATES = ("已完成", "不接")

_LINK = r"\[[^\]]*\]\([^)]*\)"
_FIELD = re.compile(r"^- \*\*([^*]+)\*\*：\s*(.*)$")
_PROGRESS = re.compile(r"^## 当前推进[ \t]*\n(.*?)(?=^## |\Z)", re.S | re.M)
_NO_PROGRESS = re.compile(r"(当前)?无")
_REQUEST_LINK = re.compile(r"\]\((?:\./)?docs/product/requests\.md#re(\d+)(?=[-)])", re.I)
_PLATFORM_LINK = re.compile(r"([^·\[\]]*)\[([^\]]+)\]\((https://[^)\s]+)\)")
# 单独成句或放在括号里的链接只是出处，不进正文；写在句子里的链接留下文字。
_SOURCE_SENTENCE = re.compile(rf"(?<=[。；）])\s*{_LINK}(?:\s*·\s*{_LINK})*\s*(?:。|$)", re.M)
_SOURCE_NOTE = re.compile(rf"（{_LINK}(?:\s*[·、，]\s*{_LINK})*）")


def _plain(value: str) -> str:
    return re.sub(r"[`*]", "", re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", value)).strip()


def _prose(value: str) -> str:
    return _plain(_SOURCE_NOTE.sub("", _SOURCE_SENTENCE.sub("", value)))


def _fields(block: str) -> list[tuple[str, str]]:
    """Return raw ``(name, value)`` pairs; text outside any field is kept as 原文."""

    fields: list[tuple[str, str]] = []
    for line in block.splitlines()[1:]:
        matched = _FIELD.match(line)
        if matched:
            fields.append((matched[1].strip(), matched[2].strip()))
        elif line.strip():
            name, value = fields.pop() if fields else ("原文", "")
            fields.append((name, f"{value}\n{line.strip()}".strip()))
    return fields


def _shown(fields: list[tuple[str, str]], hidden: tuple[str, ...]) -> list[dict[str, str]]:
    shown = [{"name": name, "text": _prose(value)} for name, value in fields if name not in hidden]
    return [field for field in shown if field["text"]]


def _progress(text: str) -> tuple[list[dict[str, Any]], str | None]:
    section = _PROGRESS.search(text)
    if section is None:
        return [], "CURRENT.md 里找不到「当前推进」"
    intro, *blocks = re.split(r"^### ", section[1], flags=re.M)
    if not blocks:
        return [], None if _NO_PROGRESS.match(intro.strip()) else "「当前推进」不是按条目写的"
    items = []
    for block in blocks:
        fields = _fields(block)
        next_step = _prose(dict(fields).get("下一步", ""))
        linked = _REQUEST_LINK.findall(" ".join(value for _name, value in fields))
        items.append({
            "kind": "progress",
            "text": _plain(block.splitlines()[0]),
            "next": next_step,
            "warning": None if next_step else "缺「下一步」",
            "fields": _shown(fields, ("来源",)),
            "codes": [f"Re{number}" for number in dict.fromkeys(linked)],
        })
    return items, None


def _due(value: str) -> str | None:
    matched = re.match(r"\d{4}-\d{2}-\d{2}", value)
    try:
        return date.fromisoformat(matched[0]).isoformat() if matched else None
    except ValueError:
        return None


def _requests(text: str) -> list[dict[str, Any]]:
    requests = []
    for block in re.split(r"^## (?=Re\d)", text, flags=re.M)[1:]:
        code, _space, title = block.splitlines()[0].partition(" ")
        fields = _fields(block)
        values = dict(fields)
        state = values.get("状态", "")
        if state in CLOSED_STATES:
            continue
        due_text = values.get("完成日期", "")
        due = _due(due_text)
        warning = None
        if state not in OPEN_STATES:
            warning = f"状态写的是「{_plain(state)}」" if state else "缺「状态」"
        elif due_text and due is None:
            warning = f"完成日期写的是「{_plain(due_text)}」"
        requests.append({
            "kind": "request",
            "code": code,
            "text": _plain(title),
            "state": state if state in OPEN_STATES else None,
            "due": due,
            "warning": warning,
            "links": [
                {"label": label.strip(), "text": name, "url": url}
                for label, name, url in _PLATFORM_LINK.findall(values.get("需求平台单号", ""))
            ],
            "fields": _shown(fields, ("状态", "完成日期", "需求平台单号", "方案与记录")),
        })
    return requests


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None


def _project(project: CatalogProject) -> tuple[list[dict[str, Any]], list[dict[str, Any]], str | None]:
    root = Path(project.root)
    items: list[dict[str, Any]] = []
    requests: list[dict[str, Any]] = []
    warnings = []
    for name in (CURRENT_NAME, REQUESTS_NAME):
        try:
            text = _read(root / name)
        except (OSError, UnicodeError):
            warnings.append(f"{Path(name).name} 无法读取")
            continue
        if text is None:
            continue
        if name == CURRENT_NAME:
            items, warning = _progress(text)
            if warning:
                warnings.append(warning)
        else:
            requests = _requests(text)

    identity = {"key": project.project_key, "name": project.name}
    by_code: dict[str, dict[str, Any]] = {}
    for request in requests:
        request.update(id=f"request:{project.project_key}/{request['code']}", project=identity, progress=[], next="")
        by_code.setdefault(request["code"], request)
    for index, item in enumerate(items):
        linked = [by_code[code] for code in item.pop("codes") if code in by_code]
        item.update(
            id=f"progress:{project.project_key}/{index}",
            project=identity,
            requests=[{"id": request["id"], "code": request["code"]} for request in linked],
        )
        for request in linked:
            request["progress"].append(item["id"])
            request["next"] = request["next"] or item["next"]
    return requests, items, "；".join(warnings) or None


def project_records(
    catalog: ProjectCatalog,
    *,
    project_key: str | None = None,
    reference_date: date | None = None,
) -> dict[str, Any]:
    """Collect unfinished requests and progress items of active projects.

    ``projects`` lists the projects with progress or a problem to show, problems
    first, then by number of items. When ``reference_date`` is given, each
    request also carries ``days_until_due`` and the payload records ``as_of``.
    """

    if project_key:
        require_project(catalog, project_key)
    requests: list[dict[str, Any]] = []
    progress: list[dict[str, Any]] = []
    projects = []
    for project in catalog.active_projects:
        if project_key and project.project_key != project_key:
            continue
        project_requests, items, warning = _project(project)
        requests += project_requests
        progress += items
        if items or warning:
            projects.append((not warning, -len(items), {
                "key": project.project_key, "name": project.name, "warning": warning,
            }))
    projects.sort(key=lambda row: row[:2])
    payload: dict[str, Any] = {
        "requests": requests,
        "progress": progress,
        "projects": [row[2] for row in projects],
    }
    if reference_date is not None:
        payload["as_of"] = reference_date.isoformat()
        for request in requests:
            due = request.get("due")
            request["days_until_due"] = (
                (date.fromisoformat(due) - reference_date).days if due else None
            )
    return payload


__all__ = ["CURRENT_NAME", "REQUESTS_NAME", "TIMEZONE", "project_records"]
