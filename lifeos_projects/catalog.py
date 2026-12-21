"""Dynamic discovery of ``lifeos-project.json`` manifests and local Git checkouts."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from lifeos_config.core import LifeOSConfig, load_config

from .manifest import (
    MANIFEST_NAME,
    SCHEMA_VERSION,
    ProjectManifestError,
    create_manifest,
    load_manifest,
)


HARD_FINDING_CODES = {
    "config_error",
    "invalid_manifest",
    "key_conflict",
    "missing_root",
    "scan_error",
}


@dataclass(frozen=True)
class CatalogFinding:
    code: str
    message: str
    paths: tuple[str, ...] = ()
    project_key: str | None = None

    @property
    def severity(self) -> str:
        return "error" if self.code in HARD_FINDING_CODES else "warning"

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "paths": list(self.paths),
            "project_key": self.project_key,
        }


@dataclass(frozen=True)
class CatalogProject:
    project_key: str
    name: str
    aliases: tuple[str, ...]
    scope: str
    status: str
    sources: dict[str, Any]
    manifest_path: str
    root: str

    @property
    def archived(self) -> bool:
        return self.status == "archived"

    def to_dict(self) -> dict[str, Any]:
        return {
            "project_key": self.project_key,
            "name": self.name,
            "aliases": list(self.aliases),
            "scope": self.scope,
            "status": self.status,
            "sources": self.sources,
            "manifest_path": self.manifest_path,
            "root": self.root,
        }


@dataclass(frozen=True)
class ProjectCatalog:
    roots: tuple[str, ...]
    projects: tuple[CatalogProject, ...]
    findings: tuple[CatalogFinding, ...]
    complete: bool
    repositories: tuple[str, ...] = ()

    @property
    def active_projects(self) -> tuple[CatalogProject, ...]:
        """Projects still collected from; archived ones only keep their identity."""

        return tuple(item for item in self.projects if not item.archived)

    @property
    def by_key(self) -> dict[str, CatalogProject]:
        return {item.project_key: item for item in self.projects}

    @property
    def hard_findings(self) -> tuple[CatalogFinding, ...]:
        return tuple(
            item for item in self.findings if item.code in HARD_FINDING_CODES
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "complete": self.complete,
            "roots": list(self.roots),
            "projects": [item.to_dict() for item in self.projects],
            "findings": [item.to_dict() for item in self.findings],
            "summary": {
                "roots": len(self.roots),
                "projects": len(self.projects),
                "archived": len(self.projects) - len(self.active_projects),
                "findings": len(self.findings),
                "errors": len(self.hard_findings),
            },
        }


def _scan_root(root: Path, excludes: set[str]) -> tuple[list[Path], list[str]]:
    """Walk one root once, returning its manifests and Git checkout directories.

    Only a ``.git`` directory marks a checkout: linked worktrees and submodules
    use a ``.git`` file and share the history of a repository found elsewhere.
    """

    def raise_error(error: OSError) -> None:
        raise error

    manifests: list[Path] = []
    repositories: list[str] = []
    for current, directories, files in os.walk(
        root, followlinks=False, onerror=raise_error
    ):
        if ".git" in directories and not (Path(current) / ".git").is_symlink():
            repositories.append(str(Path(current).absolute()))
        directories[:] = sorted(
            name
            for name in directories
            if name != ".git"
            and name not in excludes
            and not (Path(current) / name).is_symlink()
        )
        if MANIFEST_NAME in files:
            manifests.append(Path(current) / MANIFEST_NAME)
    return manifests, repositories


def discover_projects(config: LifeOSConfig | None = None) -> ProjectCatalog:
    resolved = config or load_config()
    roots = tuple(resolved.project_roots)
    excludes = set(resolved.project_excludes)
    findings: list[CatalogFinding] = []
    candidates: list[CatalogProject] = []
    seen_manifest_paths: set[str] = set()
    repositories: set[str] = set()
    complete = True

    for raw_root in roots:
        root = Path(raw_root)
        if not root.is_dir():
            complete = False
            findings.append(CatalogFinding(
                "missing_root",
                f"项目发现根不存在或不是目录：{root}",
                (str(root),),
            ))
            continue
        try:
            paths, found_repositories = _scan_root(root, excludes)
        except OSError as exc:
            complete = False
            findings.append(CatalogFinding(
                "scan_error",
                f"项目发现根扫描失败：{root}（{exc}）",
                (str(root),),
            ))
            continue
        repositories.update(found_repositories)
        for path in paths:
            normalized_path = str(path.absolute())
            if normalized_path in seen_manifest_paths:
                continue
            seen_manifest_paths.add(normalized_path)
            try:
                manifest = load_manifest(path)
            except ProjectManifestError as exc:
                findings.append(CatalogFinding(
                    "invalid_manifest",
                    str(exc),
                    (str(path),),
                ))
                continue
            candidates.append(CatalogProject(
                project_key=manifest["project_key"],
                name=manifest["name"],
                aliases=tuple(manifest["aliases"]),
                scope=manifest["scope"],
                status=manifest["status"],
                sources=manifest["sources"],
                manifest_path=normalized_path,
                root=str(path.parent.absolute()),
            ))

    by_key: dict[str, list[CatalogProject]] = {}
    for project in candidates:
        by_key.setdefault(project.project_key, []).append(project)
    valid: list[CatalogProject] = []
    for key, values in sorted(by_key.items()):
        if len(values) == 1:
            valid.append(values[0])
            continue
        paths = tuple(sorted(item.manifest_path for item in values))
        findings.append(CatalogFinding(
            "key_conflict",
            f"project_key 同时存在于多个当前清单：{key}",
            paths,
            key,
        ))

    name_owners: dict[str, list[CatalogProject]] = {}
    for project in valid:
        for name in (project.name, *project.aliases):
            name_owners.setdefault(name.casefold(), []).append(project)
    for ambiguous_key, values in name_owners.items():
        keys = sorted({item.project_key for item in values})
        if len(keys) < 2:
            continue
        display = next(
            name
            for item in values
            for name in (item.name, *item.aliases)
            if name.casefold() == ambiguous_key
        )
        findings.append(CatalogFinding(
            "name_ambiguous",
            f"项目名称或别名存在歧义：{display}（{', '.join(keys)}）",
            tuple(sorted({item.manifest_path for item in values})),
        ))

    return ProjectCatalog(
        roots=roots,
        projects=tuple(sorted(valid, key=lambda item: item.project_key)),
        findings=tuple(findings),
        complete=complete,
        repositories=tuple(sorted(repositories)),
    )


def init_project(
    catalog: ProjectCatalog,
    root: str | Path,
    *,
    name: str,
    project_key: str | None = None,
    aliases: list[str] | None = None,
    scope: str = "project",
) -> Path:
    """Create an active project's manifest with no sources and return its path.

    The key and names must be free across the catalog, archived projects included,
    because Work entries and evidence keep referring to them.
    """

    directory = Path(os.path.abspath(Path(root).expanduser()))
    if not directory.is_dir():
        raise ProjectManifestError(f"项目目录不存在：{directory}")
    if not catalog.complete:
        reasons = "；".join(item.message for item in catalog.hard_findings)
        raise ProjectManifestError(f"现有项目没有扫描完整，无法确认是否重复：{reasons}")
    key = project_key or directory.name
    names = [name, *(aliases or [])]
    for finding in catalog.findings:
        if finding.project_key == key:
            raise ProjectManifestError(f"{finding.message}（{'、'.join(finding.paths)}）")
    wanted = {item.strip().casefold() for item in names}
    for project in catalog.projects:
        if project.project_key == key:
            raise ProjectManifestError(f"project_key 已被使用：{key}（{project.root}）")
        for used in (project.name, *project.aliases):
            if used.casefold() in wanted:
                raise ProjectManifestError(
                    f"名称或别名已被 {project.project_key} 使用：{used}（{project.root}）"
                )
    return create_manifest(directory, {
        "schema_version": SCHEMA_VERSION,
        "project_key": key,
        "name": name,
        "aliases": aliases or [],
        "scope": scope,
        "status": "active",
        "sources": {"dchat": {"groups": []}, "cooper": {"resources": []}},
    })


__all__ = [
    "CatalogFinding",
    "CatalogProject",
    "HARD_FINDING_CODES",
    "ProjectCatalog",
    "discover_projects",
    "init_project",
]
