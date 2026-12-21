"""Filesystem layout, frontmatter and state rules for LifeOS reports.

The frontmatter is a deliberately small subset of YAML -- flat scalars and
lists of strings -- so it can be parsed by this module without a third-party
dependency, and so a malformed report fails loudly instead of being half
understood.  Everything a machine needs lives up here; the body below stays
plain prose with no identifiers in it.
"""

from __future__ import annotations

import contextlib
import fcntl
import os
import re
import stat
import tempfile
from datetime import date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Callable, Dict, Iterator, List, Optional, Tuple
from zoneinfo import ZoneInfo

from lifeos_sessions.activity_ids import ACTIVITY_ID


TIMEZONE = ZoneInfo("Asia/Shanghai")
DAILY_DIRNAME = "daily"
PERIODIC_DIRNAME = "periodic"
DIR_MODE = 0o700
FILE_MODE = 0o600
DAILY_STATUSES = ("draft", "recorded", "confirmed")
PERIODIC_STATUSES = ("draft", "confirmed")
# A settled daily may be read by every consumer.  New days settle as recorded;
# confirmed only remains on days settled before the daily became a memory.
SETTLED_STATUSES = ("recorded", "confirmed")
GIT_SCAN_ID = re.compile(r"^GITSCAN-[0-9]{8}T[0-9]{6}[+-][0-9]{4}-[0-9a-f]{8}$")
GIT_COMMIT_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*@[0-9a-f]{40}$")
CALENDAR_SCAN_ID = re.compile(r"^CALSCAN-[0-9]{8}T[0-9]{6}[+-][0-9]{4}-[0-9a-f]{8}$")
CALENDAR_EVENT_ID = re.compile(r"^CAL-[0-9a-f]{12}$")

SCALAR_KEYS = (
    "day",
    "period",
    "period_type",
    "status",
    "generated_at",
    "recorded_at",
    "confirmed_at",
    "window",
    "git_scan_id",
    "calendar_scan_id",
)
COUNT_KEYS = (
    "sessions_activities",
    "sessions_partial",
    "sessions_interrupted",
    "sessions_omitted",
    "work_events",
    "user_notes",
    "unresolved",
    "git_commits",
    "calendar_events",
)
LIST_KEYS = (
    "activity_ids",
    "work_event_ids",
    "git_commit_ids",
    "calendar_event_ids",
)
FIELD_ORDER = SCALAR_KEYS + COUNT_KEYS + LIST_KEYS
REQUIRED_KEYS = (
    "day",
    "status",
    "generated_at",
    "window",
    "sessions_activities",
    "sessions_partial",
    "sessions_interrupted",
    "sessions_omitted",
    "work_events",
    "user_notes",
    "unresolved",
    "activity_ids",
    "work_event_ids",
)

DAY_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")
SUPERSEDED_NAME = re.compile(r"^(\d{4}-\d{2}-\d{2})\.superseded-[^/]+\.md$")
PERIOD_NAME = re.compile(
    r"^(\d{4}(?:-W\d{2}|-\d{2}|-Q[1-4]|-H[12])?)\.md$"
)
PERIOD_SUPERSEDED_NAME = re.compile(
    r"^(\d{4}(?:-W\d{2}|-\d{2}|-Q[1-4]|-H[12])?)\.superseded-[^/]+\.md$"
)
KEY_LINE = re.compile(r"^([a-z][a-z0-9_]*):[ \t]*(.*)$")
LIST_ITEM = re.compile(r"^[ \t]+-[ \t]+(.*)$")

SKELETON_BODY = (
    "<!-- 正文由 lifeos skill 的 Daily 分支写入。 -->\n"
)
PERIODIC_SKELETON_BODY = (
    "<!-- 正文由 lifeos skill 的 Periodic 分支基于本周期已落定的日报写入。 -->\n"
)


class ReportError(RuntimeError):
    """Raised when a report cannot be located, parsed or safely replaced."""


def daily_dir(reports_root: Path) -> Path:
    return reports_root / DAILY_DIRNAME


def periodic_dir(reports_root: Path) -> Path:
    return reports_root / PERIODIC_DIRNAME


def report_path(reports_root: Path, day: date) -> Path:
    return daily_dir(reports_root) / f"{day.isoformat()}.md"


def periodic_report_path(reports_root: Path, period: str) -> Path:
    period_window(period)
    return periodic_dir(reports_root) / f"{period}.md"


