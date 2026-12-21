"""Load and validate the Git-external LifeOS configuration."""

from __future__ import annotations

import json
import os
import re
import tempfile
import contextlib
import fcntl
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from lifeos_sessions.adapters import SESSION_SOURCE_NAMES


CONFIG_SCHEMA_VERSION = 1
SUPPORTED_SESSION_SOURCES = SESSION_SOURCE_NAMES
SUPPORTED_PROJECT_SOURCES = ("dchat", "cooper")
DEFAULT_PROJECT_EXCLUDES = (".git", ".venv", "archive", "node_modules")
MIRROR_TARGET_PATTERN = re.compile(r"[A-Za-z0-9._@-]+:[A-Za-z0-9._~/][A-Za-z0-9._~/-]*")
GIT_REPO_KEY_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


class ConfigError(ValueError):
    """Raised when the private LifeOS configuration is invalid."""


@dataclass(frozen=True)
class DChatConfig:
    enabled: bool
    dws_wrapper: Optional[str]


@dataclass(frozen=True)
class CalendarConfig:
    enabled: bool


@dataclass(frozen=True)
class GitRepositoryConfig:
    key: str
    root: str
    enabled: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {"key": self.key, "root": self.root, "enabled": self.enabled}


@dataclass(frozen=True)
class LifeOSConfig:
    path: Path
    exists: bool
    timezone: str
    dchat: DChatConfig
    session_sources: tuple[str, ...]
    project_sources: tuple[str, ...]
    project_roots: tuple[str, ...]
    project_excludes: tuple[str, ...]
    mirror_target: Optional[str] = None
    calendar: CalendarConfig = CalendarConfig(False)
    git_repositories: tuple[GitRepositoryConfig, ...] = ()


def resolve_config_path(value: Optional[str | os.PathLike[str]] = None) -> Path:
    if value is not None:
        return Path(value).expanduser().absolute()
    override = os.environ.get("LIFEOS_CONFIG")
    if override:
        return Path(override).expanduser().absolute()
    return (Path.home() / ".local/share/amon-lab/config/lifeos/config.json").absolute()


def default_payload() -> dict[str, Any]:
    return {
        "schema_version": CONFIG_SCHEMA_VERSION,
        "timezone": "Asia/Shanghai",
        "modules": {
            "dchat": {
                "enabled": False,
                "dws_wrapper": None,
            },
            "sessions": {"sources": list(SUPPORTED_SESSION_SOURCES)},
            "project_sources": {"enabled": ["dchat", "cooper"]},
            "projects": {
                "roots": [],
                "exclude": list(DEFAULT_PROJECT_EXCLUDES),
            },
        },
    }


def _object(value: Any, label: str, allowed: set[str], required: set[str]) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{label} 必须是对象")
    unknown = sorted(set(value) - allowed)
    missing = sorted(required - set(value))
    if unknown:
        raise ConfigError(f"{label} 包含未知字段：{', '.join(unknown)}")
    if missing:
        raise ConfigError(f"{label} 缺少字段：{', '.join(missing)}")
    return value


def _optional_text(value: Any, label: str) -> Optional[str]:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{label} 必须是非空字符串或 null")
    return value.strip()


def _names(value: Any, label: str, allowed: tuple[str, ...]) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigError(f"{label} 必须是字符串数组")
    if any(not isinstance(item, str) for item in value):
        raise ConfigError(f"{label} 必须是字符串数组")
    unknown = sorted(set(value) - set(allowed))
    if unknown:
        raise ConfigError(f"{label} 包含未知值：{', '.join(unknown)}")
    if len(value) != len(set(value)):
        raise ConfigError(f"{label} 不得包含重复值")
    return tuple(value)


