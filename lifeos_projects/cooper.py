"""List, add and delete the Cooper entry points declared in project manifests."""

from __future__ import annotations

from typing import Any

from .catalog import CatalogProject, ProjectCatalog
from .groups import require_project
from .manifest import update_manifest
from .validation import ProjectManifestError


def _resources(project: CatalogProject) -> list[dict[str, Any]]:
    return project.sources.get("cooper", {}).get("resources", [])


def _owners(catalog: ProjectCatalog, link: str, *, excluding: str) -> list[str]:
    return [
        project.project_key for project in catalog.projects
        if project.project_key != excluding
        and any(item["link"] == link for item in _resources(project))
    ]


def list_resources(
    catalog: ProjectCatalog,
    *,
    project_key: str | None = None,
    query: str | None = None,
) -> list[dict[str, Any]]:
    """Return one row per declaration, archived projects included.

    ``query`` matches part of the name or of the link, so a bare resource ID works.
    """

    if project_key:
        require_project(catalog, project_key)
    wanted = (query or "").casefold()
    return [
        {"project_key": project.project_key, "project_name": project.name, **item}
        for project in catalog.projects
        if not project_key or project.project_key == project_key
        for item in _resources(project)
        if wanted in item["name"].casefold() or wanted in item["link"].casefold()
    ]


def add_resource(
    catalog: ProjectCatalog, project_key: str, *, link: str, name: str, description: str
) -> dict[str, Any]:
    """Declare one Cooper entry point and report which other projects declare it."""

    project = require_project(catalog, project_key)
    link = link.strip()

    def change(manifest: dict[str, Any]) -> None:
        resources = manifest["sources"].setdefault("cooper", {"resources": []})["resources"]
        if any(item["link"] == link for item in resources):
            raise ProjectManifestError(f"{project_key} 已登记这个链接：{link}")
        resources.append({"link": link, "name": name, "description": description})

    manifest = update_manifest(project.manifest_path, change)
    return {
        "project_key": project_key,
        **manifest["sources"]["cooper"]["resources"][-1],
        "manifest_path": project.manifest_path,
        "other_projects": _owners(catalog, link, excluding=project_key),
    }


def delete_resource(catalog: ProjectCatalog, project_key: str, *, link: str) -> dict[str, Any]:
    """Remove one Cooper entry point from a project and return the removed entry."""

    project = require_project(catalog, project_key)
    link = link.strip()
    others = _owners(catalog, link, excluding=project_key)
    removed: dict[str, Any] = {}

    def change(manifest: dict[str, Any]) -> None:
        resources = manifest["sources"].get("cooper", {}).get("resources", [])
        index = next((i for i, item in enumerate(resources) if item["link"] == link), None)
        if index is None:
            raise ProjectManifestError(
                f"{project_key} 没有登记这个链接：{link}"
                + (f"。登记它的项目：{'、'.join(others)}" if others else "")
            )
        removed.update(resources.pop(index))

    update_manifest(project.manifest_path, change)
    return {"project_key": project_key, **removed, "other_projects": others}


__all__ = ["add_resource", "delete_resource", "list_resources"]