@contextlib.contextmanager
def locked(reports_root: Path) -> Iterator[None]:
    """Serialize report mutations without placing the lock in a replaceable tree."""

    reports_root.parent.mkdir(parents=True, exist_ok=True)
    lock_path = reports_root.parent / ".lifeos-reports.lock"
    lock_path.touch(exist_ok=True, mode=FILE_MODE)
    os.chmod(lock_path, FILE_MODE)
    with lock_path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def superseded_paths(reports_root: Path, day: date) -> List[Path]:
    directory = daily_dir(reports_root)
    if not directory.is_dir():
        return []
    prefix = f"{day.isoformat()}.superseded-"
    return sorted(
        path for path in directory.glob(f"{prefix}*.md") if path.is_file()
    )


def periodic_superseded_paths(reports_root: Path, period: str) -> List[Path]:
    directory = periodic_dir(reports_root)
    if not directory.is_dir():
        return []
    prefix = f"{period}.superseded-"
    return sorted(path for path in directory.glob(f"{prefix}*.md") if path.is_file())


def all_superseded_paths(reports_root: Path, day: Optional[date] = None) -> List[Path]:
    """Return superseded snapshots only; current reports never match these names."""

    if day is not None:
        return superseded_paths(reports_root, day)
    found: List[Path] = []
    for directory, pattern in (
        (daily_dir(reports_root), SUPERSEDED_NAME),
        (periodic_dir(reports_root), PERIOD_SUPERSEDED_NAME),
    ):
        if directory.is_dir():
            found.extend(
                path for path in sorted(directory.iterdir()) if path.is_file() and pattern.match(path.name)
            )
    return found


def prune_superseded(reports_root: Path, day: Optional[date] = None, apply: bool = False) -> List[Path]:
    """Delete (or with apply=False only list) superseded snapshots under the reports lock."""

    with locked(reports_root):
        targets = all_superseded_paths(reports_root, day)
        if apply:
            for path in targets:
                path.unlink()
    return targets


def day_window(day: date) -> Tuple[datetime, datetime]:
    """The natural day in Asia/Shanghai.

    The day boundary is a structural rule, so it is decided here once rather
    than restated in every consumer that happens to need a window.
    """

    start = datetime.combine(day, time.min, tzinfo=TIMEZONE)
    return start, start + timedelta(days=1)


def period_window(period: str) -> Tuple[str, date, date]:
    """Normalize a canonical week, month, quarter, half-year or year window."""

    week = re.fullmatch(r"(\d{4})-W(\d{2})", period)
    if week:
        try:
            start = date.fromisocalendar(int(week.group(1)), int(week.group(2)), 1)
            end = start + timedelta(days=7)
        except (ValueError, OverflowError) as exc:
            raise ReportError(f"周期非法：{period}") from exc
        return "week", start, end

    month = re.fullmatch(r"(\d{4})-(\d{2})", period)
    if month:
        year, month_number = int(month.group(1)), int(month.group(2))
        try:
            start = date(year, month_number, 1)
        except ValueError as exc:
            raise ReportError(f"周期非法：{period}") from exc
        try:
            end = date(year + (month_number == 12), month_number % 12 + 1, 1)
        except ValueError as exc:
            raise ReportError(f"周期非法：{period}") from exc
        return "month", start, end

    quarter = re.fullmatch(r"(\d{4})-Q([1-4])", period)
    if quarter:
        year, quarter_number = int(quarter.group(1)), int(quarter.group(2))
        start_month = (quarter_number - 1) * 3 + 1
        end_month = start_month + 3
        try:
            start = date(year, start_month, 1)
            end = date(year + (end_month > 12), ((end_month - 1) % 12) + 1, 1)
        except ValueError as exc:
            raise ReportError(f"周期非法：{period}") from exc
        return "quarter", start, end

    half = re.fullmatch(r"(\d{4})-H([12])", period)
    if half:
        year, half_number = int(half.group(1)), int(half.group(2))
        try:
            start = date(year, 1 if half_number == 1 else 7, 1)
            end = date(year, 7, 1) if half_number == 1 else date(year + 1, 1, 1)
        except ValueError as exc:
            raise ReportError(f"周期非法：{period}") from exc
        return "half", start, end

    year = re.fullmatch(r"(\d{4})", period)
    if year:
        year_number = int(year.group(1))
        try:
            return "year", date(year_number, 1, 1), date(year_number + 1, 1, 1)
        except ValueError as exc:
            raise ReportError(f"周期非法：{period}") from exc

    raise ReportError(
        "周期必须使用 YYYY-Www、YYYY-MM、YYYY-Qn、YYYY-Hn 或 YYYY"
    )


def period_window_text(period: str) -> str:
    _kind, start, end = period_window(period)
    window_from, _ = day_window(start)
    window_to, _ = day_window(end)
    return f"{window_from.isoformat()}/{window_to.isoformat()}"


def window_text(day: date) -> str:
    start, end = day_window(day)
    return f"{start.isoformat()}/{end.isoformat()}"


