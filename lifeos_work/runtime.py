"""Runtime I/O and the complete Work mutation transaction."""

import fcntl
import hashlib
import json
import os
import shutil
import stat
import sys
import tempfile
from copy import deepcopy
from contextlib import contextmanager
from pathlib import Path

from .config import (
    BACKUPS_DIR,
    DATA_DIR,
    ENTRIES_PATH,
    EVENTS_PATH,
    LOCK_PATH,
    LOCKS_DIR,
    STATE_DIR,
    WORK_DIR,
)
from .errors import fail
from .model import idempotent_event, iso_now, make_event, now, request_fingerprint
from .validation import current_data_errors
from lifeos_projects import project_linkage_findings, projects_payload


DIR_MODE = 0o700
FILE_MODE = 0o600
TRANSACTION_RECOVERY_PREFIX = ".work-transaction-"


def managed_runtime_paths():
    """Return the Work files whose confidentiality is owned by this module."""

    return (ENTRIES_PATH, EVENTS_PATH)


def _ensure_private_directory(path):
    path.mkdir(parents=True, exist_ok=True, mode=DIR_MODE)
    path.chmod(DIR_MODE)


def _secure_existing_runtime_permissions():
    _ensure_private_directory(DATA_DIR)
    if WORK_DIR.exists():
        WORK_DIR.chmod(DIR_MODE)
    for path in managed_runtime_paths():
        if path.exists():
            path.chmod(FILE_MODE)


def _mode(path):
    return stat.S_IMODE(path.stat().st_mode)


def _pending_transaction_directories():
    if not STATE_DIR.exists():
        return []
    return sorted(
        (
            path
            for path in STATE_DIR.iterdir()
            if path.is_dir() and path.name.startswith(TRANSACTION_RECOVERY_PREFIX)
        ),
        key=lambda path: path.name,
    )


def _require_no_pending_transaction():
    pending = _pending_transaction_directories()
    if pending:
        fail(
            "发现未完成的 Work 事务，需要先确认恢复结果："
            + "、".join(str(path) for path in pending)
        )


def read_json(path):
    try:
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)
    except FileNotFoundError:
        fail(f"缺少事实文件：{path}")
    except json.JSONDecodeError as exc:
        fail(f"JSON 无法解析：{path}: {exc}")


def read_events():
    if not EVENTS_PATH.exists():
        return []
    events = []
    with EVENTS_PATH.open("r", encoding="utf-8") as handle:
        for line_number, line in enumerate(handle, 1):
            if not line.strip():
                continue
            try:
                events.append(json.loads(line))
            except json.JSONDecodeError as exc:
                fail(f"事件日志第 {line_number} 行无法解析：{exc}")
    return events


def atomic_write_bytes(path, content):
    _ensure_private_directory(path.parent)
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", dir=str(path.parent)
    )
    try:
        os.fchmod(descriptor, FILE_MODE)
        with os.fdopen(descriptor, "wb") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary_name, path)
        path.chmod(FILE_MODE)
    finally:
        if os.path.exists(temporary_name):
            os.unlink(temporary_name)


def atomic_write_text(path, content):
    atomic_write_bytes(path, content.encode("utf-8"))


def atomic_write_json(path, value):
    content = json.dumps(value, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, content)


