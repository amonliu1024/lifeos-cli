"""List, add and delete the DChat groups declared in project manifests."""

from __future__ import annotations

from typing import Any

from .catalog import CatalogProject, ProjectCatalog
from .manifest import update_manifest
from .validation import ProjectManifestError


def _groups(project: CatalogProject) -> list[dict[str, Any]]:
    return project.sources.get("dchat", {}).get("groups", [])


def require_project(catalog: ProjectCatalog, project_key: str) -> CatalogProject:
    project = catalog.by_key.get(project_key)
    if project is not None:
        return project
    for finding in catalog.findings:
        if finding.project_key == project_key:
            raise ProjectManifestError(f"{finding.message}（{'、'.join(finding.paths)}）")
    raise ProjectManifestError(
        f"没有找到项目：{project_key}。当前项目：{'、'.join(catalog.by_key) or '无'}"
    )


def list_groups(
    catalog: ProjectCatalog,
    *,
    project_key: str | None = None,
    query: str | None = None,
) -> list[dict[str, Any]]:
    """Return one row per collected group with every active project declaring it."""

    if project_key:
        require_project(catalog, project_key)
    rows: dict[str, dict[str, Any]] = {}
    for project in catalog.active_projects:
        for group in _groups(project):
            row = rows.setdefault(
                group["vid"], {"vid": group["vid"], "names": [], "projects": []}
            )
            if group["name"] not in row["names"]:
                row["names"].append(group["name"])
            row["projects"].append({
                "project_key": project.project_key,
                "project_name": project.name,
                "description": group["description"],
            })
    selected = [
        row for row in rows.values()
        if (not project_key or project_key in {item["project_key"] for item in row["projects"]})
        and (not query or query == row["vid"]
             or any(query.casefold() in name.casefold() for name in row["names"]))
    ]
    return sorted(selected, key=lambda row: (row["names"][0], row["vid"]))


def add_group(
    catalog: ProjectCatalog, project_key: str, *, vid: str, name: str, description: str
) -> str:
    """Declare one group in a project manifest and return the manifest path."""

    project = require_project(catalog, project_key)
    if project.archived:
        raise ProjectManifestError(f"{project_key} 已归档，不再采集群聊，不能登记")

    def change(manifest: dict[str, Any]) -> None:
        groups = manifest["sources"].setdefault("dchat", {"groups": []})["groups"]
        if any(item["vid"] == vid for item in groups):
            raise ProjectManifestError(f"{project_key} 已登记这个群：{vid}")
        groups.append({"vid": vid, "name": name, "description": description})

    update_manifest(project.manifest_path, change)
    return project.manifest_path


def delete_group(catalog: ProjectCatalog, project_key: str, *, vid: str) -> dict[str, Any]:
    """Remove one group declaration and return the removed entry."""

    project = require_project(catalog, project_key)
    removed: dict[str, Any] = {}

    def change(manifest: dict[str, Any]) -> None:
        groups = manifest["sources"].get("dchat", {}).get("groups", [])
        index = next((i for i, item in enumerate(groups) if item["vid"] == vid), None)
        if index is None:
            owners = [
                item.project_key for item in catalog.projects
                if any(group["vid"] == vid for group in _groups(item))
            ]
            raise ProjectManifestError(
                f"{project_key} 没有登记这个群：{vid}"
                + (f"。登记它的项目：{'、'.join(owners)}" if owners else "")
            )
        removed.update(groups.pop(index))

    update_manifest(project.manifest_path, change)
    return removed


__all__ = ["add_group", "delete_group", "list_groups", "require_project"]