def ensure_daily_dir(reports_root: Path) -> Path:
    directory = daily_dir(reports_root)
    directory.mkdir(parents=True, exist_ok=True)
    for path in (reports_root, directory):
        os.chmod(path, DIR_MODE)
    return directory


def ensure_periodic_dir(reports_root: Path) -> Path:
    directory = periodic_dir(reports_root)
    directory.mkdir(parents=True, exist_ok=True)
    for path in (reports_root, directory):
        os.chmod(path, DIR_MODE)
    return directory


def parse_frontmatter(text: str) -> Tuple[Dict[str, Any], str]:
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        raise ReportError("缺少 frontmatter 起始行 ---")
    meta: Dict[str, Any] = {}
    last_key: Optional[str] = None
    for position, line in enumerate(lines[1:], start=2):
        if line.strip() == "---":
            body = "\n".join(lines[position:])
            return meta, body.lstrip("\n")
        if not line.strip():
            continue
        item = LIST_ITEM.match(line)
        if item:
            if last_key is None:
                raise ReportError(f"第 {position} 行的列表项没有对应字段")
            if meta.get(last_key) is None:
                meta[last_key] = []
            if not isinstance(meta[last_key], list):
                raise ReportError(f"字段 {last_key} 既有标量值又有列表项")
            meta[last_key].append(item.group(1).strip())
            continue
        matched = KEY_LINE.match(line)
        if not matched:
            raise ReportError(f"第 {position} 行不是受支持的 frontmatter 形态")
        key, raw = matched.group(1), matched.group(2).strip()
        if key in meta:
            raise ReportError(f"字段 {key} 重复")
        if raw == "[]":
            meta[key] = []
        elif raw == "":
            meta[key] = None
        else:
            meta[key] = raw
        last_key = key
    raise ReportError("frontmatter 没有闭合的 --- 行")


def render_frontmatter(meta: Dict[str, Any]) -> str:
    lines = ["---"]
    for key in FIELD_ORDER:
        if key not in meta:
            continue
        value = meta[key]
        if isinstance(value, list):
            if not value:
                lines.append(f"{key}: []")
                continue
            lines.append(f"{key}:")
            lines.extend(f"  - {item}" for item in value)
        elif value is None:
            lines.append(f"{key}:")
        else:
            lines.append(f"{key}: {value}")
    for key in sorted(set(meta) - set(FIELD_ORDER)):
        lines.append(f"{key}: {meta[key]}")
    lines.append("---")
    return "\n".join(lines) + "\n"


def render_report(meta: Dict[str, Any], body: str) -> str:
    return render_frontmatter(meta) + "\n" + body.lstrip("\n")


def read_report(path: Path) -> Tuple[Dict[str, Any], str]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ReportError(f"日报不存在：{path}")
    return parse_frontmatter(text)


def write_report(path: Path, meta: Dict[str, Any], body: str) -> None:
    """Atomic replace that never widens the file's permissions.

    ``mkstemp`` already creates the temporary file 0600 and ``os.replace``
    keeps the mode of the file it moves, so the report cannot briefly exist
    world-readable between write and rename.
    """

    content = render_report(meta, body)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=str(path.parent)
    )
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, FILE_MODE)
        os.replace(temporary_name, path)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def prepare_report_draft(
    path: Path,
    meta: Dict[str, Any],
    body: str,
    *,
    redo: bool,
    superseded_filename: str,
    label: str,
    ensure_directory: Callable[[], Path],
) -> Tuple[str, Optional[Path]]:
    """Apply the shared nonexistent/draft/settled preparation state machine."""

    state = "new"
    superseded: Optional[Path] = None
    if path.exists():
        try:
            current_meta, _current_body = read_report(path)
        except ReportError as exc:
            raise ReportError(f"已存在的{label}无法解析，请先修复或移走：{path}（{exc}）") from exc
        settled = current_meta.get("status") in SETTLED_STATUSES
        if settled and not redo:
            raise ReportError(
                f"{label}已落定，不会自动覆盖。确实要重做时加 --redo，"
                "旧文件会另存为 superseded 快照。"
            )
        state = "redo" if settled else "overwrite"
    ensure_directory()
    if state == "redo":
        superseded = path.parent / superseded_filename
        path.rename(superseded)
    write_report(path, meta, body)
    return state, superseded


