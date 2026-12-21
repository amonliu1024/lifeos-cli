"""Views derived from the dynamic Project Catalog for the other domains."""

from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterable, Mapping

from lifeos_config.core import ConfigError

from .catalog import CatalogFinding, ProjectCatalog, discover_projects


def catalog_for_work() -> ProjectCatalog:
    """Keep core Work readable when project discovery configuration is broken."""

    try:
        return discover_projects()
    except ConfigError as exc:
        return ProjectCatalog(
            roots=(),
            projects=(),
            findings=(CatalogFinding("config_error", str(exc)),),
            complete=False,
        )


def projects_payload(catalog: ProjectCatalog | None = None) -> Dict[str, Any]:
    """Project identities for Work views; Work itself stores only ``project_key``."""

    resolved = catalog or catalog_for_work()
    return {
        "projects": [
            {
                "project_key": item.project_key,
                "name": item.name,
                "aliases": list(item.aliases),
                "scope": item.scope,
                "status": item.status,
            }
            for item in resolved.projects
        ]
    }


def project_linkage_findings(
    entries: Iterable[Mapping[str, Any]],
    catalog: ProjectCatalog | None = None,
) -> list[str]:
    """Name every project that entries point at but discovery cannot find."""

    resolved = catalog or catalog_for_work()
    counts: Dict[str, int] = {}
    for entry in entries:
        key = entry.get("project")
        if key and key not in resolved.by_key:
            counts[key] = counts.get(key, 0) + 1
    return [
        f"有 {count} 笔挂在找不到的项目上：{key}"
        for key, count in sorted(counts.items())
    ]


def project_map_payload(_data_dir: Path | None = None) -> Dict[str, Any]:
    return project_map_from_catalog(discover_projects())


def project_map_from_catalog(catalog: ProjectCatalog) -> Dict[str, Any]:
    return {
        "schema_version": 1,
        "projects": [
            {
                "key": item.project_key,
                "title": item.name,
                "roots": [item.root],
            }
            for item in catalog.projects
        ],
        "catalog": {
            "complete": catalog.complete,
            "findings": [item.to_dict() for item in catalog.findings],
        },
    }


def dchat_project_rows(
    _data_dir: Path | None = None, *, active_only: bool = False
) -> list[Dict[str, Any]]:
    """Declared groups; scans pass ``active_only`` so archived projects stop collecting."""

    catalog = discover_projects()
    by_vid: Dict[str, list[str]] = {}
    for project in catalog.active_projects if active_only else catalog.projects:
        for chat in project.sources.get("dchat", {}).get("groups", []):
            by_vid.setdefault(chat["vid"], []).append(project.project_key)
    return [
        {"conversation_id": vid, "projects": sorted(set(keys))}
        for vid, keys in sorted(by_vid.items())
    ]


__all__ = [
    "catalog_for_work",
    "dchat_project_rows",
    "project_linkage_findings",
    "project_map_from_catalog",
    "project_map_payload",
    "projects_payload",
]