def sha256_file(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def append_event(event):
    _ensure_private_directory(EVENTS_PATH.parent)
    descriptor = os.open(
        EVENTS_PATH,
        os.O_RDWR | os.O_CREAT | os.O_APPEND,
        FILE_MODE,
    )
    os.fchmod(descriptor, FILE_MODE)
    size = os.fstat(descriptor).st_size
    needs_newline = size > 0 and os.pread(descriptor, 1, size - 1) != b"\n"
    with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
        if needs_newline:
            handle.write("\n")
        handle.write(json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n")
        handle.flush()
        os.fsync(handle.fileno())


@contextmanager
def exclusive_lock():
    _ensure_private_directory(DATA_DIR)
    _ensure_private_directory(STATE_DIR)
    _ensure_private_directory(LOCKS_DIR)
    descriptor = os.open(LOCK_PATH, os.O_RDWR | os.O_CREAT, FILE_MODE)
    os.fchmod(descriptor, FILE_MODE)
    with os.fdopen(descriptor, "a+", encoding="utf-8") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            _secure_existing_runtime_permissions()
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def ensure_not_duplicate(events, args):
    existing = idempotent_event(events, getattr(args, "idempotency_key", None))
    if existing:
        recorded = existing.get("request_fingerprint")
        if recorded and recorded != request_fingerprint(args):
            fail(
                f"idempotency key 已用于另一条写入（{existing['event_id']}）；"
                "先回读核对是不是重复执行，确属新的写入就换一个键"
            )
        print(f"{existing['event_id']} 已处理相同 idempotency key，未重复写入")
        return True
    return False


def current_runtime_active():
    return all(
        path.exists()
        for path in [ENTRIES_PATH, EVENTS_PATH]
    )


def read_current_data_unvalidated():
    if not current_runtime_active():
        fail("当前 Runtime 尚未初始化；请先运行 lab lifeos work init")
    return read_json(ENTRIES_PATH)


def read_current_data(catalog=None):
    """Return Catalog project identities beside the validated entries."""

    _require_no_pending_transaction()
    entries_data = read_current_data_unvalidated()
    errors = current_data_errors(entries_data, read_events())
    if errors:
        fail("当前 Runtime 不符合当前 Schema：\n- " + "\n- ".join(errors))
    return (projects_payload(catalog), entries_data)


def require_current_runtime():
    read_current_data()


def command_init(args):
    """Create a new current Work runtime without importing existing data."""

    moment = iso_now()
    entries_data = {"updated_at": moment, "entries": []}
    event = make_event(
        [],
        args,
        "runtime_initialized",
        "初始化 LifeOS Work Runtime",
        sources=args.source,
    )
    errors = current_data_errors(entries_data, [event])
    if errors:
        fail("初始化数据不符合当前 Schema：" + "；".join(errors))

    managed_paths = (ENTRIES_PATH, EVENTS_PATH)
    created_paths = []
    with exclusive_lock():
        existing = sorted(path.name for path in managed_paths if path.exists())
        if existing:
            fail(
                "Work Runtime 已存在或不完整，init 不会覆盖："
                + "、".join(existing)
            )
        try:
            _ensure_private_directory(WORK_DIR)
            atomic_write_json(ENTRIES_PATH, entries_data)
            created_paths.append(ENTRIES_PATH)
            atomic_write_text(
                EVENTS_PATH,
                json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n",
            )
            created_paths.append(EVENTS_PATH)
            validation_errors = current_validation_errors()
            if validation_errors:
                raise RuntimeError("；".join(validation_errors))
        except Exception as exc:
            for path in reversed(created_paths):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            fail(f"Work Runtime 初始化失败，已清理本次写入：{exc}")
    print(f"已初始化 LifeOS Work Runtime：{WORK_DIR}")


def _create_transaction_recovery(paths, targets, event):
    """Persist a pre-write snapshot so failed or interrupted writes are visible."""

    _ensure_private_directory(STATE_DIR)
    recovery_dir = Path(
        tempfile.mkdtemp(prefix=TRANSACTION_RECOVERY_PREFIX, dir=str(STATE_DIR))
    )
    recovery_dir.chmod(DIR_MODE)
    snapshots = []
    try:
        for path in sorted(set(paths), key=lambda candidate: candidate.name):
            existed = path.exists()
            content = path.read_bytes() if existed else None
            snapshots.append((path, existed, content))
            if existed:
                atomic_write_bytes(recovery_dir / path.name, content)
        atomic_write_json(
            recovery_dir / "manifest.json",
            {
                "schema_version": 1,
                "operation": "lifeos-work-transaction-recovery",
                "created_at": iso_now(),
                "source_runtime": str(DATA_DIR),
                "targets": targets,
                "event_id": event.get("event_id"),
                "files": [
                    {
                        "name": path.name,
                        "existed": existed,
                        "sha256": hashlib.sha256(content).hexdigest()
                        if content is not None
                        else None,
                    }
                    for path, existed, content in snapshots
                ],
            },
        )
    except Exception:
        shutil.rmtree(recovery_dir, ignore_errors=True)
        raise
    return recovery_dir, snapshots


def _restore_transaction_snapshot(snapshots):
    for path, existed, content in snapshots:
        if existed:
            atomic_write_bytes(path, content)
        else:
            try:
                path.unlink()
            except FileNotFoundError:
                pass


class WorkTransaction:
    """A locked, validated snapshot for one ordinary Work mutation."""

    def __init__(self, args, entries_data, events):
        self.args = args
        self.entries_data = entries_data
        self.events = events
        self.original = deepcopy(entries_data)

    def idempotent_result(self):
        return ensure_not_duplicate(self.events, self.args)

    def commit(self, event, *, entries_changed=True, backup=False):
        """Append one event, together with ``entries.json`` unless it is audit-only."""

        if (self.entries_data != self.original) != entries_changed:
            fail(
                "Work transaction 必须且只能修改声明的事实源："
                f"entries_changed={entries_changed}"
            )
        errors = current_data_errors(self.entries_data, [*self.events, event])
        if errors:
            fail("写入结果校验失败：" + "；".join(errors))
        targets = ["entries"] if entries_changed else []
        backup_dir = None
        if backup:
            backup_name = "transaction-" + now().strftime("%Y%m%dT%H%M%S%f")
            backup_dir = BACKUPS_DIR / backup_name
            _ensure_private_directory(STATE_DIR)
            _ensure_private_directory(backup_dir.parent)
            backup_dir.mkdir(mode=DIR_MODE, exist_ok=False)
            copied = {}
            for candidate in sorted(managed_runtime_paths(), key=lambda value: value.name):
                if not candidate.is_file():
                    continue
                shutil.copy2(candidate, backup_dir / candidate.name)
                (backup_dir / candidate.name).chmod(FILE_MODE)
                copied[candidate.name] = sha256_file(candidate)
            atomic_write_json(
                backup_dir / "manifest.json",
                {
                    "schema_version": 1,
                    "operation": event["kind"],
                    "created_at": iso_now(),
                    "source_runtime": str(WORK_DIR),
                    "targets": targets,
                    "files": copied,
                },
            )
        affected_paths = [ENTRIES_PATH, EVENTS_PATH] if entries_changed else [EVENTS_PATH]
        try:
            recovery_dir, snapshots = _create_transaction_recovery(
                affected_paths, targets, event
            )
        except Exception as exc:
            fail(f"Work 写入前快照创建失败，未修改 Runtime：{exc}")
        try:
            if entries_changed:
                atomic_write_json(ENTRIES_PATH, self.entries_data)
            append_event(event)
        except Exception as exc:
            try:
                _restore_transaction_snapshot(snapshots)
                shutil.rmtree(recovery_dir)
            except Exception as rollback_exc:
                fail(
                    "Work 写入失败且自动恢复未完成；"
                    f"恢复快照保留于：{recovery_dir}；"
                    f"写入错误：{exc}；恢复错误：{rollback_exc}"
                )
            fail(f"Work 写入失败，已恢复事务前状态：{exc}")
        try:
            shutil.rmtree(recovery_dir)
        except Exception as exc:
            fail(
                "Work 写入已完成，但事务恢复标记清理失败；"
                f"请核验后处理：{recovery_dir}；错误：{exc}"
            )
        self.events.append(event)
        suffix = f"；备份：{backup_dir}" if backup_dir else ""
        print(f"{event['event_id']} {event['summary']}{suffix}")


@contextmanager
def transaction(args, *, legacy_task_status=False):
    """Hold the Work lock for a validated mutation."""

    with exclusive_lock():
        _require_no_pending_transaction()
        entries_data = read_current_data_unvalidated()
        events = read_events()
        errors = current_data_errors(
            entries_data, events, legacy_task_status=legacy_task_status
        )
        if errors:
            fail("当前 Runtime 不符合当前 Schema：\n- " + "\n- ".join(errors))
        yield WorkTransaction(args, entries_data, events)


def command_migrate_task_status(args):
    with transaction(args, legacy_task_status=True) as tx:
        if tx.idempotent_result():
            return
        entries_data = tx.entries_data
        legacy_tasks = [
            entry for entry in entries_data["entries"]
            if entry["kind"] == "task" and "month" in entry
        ]
        if not legacy_tasks:
            print("待办已使用当前状态和字段，无需迁移。")
            return
        original_months = {}
        for entry in legacy_tasks:
            month = entry.pop("month")
            if entry["status"] == "scheduled":
                original_months[entry["id"]] = month
                entry["status"] = "not_started"
        entries_data["updated_at"] = iso_now()
        event = make_event(
            tx.events, args, "task_status_migrated",
            f"迁移 {len(legacy_tasks)} 条待办，{len(original_months)} 条旧排期转为未开始",
            sources=args.source,
        )
        event["legacy_task_months"] = original_months
        tx.commit(event, backup=True)


def current_validation_errors():
    errors = []
    pending = _pending_transaction_directories()
    if pending:
        errors.append(
            "发现未完成的 Work 事务："
            + "、".join(path.name for path in pending)
        )
    errors.extend(current_data_errors(read_current_data_unvalidated(), read_events()))
    if DATA_DIR.exists() and _mode(DATA_DIR) != DIR_MODE:
        errors.append(
            f"Runtime 目录权限必须为 0700，当前为 {_mode(DATA_DIR):04o}：{DATA_DIR}"
        )
    if WORK_DIR.exists() and _mode(WORK_DIR) != DIR_MODE:
        errors.append(
            f"Work 目录权限必须为 0700，当前为 {_mode(WORK_DIR):04o}：{WORK_DIR}"
        )
    if LOCK_PATH.exists() and _mode(LOCK_PATH) != FILE_MODE:
        errors.append(
            f"Work 锁文件权限必须为 0600，当前为 {_mode(LOCK_PATH):04o}：{LOCK_PATH}"
        )
    for path in managed_runtime_paths():
        if path.exists() and _mode(path) != FILE_MODE:
            errors.append(
                f"Work 文件权限必须为 0600，当前为 {_mode(path):04o}：{path}"
            )
    return errors


def command_validate(_args):
    errors = current_validation_errors()
    if errors:
        for error in errors:
            print(f"- {error}", file=sys.stderr)
        raise SystemExit(1)
    for finding in project_linkage_findings(read_current_data_unvalidated()["entries"]):
        print(f"警告：{finding}")
    print("OK: 记下的每一笔与内部审计一致")


__all__ = [
    "BACKUPS_DIR",
    "DATA_DIR",
    "ENTRIES_PATH",
    "EVENTS_PATH",
    "LOCK_PATH",
    "LOCKS_DIR",
    "STATE_DIR",
    "WORK_DIR",
    "WorkTransaction",
    "append_event",
    "atomic_write_bytes",
    "atomic_write_json",
    "atomic_write_text",
    "command_init",
    "command_validate",
    "current_runtime_active",
    "current_validation_errors",
    "ensure_not_duplicate",
    "exclusive_lock",
    "read_current_data",
    "read_current_data_unvalidated",
    "read_events",
    "read_json",
    "require_current_runtime",
    "sha256_file",
    "transaction",
]