def write_report_draft(
    path: Path,
    body: str,
    *,
    validate: Callable[[Path], List[str]],
    begin_hint: str,
    label: str,
) -> Dict[str, Any]:
    """Validate and atomically replace prose while preserving report-owned state."""

    if not path.exists():
        raise ReportError(f"{label}还不存在；请先运行 {begin_hint}")
    problems = validate(path)
    if problems:
        raise ReportError(f"既有{label}未通过校验，不予写入：{'；'.join(problems)}")
    meta, _existing = read_report(path)
    if meta.get("status") != "draft":
        raise ReportError(
            f"{label}已确认；确实要重做时先运行 {begin_hint} --redo"
        )
    write_report(path, meta, body)
    return meta


def keep_superseded(path: Path, superseded_filename: str) -> Path:
    """Keep the current file under a snapshot name before it is replaced.

    A hard link leaves the current report in place, so a crash between keeping
    the snapshot and replacing the report never leaves the day without one.
    """

    stem = superseded_filename[: -len(".md")]
    attempt = 1
    while True:
        name = superseded_filename if attempt == 1 else f"{stem}-{attempt}.md"
        try:
            os.link(path, path.parent / name)
        except FileExistsError:
            attempt += 1
            continue
        return path.parent / name


def write_daily(
    path: Path,
    body: str,
    *,
    day: date,
    evidence: Optional[Dict[str, Any]],
    notes: Dict[str, Optional[int]],
    settle: bool,
) -> Tuple[Dict[str, Any], Optional[Path]]:
    """Write one daily memory and settle it as recorded once its evidence is whole.

    ``evidence`` replaces every evidence field at once; ``None`` keeps what the
    recorded day already cites, which is how an answer from the person is folded
    back into the prose.  A recorded day is never demoted to a draft.
    """

    label = f"{day.isoformat()} 的日报"
    if not path.exists():
        raise ReportError(f"{label}还不存在；请先运行 reports begin")
    problems = check_report(path)
    if problems:
        raise ReportError(f"既有{label}未通过校验，不予写入：{'；'.join(problems)}")
    meta, _existing = read_report(path)
    status = meta.get("status")
    if status == "confirmed":
        raise ReportError(f"{label}已确认；确实要重做时先运行 reports begin --redo")
    recorded = status == "recorded"
    if recorded and evidence is not None and not settle:
        raise ReportError(f"{label}已记录；更换证据时须给出 --sessions-scan-id，且不能退回草稿")
    if evidence is not None:
        meta.update(evidence)
    meta.update({key: value for key, value in notes.items() if value is not None})
    superseded = keep_superseded(path, superseded_name(day)) if recorded else None
    if settle and not recorded:
        meta["status"] = "recorded"
        meta["recorded_at"] = now_text()
    write_report(path, meta, body)
    return meta, superseded


def confirm_report_draft(
    path: Path,
    *,
    validate: Callable[[Path], List[str]],
    label: str,
    missing_message: Optional[str] = None,
    validate_current: Optional[Callable[[Path], List[str]]] = None,
) -> Tuple[Dict[str, Any], bool]:
    """Apply the shared validated and idempotent draft-to-confirmed transition."""

    if not path.exists():
        raise ReportError(missing_message or f"{label}还不存在：{path}")
    problems = validate(path)
    if problems:
        raise ReportError(f"{label}未通过校验，不予确认：{'；'.join(problems)}")
    meta, body = read_report(path)
    if meta.get("status") == "confirmed":
        return meta, False
    if validate_current:
        problems = validate_current(path)
        if problems:
            raise ReportError(f"{label}未通过校验，不予确认：{'；'.join(problems)}")
    meta["status"] = "confirmed"
    meta["confirmed_at"] = now_text()
    write_report(path, meta, body)
    return meta, True


def skeleton(day: date, generated_at: str) -> Dict[str, Any]:
    return {
        "day": day.isoformat(),
        "status": "draft",
        "generated_at": generated_at,
        "recorded_at": None,
        "window": window_text(day),
        "sessions_activities": 0,
        "sessions_partial": 0,
        "sessions_interrupted": 0,
        "sessions_omitted": 0,
        "work_events": 0,
        "user_notes": 0,
        "unresolved": 0,
        "git_scan_id": None,
        "git_commits": 0,
        "activity_ids": [],
        "work_event_ids": [],
        "git_commit_ids": [],
    }


def _period_days(start: date, end: date) -> List[str]:
    days: List[str] = []
    cursor = start
    while cursor < end:
        days.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return days


def periodic_source_inventory(reports_root: Path, period: str) -> Dict[str, List[str]]:
    """Classify every day in a period by its current Daily report state."""

    _kind, start, end = period_window(period)
    source_days: List[str] = []
    missing_days: List[str] = []
    draft_days: List[str] = []
    for day_text in _period_days(start, end):
        path = report_path(reports_root, date.fromisoformat(day_text))
        if not path.exists():
            missing_days.append(day_text)
            continue
        problems = check_report(path)
        if problems:
            raise ReportError(f"{path.name} 无法作为周期报来源：{'；'.join(problems)}")
        meta, _body = read_report(path)
        if meta.get("status") in SETTLED_STATUSES:
            source_days.append(day_text)
        else:
            draft_days.append(day_text)
    return {
        "source_days": source_days,
        "missing_days": missing_days,
        "draft_days": draft_days,
    }


