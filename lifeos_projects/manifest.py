"""The project-owned ``lifeos-project.json`` core contract."""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import re
import stat
import tempfile
from pathlib import Path
from typing import Any, Callable, Iterator

from .sources import normalize_sources
from .validation import ProjectManifestError, object_value, string_list, text

MANIFEST_NAME = "lifeos-project.json"
SCHEMA_VERSION = 1
SCOPES = {"project", "project-group"}
STATUSES = {"active", "archived"}
TOP_LEVEL_FIELDS = {
    "schema_version",
    "project_key",
    "name",
    "aliases",
    "scope",
    "status",
    "sources",
}
PROJECT_KEY_PATTERN = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)*$")


def resolve_manifest_path(value: str | Path) -> Path:
    path = Path(value).expanduser()
    if path.name != MANIFEST_NAME or path.is_dir():
        path = path / MANIFEST_NAME
    return Path(os.path.abspath(path))


def normalize_manifest(payload: Any) -> dict[str, Any]:
    root = object_value(
        payload,
        MANIFEST_NAME,
        allowed=TOP_LEVEL_FIELDS,
        required=TOP_LEVEL_FIELDS,
    )
    schema_version = root.get("schema_version")
    if schema_version != SCHEMA_VERSION:
        raise ProjectManifestError(f"schema_version 必须为 {SCHEMA_VERSION}")
    project_key = text(root.get("project_key"), "project_key")
    if not PROJECT_KEY_PATTERN.fullmatch(project_key):
        raise ProjectManifestError("project_key 必须使用小写 kebab-case")
    name = text(root.get("name"), "name")
    aliases = string_list(root.get("aliases"), "aliases")
    if name in aliases:
        raise ProjectManifestError("aliases 不得重复项目 name")
    scope = text(root.get("scope"), "scope")
    if scope not in SCOPES:
        raise ProjectManifestError(
            f"scope 必须为以下值之一：{', '.join(sorted(SCOPES))}"
        )
    status = text(root.get("status"), "status")
    if status not in STATUSES:
        raise ProjectManifestError(
            f"status 必须为以下值之一：{', '.join(sorted(STATUSES))}"
        )
    return {
        "schema_version": SCHEMA_VERSION,
        "project_key": project_key,
        "name": name,
        "aliases": aliases,
        "scope": scope,
        "status": status,
        "sources": normalize_sources(root.get("sources")),
    }


def load_manifest(value: str | Path) -> dict[str, Any]:
    path = resolve_manifest_path(value)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ProjectManifestError(f"缺少项目清单：{path}") from exc
    except OSError as exc:
        raise ProjectManifestError(f"项目清单不可读：{path}（{exc}）") from exc
    except json.JSONDecodeError as exc:
        raise ProjectManifestError(f"项目清单 JSON 无法解析：{path}（{exc}）") from exc
    return normalize_manifest(payload)


def create_manifest(value: str | Path, payload: dict[str, Any]) -> Path:
    """Validate ``payload`` and write it as a new manifest, never replacing one."""

    path = resolve_manifest_path(value)
    content = json.dumps(normalize_manifest(payload), ensure_ascii=False, indent=2) + "\n"
    try:
        handle = path.open("x", encoding="utf-8")
    except FileExistsError as exc:
        raise ProjectManifestError(f"项目清单已存在，未改动：{path}") from exc
    except OSError as exc:
        raise ProjectManifestError(f"项目清单写入失败：{path}（{exc}）") from exc
    try:
        with handle:
            handle.write(content)
    except OSError as exc:
        path.unlink(missing_ok=True)
        raise ProjectManifestError(f"项目清单写入失败：{path}（{exc}）") from exc
    return path


@contextlib.contextmanager
def _locked_directory(directory: Path) -> Iterator[None]:
    """Serialize writers on the project root; replacing the file would drop a lock on it."""

    descriptor = os.open(directory, os.O_RDONLY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        os.close(descriptor)


def update_manifest(
    value: str | Path, change: Callable[[dict[str, Any]], None]
) -> dict[str, Any]:
    """Apply ``change`` to the current manifest, then validate and atomically replace it."""

    path = resolve_manifest_path(value).resolve()
    try:
        with _locked_directory(path.parent):
            manifest = load_manifest(path)
            change(manifest)
            manifest = normalize_manifest(manifest)
            descriptor, temporary_name = tempfile.mkstemp(
                prefix=f".{MANIFEST_NAME}-", dir=path.parent
            )
            temporary_path = Path(temporary_name)
            try:
                with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                    json.dump(manifest, handle, ensure_ascii=False, indent=2)
                    handle.write("\n")
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(temporary_path, stat.S_IMODE(path.stat().st_mode))
                os.replace(temporary_path, path)
            finally:
                temporary_path.unlink(missing_ok=True)
    except OSError as exc:
        raise ProjectManifestError(f"项目清单写入失败：{path}（{exc}）") from exc
    return manifest


__all__ = [
    "MANIFEST_NAME",
    "SCHEMA_VERSION",
    "ProjectManifestError",
    "create_manifest",
    "load_manifest",
    "normalize_manifest",
    "resolve_manifest_path",
    "update_manifest",
]
