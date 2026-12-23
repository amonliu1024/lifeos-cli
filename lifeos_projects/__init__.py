"""Shared project-manifest contract for LifeOS domains."""

from .manifest import (
    MANIFEST_NAME,
    SCHEMA_VERSION,
    ProjectManifestError,
    load_manifest,
    resolve_manifest_path,
)
from .catalog import ProjectCatalog, discover_projects
from .records import project_records
from .registry import (
    catalog_for_work,
    dchat_project_rows,
    project_linkage_findings,
    project_map_payload,
    projects_payload,
)

__all__ = [
    "MANIFEST_NAME",
    "SCHEMA_VERSION",
    "ProjectManifestError",
    "ProjectCatalog",
    "catalog_for_work",
    "dchat_project_rows",
    "discover_projects",
    "load_manifest",
    "project_linkage_findings",
    "project_map_payload",
    "project_records",
    "projects_payload",
    "resolve_manifest_path",
]