def periodic_sources(
    reports_root: Path, period: str, *, offset: int = 0, limit: int = 7
) -> Dict[str, Any]:
    """Return the settled Daily bodies that may feed one periodic report."""

    kind, start, end = period_window(period)
    inventory = periodic_source_inventory(reports_root, period)
    source_days = inventory["source_days"]
    selected_days = source_days[offset : offset + limit]
    reports = []
    for day_text in selected_days:
        path = report_path(reports_root, date.fromisoformat(day_text))
        _meta, body = read_report(path)
        reports.append({"day": day_text, "path": str(path), "body": body})
    payload = {
        "period": period,
        "period_type": kind,
        "window": {"from": day_window(start)[0].isoformat(), "to": day_window(end)[0].isoformat()},
        "source_total": len(source_days),
        "offset": offset,
        "limit": limit,
        "next_offset": offset + len(selected_days) if offset + len(selected_days) < len(source_days) else None,
        "reports": reports,
    }
    if offset == 0:
        payload["coverage"] = inventory
    return payload


def periodic_skeleton(period: str, generated_at: str) -> Dict[str, Any]:
    kind, _start, _end = period_window(period)
    return {
        "period": period,
        "period_type": kind,
        "status": "draft",
        "generated_at": generated_at,
        "confirmed_at": None,
        "window": period_window_text(period),
    }


def now_text() -> str:
    return datetime.now(TIMEZONE).isoformat(timespec="seconds")


def superseded_name(day: date) -> str:
    stamp = datetime.now(TIMEZONE).strftime("%Y%m%dT%H%M%S%z")
    return f"{day.isoformat()}.superseded-{stamp}.md"