def _project_roots(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ConfigError("modules.projects.roots 必须是字符串数组")
    roots = []
    for item in value:
        path = Path(item).expanduser()
        if not path.is_absolute():
            raise ConfigError("modules.projects.roots 必须全部使用绝对路径")
        normalized = str(path.absolute())
        if normalized not in roots:
            roots.append(normalized)
    if len(roots) != len(value):
        raise ConfigError("modules.projects.roots 不得包含重复值")
    return tuple(roots)


def _project_excludes(value: Any) -> tuple[str, ...]:
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ConfigError("modules.projects.exclude 必须是字符串数组")
    result = []
    for item in value:
        name = item.strip()
        if not name or Path(name).is_absolute() or "/" in name or name in {".", ".."}:
            raise ConfigError("modules.projects.exclude 只能包含相对目录名")
        if name in result:
            raise ConfigError("modules.projects.exclude 不得包含重复值")
        result.append(name)
    return tuple(result)


def _mirror_target(value: Any) -> str:
    if not isinstance(value, str) or not MIRROR_TARGET_PATTERN.fullmatch(value.strip()):
        raise ConfigError(
            "modules.mirror.target 必须是 SSH 目标 host:path，路径只允许字母、数字和 . _ ~ / -，"
            "例如 lab:lifeos-mirror"
        )
    if value.strip().startswith("-"):
        raise ConfigError("modules.mirror.target 不得以 - 开头")
    return value.strip()


def _normalize_repo_root(value: Any) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError("modules.git.repositories[].root 不能为空")
    expanded = os.path.expanduser(value.strip())
    if not os.path.isabs(expanded):
        raise ConfigError(f"modules.git.repositories[].root 必须是绝对路径：{value}")
    return os.path.realpath(expanded)


def _git_repositories(value: Any) -> tuple[GitRepositoryConfig, ...]:
    if not isinstance(value, list):
        raise ConfigError("modules.git.repositories 必须是数组")
    repos: list[GitRepositoryConfig] = []
    seen_keys: set[str] = set()
    seen_roots: set[str] = set()
    for index, raw in enumerate(value):
        item = _object(
            raw,
            f"modules.git.repositories[{index}]",
            {"key", "root", "enabled"},
            {"key", "root"},
        )
        key = str(item.get("key") or "").strip()
        if not GIT_REPO_KEY_PATTERN.fullmatch(key):
            raise ConfigError(f"仓库 key 非法：{key!r}")
        root = _normalize_repo_root(item.get("root"))
        enabled = item.get("enabled", True)
        if not isinstance(enabled, bool):
            raise ConfigError(f"仓库 enabled 必须是布尔值：{key}")
        folded_root = root.casefold()
        if key in seen_keys:
            raise ConfigError(f"仓库 key 重复：{key}")
        if folded_root in seen_roots:
            raise ConfigError(f"仓库 root 重复：{root}")
        seen_keys.add(key)
        seen_roots.add(folded_root)
        repos.append(GitRepositoryConfig(key=key, root=root, enabled=enabled))
    return tuple(sorted(repos, key=lambda repo: repo.key))


def normalize_config(payload: Any, path: Path, *, exists: bool) -> LifeOSConfig:
    root = _object(
        payload,
        "config",
        {"schema_version", "timezone", "modules"},
        {"schema_version", "timezone", "modules"},
    )
    if root.get("schema_version") != CONFIG_SCHEMA_VERSION:
        raise ConfigError(f"schema_version 必须为 {CONFIG_SCHEMA_VERSION}")
    timezone = root.get("timezone")
    if not isinstance(timezone, str) or not timezone.strip():
        raise ConfigError("timezone 必须是非空字符串")
    timezone = timezone.strip()
    try:
        ZoneInfo(timezone)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ConfigError(f"timezone 不可用：{timezone}") from exc

    modules = _object(
        root.get("modules"),
        "modules",
        {"dchat", "sessions", "project_sources", "projects", "mirror", "calendar", "git"},
        {"dchat", "sessions", "project_sources"},
    )
    calendar_enabled = False
    if modules.get("calendar") is not None:
        calendar = _object(modules.get("calendar"), "modules.calendar", {"enabled"}, {"enabled"})
        calendar_enabled = calendar.get("enabled")
        if not isinstance(calendar_enabled, bool):
            raise ConfigError("modules.calendar.enabled 必须是布尔值")
    git_repos: tuple[GitRepositoryConfig, ...] = ()
    if modules.get("git") is not None:
        git_section = _object(modules.get("git"), "modules.git", {"repositories"}, {"repositories"})
        git_repos = _git_repositories(git_section.get("repositories"))
    dchat = _object(
        modules.get("dchat"),
        "modules.dchat",
        {"enabled", "dws_wrapper"},
        {"enabled", "dws_wrapper"},
    )
    enabled = dchat.get("enabled")
    if not isinstance(enabled, bool):
        raise ConfigError("modules.dchat.enabled 必须是布尔值")
    wrapper = _optional_text(dchat.get("dws_wrapper"), "modules.dchat.dws_wrapper")
    if enabled and wrapper is None:
        raise ConfigError("启用 dchat 时必须配置 dws_wrapper")

    sessions = _object(
        modules.get("sessions"),
        "modules.sessions",
        {"sources"},
        {"sources"},
    )
    project_sources = _object(
        modules.get("project_sources"),
        "modules.project_sources",
        {"enabled"},
        {"enabled"},
    )
    projects_value = modules.get("projects") or {
        "roots": [],
        "exclude": list(DEFAULT_PROJECT_EXCLUDES),
    }
    projects = _object(
        projects_value,
        "modules.projects",
        {"roots", "exclude"},
        {"roots", "exclude"},
    )
    mirror_target = None
    if modules.get("mirror") is not None:
        mirror = _object(modules.get("mirror"), "modules.mirror", {"target"}, {"target"})
        mirror_target = _mirror_target(mirror.get("target"))
    return LifeOSConfig(
        path=path,
        exists=exists,
        timezone=timezone,
        dchat=DChatConfig(enabled, wrapper),
        session_sources=_names(
            sessions.get("sources"),
            "modules.sessions.sources",
            SUPPORTED_SESSION_SOURCES,
        ),
        project_sources=_names(
            project_sources.get("enabled"),
            "modules.project_sources.enabled",
            SUPPORTED_PROJECT_SOURCES,
        ),
        project_roots=_project_roots(projects.get("roots")),
        project_excludes=_project_excludes(projects.get("exclude")),
        mirror_target=mirror_target,
        calendar=CalendarConfig(calendar_enabled),
        git_repositories=git_repos,
    )


def load_config(
    value: Optional[str | os.PathLike[str]] = None,
    *,
    allow_missing: bool = True,
) -> LifeOSConfig:
    path = resolve_config_path(value)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        if not allow_missing:
            raise ConfigError(f"配置文件不存在：{path}")
        return normalize_config(default_payload(), path, exists=False)
    except OSError as exc:
        raise ConfigError(f"配置文件不可读：{path}（{exc}）") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置 JSON 无法解析：{path}（{exc}）") from exc
    return normalize_config(payload, path, exists=True)


def initialize_config(value: Optional[str | os.PathLike[str]] = None) -> Path:
    path = resolve_config_path(value)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    try:
        descriptor = os.open(path, flags, 0o600)
    except FileExistsError as exc:
        raise ConfigError(f"配置文件已存在：{path}") from exc
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(default_payload(), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
    except Exception:
        try:
            path.unlink()
        except OSError:
            pass
        raise
    os.chmod(path, 0o600)
    return path


def _atomic_write_config(path: Path, payload: Mapping[str, Any]) -> None:
    normalized = normalize_config(payload, path, exists=True)
    del normalized
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    descriptor, temporary_name = tempfile.mkstemp(prefix=".config-", dir=path.parent)
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_path, 0o600)
        os.replace(temporary_path, path)
        os.chmod(path, 0o600)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def _payload_for_update(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default_payload()
    except OSError as exc:
        raise ConfigError(f"配置文件不可读：{path}（{exc}）") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"配置 JSON 无法解析：{path}（{exc}）") from exc
    normalize_config(payload, path, exists=True)
    return dict(payload)


@contextlib.contextmanager
def _locked_config(path: Path):
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    lock_path = path.parent / ".lifeos-config.lock"
    lock_path.touch(exist_ok=True, mode=0o600)
    os.chmod(lock_path, 0o600)
    with lock_path.open("a+b") as handle:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def configure_dchat(
    dws_wrapper: str,
    value: Optional[str | os.PathLike[str]] = None,
) -> dict[str, Any]:
    wrapper = Path(dws_wrapper).expanduser()
    if not wrapper.is_absolute() or not wrapper.is_file():
        raise ConfigError("dws_wrapper 必须是存在的绝对文件")
    path = resolve_config_path(value)
    with _locked_config(path):
        payload = _payload_for_update(path)
        modules = dict(payload["modules"])
        desired: dict[str, Any] = {
            "enabled": True,
            "dws_wrapper": str(wrapper),
        }
        changed = modules.get("dchat") != desired or not path.exists()
        modules["dchat"] = desired
        payload["modules"] = modules
        if changed:
            _atomic_write_config(path, payload)
    return {"changed": changed, "configured": True, "path": str(path)}


def configure_calendar(
    enabled: bool = True,
    value: Optional[str | os.PathLike[str]] = None,
) -> dict[str, Any]:
    """Flip the calendar source; it reuses the approved DChat wrapper, so none is stored here."""

    path = resolve_config_path(value)
    with _locked_config(path):
        payload = _payload_for_update(path)
        modules = dict(payload["modules"])
        desired = {"enabled": bool(enabled)}
        changed = modules.get("calendar") != desired or not path.exists()
        modules["calendar"] = desired
        payload["modules"] = modules
        if changed:
            _atomic_write_config(path, payload)
    return {"changed": changed, "enabled": bool(enabled), "path": str(path)}


def configure_mirror(
    target: str,
    value: Optional[str | os.PathLike[str]] = None,
) -> dict[str, Any]:
    normalized = _mirror_target(target)
    path = resolve_config_path(value)
    with _locked_config(path):
        payload = _payload_for_update(path)
        modules = dict(payload["modules"])
        desired = {"target": normalized}
        changed = modules.get("mirror") != desired or not path.exists()
        modules["mirror"] = desired
        payload["modules"] = modules
        if changed:
            _atomic_write_config(path, payload)
    return {"changed": changed, "target": normalized, "path": str(path)}


def configure_project_root(
    action: str,
    root: str | os.PathLike[str],
    value: Optional[str | os.PathLike[str]] = None,
) -> dict[str, Any]:
    candidate = Path(root).expanduser().absolute()
    if action == "add" and not candidate.is_dir():
        raise ConfigError(f"项目发现根必须是存在的目录：{candidate}")
    if action not in {"add", "remove"}:
        raise ConfigError(f"未知项目发现根操作：{action}")
    path = resolve_config_path(value)
    with _locked_config(path):
        payload = _payload_for_update(path)
        modules = dict(payload["modules"])
        current = dict(modules.get("projects") or {
            "roots": [],
            "exclude": list(DEFAULT_PROJECT_EXCLUDES),
        })
        roots = list(current.get("roots") or [])
        normalized = str(candidate)
        if action == "add":
            changed = normalized not in roots
            if changed:
                roots.append(normalized)
        else:
            changed = normalized in roots
            if changed:
                roots.remove(normalized)
        current["roots"] = roots
        current.setdefault("exclude", list(DEFAULT_PROJECT_EXCLUDES))
        modules["projects"] = current
        payload["modules"] = modules
        if changed or not path.exists():
            _atomic_write_config(path, payload)
    return {
        "changed": changed,
        "action": action,
        "root": normalized,
        "roots": roots,
        "path": str(path),
    }


def configure_git_repo_add(
    key: str,
    root: str | os.PathLike[str],
    *,
    enabled: bool = True,
    value: Optional[str | os.PathLike[str]] = None,
) -> dict[str, Any]:
    repo_key = str(key or "").strip()
    if not GIT_REPO_KEY_PATTERN.fullmatch(repo_key):
        raise ConfigError(f"仓库 key 非法：{repo_key!r}")
    normalized_root = _normalize_repo_root(str(root))
    path = resolve_config_path(value)
    with _locked_config(path):
        payload = _payload_for_update(path)
        modules = dict(payload["modules"])
        current = _git_repositories((modules.get("git") or {}).get("repositories") or [])
        if any(item.key == repo_key for item in current):
            raise ConfigError(f"仓库 key 已存在：{repo_key}")
        added = GitRepositoryConfig(key=repo_key, root=normalized_root, enabled=bool(enabled))
        updated = sorted([*current, added], key=lambda item: item.key)
        modules["git"] = {"repositories": [item.to_dict() for item in updated]}
        payload["modules"] = modules
        _atomic_write_config(path, payload)
    return {"changed": True, "repository": added.to_dict(), "path": str(path)}


def configure_git_repo_update(
    key: str,
    *,
    root: Optional[str | os.PathLike[str]] = None,
    enabled: Optional[bool] = None,
    value: Optional[str | os.PathLike[str]] = None,
) -> dict[str, Any]:
    repo_key = str(key or "").strip()
    path = resolve_config_path(value)
    with _locked_config(path):
        payload = _payload_for_update(path)
        modules = dict(payload["modules"])
        current = _git_repositories((modules.get("git") or {}).get("repositories") or [])
        existing = next((item for item in current if item.key == repo_key), None)
        if existing is None:
            raise ConfigError(f"仓库 key 不存在：{repo_key}")
        revised = GitRepositoryConfig(
            key=existing.key,
            root=_normalize_repo_root(str(root)) if root is not None else existing.root,
            enabled=existing.enabled if enabled is None else bool(enabled),
        )
        changed = revised != existing
        updated = [revised if item.key == repo_key else item for item in current]
        modules["git"] = {"repositories": [item.to_dict() for item in updated]}
        payload["modules"] = modules
        if changed:
            _atomic_write_config(path, payload)
    return {"changed": changed, "repository": revised.to_dict(), "path": str(path)}


def configure_git_repo_delete(
    key: str,
    value: Optional[str | os.PathLike[str]] = None,
) -> dict[str, Any]:
    repo_key = str(key or "").strip()
    path = resolve_config_path(value)
    with _locked_config(path):
        payload = _payload_for_update(path)
        modules = dict(payload["modules"])
        current = _git_repositories((modules.get("git") or {}).get("repositories") or [])
        remaining = [item for item in current if item.key != repo_key]
        if len(remaining) == len(current):
            raise ConfigError(f"仓库 key 不存在：{repo_key}")
        modules["git"] = {"repositories": [item.to_dict() for item in remaining]}
        payload["modules"] = modules
        _atomic_write_config(path, payload)
    return {"changed": True, "key": repo_key, "path": str(path)}


__all__ = [
    "CONFIG_SCHEMA_VERSION",
    "CalendarConfig",
    "ConfigError",
    "DEFAULT_PROJECT_EXCLUDES",
    "DChatConfig",
    "GIT_REPO_KEY_PATTERN",
    "GitRepositoryConfig",
    "LifeOSConfig",
    "SUPPORTED_PROJECT_SOURCES",
    "SUPPORTED_SESSION_SOURCES",
    "default_payload",
    "configure_calendar",
    "configure_dchat",
    "configure_git_repo_add",
    "configure_git_repo_delete",
    "configure_git_repo_update",
    "configure_mirror",
    "configure_project_root",
    "initialize_config",
    "load_config",
    "normalize_config",
    "resolve_config_path",
]