def periodic_superseded_name(period: str) -> str:
    stamp = datetime.now(TIMEZONE).strftime("%Y%m%dT%H%M%S%z")
    return f"{period}.superseded-{stamp}.md"


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def check_report(path: Path, *, canonical: bool = True) -> List[str]:
    """Everything about a report that a machine can actually judge."""

    problems: List[str] = []
    matched = (DAY_NAME if canonical else SUPERSEDED_NAME).match(path.name)
    if not matched:
        return [f"文件名不符合日报命名：{path.name}"]
    filename_day = matched.group(1)
    try:
        meta, body = read_report(path)
    except ReportError as exc:
        return [str(exc)]

    for key in REQUIRED_KEYS:
        if meta.get(key) in (None, ""):
            problems.append(f"缺少必填字段 {key}")
    if meta.get("day") != filename_day:
        problems.append(f"day 与文件名不一致：{meta.get('day')} != {filename_day}")
    status = meta.get("status")
    if status not in DAILY_STATUSES:
        problems.append(f"status 非法：{status}")
    if status in SETTLED_STATUSES and not meta.get(f"{status}_at"):
        problems.append(f"{status} 状态缺少 {status}_at")
    for key in ("recorded_at", "confirmed_at"):
        if meta.get(key) and key != f"{status}_at":
            problems.append(f"{status} 状态不应带 {key}")
    try:
        expected_window = window_text(date.fromisoformat(filename_day))
    except ValueError:
        expected_window = None
    if expected_window and meta.get("window") != expected_window:
        problems.append(f"window 与自然日不一致，应为 {expected_window}")
    for key in COUNT_KEYS:
        value = meta.get(key)
        if value is None:
            continue
        if not (isinstance(value, str) and value.isdigit()):
            problems.append(f"{key} 必须是非负整数")
    for key in LIST_KEYS:
        if key in meta and not isinstance(meta[key], list):
            problems.append(f"{key} 必须是列表")
    activity_ids = meta.get("activity_ids")
    work_event_ids = meta.get("work_event_ids")
    if isinstance(activity_ids, list):
        activity_key_values = [value if isinstance(value, str) else repr(value) for value in activity_ids]
        if len(activity_key_values) != len(set(activity_key_values)):
            problems.append("activity_ids 不能重复")
        for value in activity_ids:
            if not isinstance(value, str) or not ACTIVITY_ID.fullmatch(value):
                problems.append(f"activity_ids 格式非法：{value}")
    if isinstance(work_event_ids, list):
        event_key_values = [value if isinstance(value, str) else repr(value) for value in work_event_ids]
        if len(event_key_values) != len(set(event_key_values)):
            problems.append("work_event_ids 不能重复")
        for value in work_event_ids:
            if not isinstance(value, str) or not value.startswith("EVT-"):
                problems.append(f"work_event_ids 前缀非法：{value}")
    git_scan_id = meta.get("git_scan_id")
    if git_scan_id not in (None, "") and (
        not isinstance(git_scan_id, str) or not GIT_SCAN_ID.fullmatch(git_scan_id)
    ):
        problems.append(f"git_scan_id 非法：{git_scan_id}")
    git_commit_ids = meta.get("git_commit_ids")
    if isinstance(git_commit_ids, list):
        git_commit_key_values = [value if isinstance(value, str) else repr(value) for value in git_commit_ids]
        if len(git_commit_key_values) != len(set(git_commit_key_values)):
            problems.append("git_commit_ids 不能重复")
        for value in git_commit_ids:
            if not isinstance(value, str) or not GIT_COMMIT_ID.fullmatch(value):
                problems.append(f"git_commit_ids 格式非法：{value}")
    calendar_scan_id = meta.get("calendar_scan_id")
    if calendar_scan_id not in (None, "") and (
        not isinstance(calendar_scan_id, str) or not CALENDAR_SCAN_ID.fullmatch(calendar_scan_id)
    ):
        problems.append(f"calendar_scan_id 非法：{calendar_scan_id}")
    calendar_event_ids = meta.get("calendar_event_ids")
    if isinstance(calendar_event_ids, list):
        calendar_key_values = [value if isinstance(value, str) else repr(value) for value in calendar_event_ids]
        if len(calendar_key_values) != len(set(calendar_key_values)):
            problems.append("calendar_event_ids 不能重复")
        for value in calendar_event_ids:
            if not isinstance(value, str) or not CALENDAR_EVENT_ID.fullmatch(value):
                problems.append(f"calendar_event_ids 格式非法：{value}")
        if isinstance(meta.get("calendar_events"), str) and meta["calendar_events"].isdigit():
            if int(meta["calendar_events"]) != len(set(calendar_key_values)):
                problems.append("calendar_events 必须等于唯一 calendar_event_ids 数量")
    if isinstance(activity_ids, list) and isinstance(meta.get("sessions_activities"), str) and meta["sessions_activities"].isdigit():
        if int(meta["sessions_activities"]) != len(set(activity_key_values)):
            problems.append("sessions_activities 必须等于唯一 activity_ids 数量")
    if isinstance(work_event_ids, list) and isinstance(meta.get("work_events"), str) and meta["work_events"].isdigit():
        if int(meta["work_events"]) != len(set(event_key_values)):
            problems.append("work_events 必须等于唯一 work_event_ids 数量")
    if isinstance(git_commit_ids, list) and isinstance(meta.get("git_commits"), str) and meta["git_commits"].isdigit():
        if int(meta["git_commits"]) != len(set(git_commit_key_values)):
            problems.append("git_commits 必须等于唯一 git_commit_ids 数量")
    if not body.strip():
        problems.append("正文为空")
    if _mode(path) != FILE_MODE:
        problems.append(f"文件权限应为 {oct(FILE_MODE)}，实际 {oct(_mode(path))}")
    return problems


def check_periodic_report(
    path: Path, *, canonical: bool = True, allow_skeleton: bool = False
) -> List[str]:
    """Validate one periodic report without making live Daily state historical."""

    problems: List[str] = []
    matched = (PERIOD_NAME if canonical else PERIOD_SUPERSEDED_NAME).match(path.name)
    if not matched:
        return [f"文件名不符合周期报命名：{path.name}"]
    filename_period = matched.group(1)
    try:
        meta, body = read_report(path)
    except ReportError as exc:
        return [str(exc)]

    for key in (
        "period",
        "period_type",
        "status",
        "generated_at",
        "window",
    ):
        if key not in meta or meta.get(key) in (None, ""):
            problems.append(f"缺少必填字段 {key}")
    if meta.get("period") != filename_period:
        problems.append(
            f"period 与文件名不一致：{meta.get('period')} != {filename_period}"
        )
    try:
        expected_type, start, end = period_window(filename_period)
        expected_window = period_window_text(filename_period)
    except ReportError as exc:
        problems.append(str(exc))
        expected_type, start, end, expected_window = None, None, None, None
    if expected_type and meta.get("period_type") != expected_type:
        problems.append(f"period_type 非法，应为 {expected_type}")
    if expected_window and meta.get("window") != expected_window:
        problems.append(f"window 与周期不一致，应为 {expected_window}")

    status = meta.get("status")
    if status not in PERIODIC_STATUSES:
        problems.append(f"status 非法：{status}")
    if status == "confirmed" and not meta.get("confirmed_at"):
        problems.append("confirmed 状态缺少 confirmed_at")
    if status == "draft" and meta.get("confirmed_at"):
        problems.append("draft 状态不应带 confirmed_at")

    if not body.strip() or (body == PERIODIC_SKELETON_BODY and not allow_skeleton):
        problems.append("正文为空")
    if _mode(path) != FILE_MODE:
        problems.append(f"文件权限应为 {oct(FILE_MODE)}，实际 {oct(_mode(path))}")
    return problems


def check_directory(reports_root: Path) -> List[Tuple[Path, str]]:
    directory = daily_dir(reports_root)
    findings: List[Tuple[Path, str]] = []
    directories = [path for path in (directory, periodic_dir(reports_root)) if path.is_dir()]
    if directories and reports_root.is_dir() and _mode(reports_root) != DIR_MODE:
        findings.append(
            (reports_root, f"目录权限应为 {oct(DIR_MODE)}，实际 {oct(_mode(reports_root))}")
        )
    for current_dir in directories:
        if _mode(current_dir) != DIR_MODE:
            findings.append(
                (current_dir, f"目录权限应为 {oct(DIR_MODE)}，实际 {oct(_mode(current_dir))}")
            )
        is_daily = current_dir == directory
        for path in sorted(current_dir.iterdir()):
            if path.is_dir():
                findings.append((path, f"{'日报' if is_daily else '周期报'}目录下不应出现子目录"))
                continue
            if path.name.startswith("."):
                continue
            if is_daily and DAY_NAME.match(path.name):
                findings.extend((path, problem) for problem in check_report(path))
            elif is_daily and SUPERSEDED_NAME.match(path.name):
                findings.extend(
                    (path, problem) for problem in check_report(path, canonical=False)
                )
            elif not is_daily and PERIOD_NAME.match(path.name):
                findings.extend((path, problem) for problem in check_periodic_report(path))
            elif not is_daily and PERIOD_SUPERSEDED_NAME.match(path.name):
                findings.extend(
                    (path, problem)
                    for problem in check_periodic_report(path, canonical=False)
                )
            else:
                findings.append(
                    (path, f"文件名既不是{'日报' if is_daily else '周期报'}也不是 superseded 快照")
                )
    return findings


def list_reports(reports_root: Path) -> List[Dict[str, Any]]:
    directory = daily_dir(reports_root)
    if not directory.is_dir():
        return []
    rows: List[Dict[str, Any]] = []
    for path in sorted(directory.glob("*.md")):
        matched = DAY_NAME.match(path.name)
        if not matched:
            continue
        try:
            meta, _body = read_report(path)
        except ReportError as exc:
            rows.append({"day": matched.group(1), "path": str(path), "error": str(exc)})
            continue
        row = {"day": matched.group(1), "path": str(path)}
        for key in ("status", "generated_at", "recorded_at", "confirmed_at", *COUNT_KEYS):
            row[key] = meta.get(key)
        row["superseded"] = len(superseded_paths(reports_root, date.fromisoformat(row["day"])))
        rows.append(row)
    return rows


def list_periodic_reports(reports_root: Path) -> List[Dict[str, Any]]:
    directory = periodic_dir(reports_root)
    if not directory.is_dir():
        return []
    rows: List[Dict[str, Any]] = []
    for path in sorted(directory.glob("*.md")):
        matched = PERIOD_NAME.match(path.name)
        if not matched:
            continue
        period = matched.group(1)
        try:
            meta, _body = read_report(path)
        except ReportError as exc:
            rows.append({"period": period, "path": str(path), "error": str(exc)})
            continue
        row = {
            "period": period,
            "path": str(path),
            "period_type": meta.get("period_type"),
            "status": meta.get("status"),
            "generated_at": meta.get("generated_at"),
            "confirmed_at": meta.get("confirmed_at"),
            "superseded": len(periodic_superseded_paths(reports_root, period)),
        }
        rows.append(row)
    return rows


def missing_days(rows: List[Dict[str, Any]], window_from: date, window_to: date) -> List[str]:
    """Days in ``[from, to)`` that have no report at all.

    A missing file is not the same as an empty day: an empty day still gets a
    report saying so, so absence here means the day was never generated.
    """

    present = {row["day"] for row in rows}
    cursor = window_from
    missing = []
    while cursor < window_to:
        if cursor.isoformat() not in present:
            missing.append(cursor.isoformat())
        cursor += timedelta(days=1)
    return missing


LEAKED_ID_RE = re.compile(
    r"\b(?:ACT-[A-Z2-7]{24}|(?:TASK|NOTE|ASK|INS|EVT)-\d{4,}-\d+|"
    r"GITSCAN-[A-Za-z0-9+_-]+|CALSCAN-[A-Za-z0-9+_-]+|CAL-[0-9a-f]{12})\b"
)
LEAKED_SHA_RE = re.compile(r"\b[0-9a-f]{40}\b")
LEAKED_LOCAL_PATH_RE = re.compile(r"(?<![A-Za-z0-9_:])(?:/Users/|/home/)[^\s)>\]\"'`]+")
OVERVIEW_HEADING = "当日概览"
# Every other second-level heading in a daily memory is a main thread.
SECTION_HEADINGS = ("还做了", "会议", "新线索", "待回答", "想明白的")
MAX_MAIN_THREADS = 3
EFFORT_PREFIX = "精力："
MAX_BODY_CHARS = 3500


def lint_report_body(body: str, *, form: bool = True) -> Dict[str, List[str]]:
    """Check what a machine can judge about the prose.

    ``form`` covers the shape of a daily memory and applies to days that can
    still be written; confirmed days predate that shape and are never rewritten,
    so only leaked identifiers are reported for them.
    """

    errors: List[str] = []
    warnings: List[str] = []

    leaked_ids = sorted(set(LEAKED_ID_RE.findall(body)))
    if leaked_ids:
        errors.append(f"正文不应出现内部 ID：{', '.join(leaked_ids[:5])}")

    leaked_shas = sorted(set(LEAKED_SHA_RE.findall(body)))
    if leaked_shas:
        errors.append(f"正文不应出现完整 commit SHA：{', '.join(leaked_shas[:3])}")

    leaked_paths = sorted(set(LEAKED_LOCAL_PATH_RE.findall(body)))
    if leaked_paths:
        errors.append(f"正文不应出现本机绝对路径：{', '.join(leaked_paths[:3])}")

    if not form:
        return {"errors": errors, "warnings": warnings}

    in_fence = False
    has_overview = False
    threads: List[str] = []
    without_effort: List[str] = []
    awaiting_effort: Optional[str] = None

    for raw_line in body.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if awaiting_effort is not None:
            # The first line under a main thread is its effort, nothing else.
            if not (stripped.startswith(EFFORT_PREFIX) and stripped[len(EFFORT_PREFIX):].strip()):
                without_effort.append(awaiting_effort)
            awaiting_effort = None
        if stripped.startswith("```"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if stripped.startswith("# "):
            has_overview = has_overview or stripped[2:].strip() == OVERVIEW_HEADING
        elif stripped.startswith("## "):
            heading = stripped[3:].strip()
            if heading not in SECTION_HEADINGS:
                threads.append(heading)
                awaiting_effort = heading
    if awaiting_effort is not None:
        without_effort.append(awaiting_effort)

    if len(threads) > MAX_MAIN_THREADS:
        errors.append(f"主线最多 {MAX_MAIN_THREADS} 条（当前 {len(threads)} 条：{'、'.join(threads)}）")
    if without_effort:
        errors.append(f"主线标题下第一行须是「{EFFORT_PREFIX}…」：{'、'.join(without_effort)}")
    if not has_overview:
        warnings.append(f"缺少一级标题「# {OVERVIEW_HEADING}」")
    compact_chars = len(re.sub(r"\s+", "", body))
    if compact_chars > MAX_BODY_CHARS:
        warnings.append(f"正文偏长（当前 {compact_chars} 非空白字符，建议控制在 {MAX_BODY_CHARS} 以内）")

    return {"errors": errors, "warnings": warnings}


def previous_report(reports_root: Path, before_day: date) -> Optional[Dict[str, Any]]:
    """Return the latest settled daily report strictly before ``before_day``."""

    rows = [
        row
        for row in list_reports(reports_root)
        if not row.get("error") and date.fromisoformat(row["day"]) < before_day
    ]
    settled_rows = [row for row in rows if row.get("status") in SETTLED_STATUSES]
    if not settled_rows:
        return None
    latest = max(settled_rows, key=lambda row: row["day"])
    prev_day = date.fromisoformat(latest["day"])
    path = Path(latest["path"])
    _meta, body = read_report(path)

    gap_start = prev_day + timedelta(days=1)
    between_rows = [
        row
        for row in rows
        if gap_start <= date.fromisoformat(row["day"]) < before_day
    ]
    gap_missing = (
        missing_days(between_rows, gap_start, before_day)
        if gap_start < before_day
        else []
    )
    gap_drafts = [row["day"] for row in between_rows if row.get("status") == "draft"]

    return {
        "day": latest["day"],
        "status": latest["status"],
        "path": str(path),
        "body": body,
        "gap_missing_days": gap_missing,
        "gap_draft_days": gap_drafts,
    }
