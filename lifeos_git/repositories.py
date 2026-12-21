"""Local checkouts found under the project roots, attributed to their project."""

from __future__ import annotations

from pathlib import Path
from typing import Dict, List, Optional, Sequence

from lifeos_projects.catalog import ProjectCatalog
from lifeos_projects.registry import project_map_from_catalog
from lifeos_sessions.projects import ProjectMap

from .core import GitEvidenceError, Repository


def discovered_repositories(catalog: ProjectCatalog) -> List[Repository]:
    """Every checkout the Catalog walk found, including those of archived projects."""

    if not catalog.complete:
        raise GitEvidenceError(
            "项目目录没有扫描完整，可能漏掉仓库：" + "；".join(
                item.message for item in catalog.hard_findings
            )
        )
    project_map = ProjectMap.from_dict(project_map_from_catalog(catalog))
    roots_by_name: Dict[str, List[str]] = {}
    for root in catalog.repositories:
        roots_by_name.setdefault(Path(root).name, []).append(root)
    repositories = []
    for name, roots in sorted(roots_by_name.items()):
        for root in roots:
            project_key = project_map.resolve(root).project_key
            project = catalog.by_key.get(project_key)
            repositories.append(Repository(
                key=name,
                root=root,
                project_key=project_key,
                archived=bool(project and project.archived),
            ))
    return repositories


def collected_repositories(
    catalog: ProjectCatalog, keys: Optional[Sequence[str]] = None
) -> List[Repository]:
    """Repositories the daily scan reads: archived projects no longer collect.

    A commit is stored under its repository name, so two live checkouts sharing
    one directory name become a single failed row instead of mixed evidence.
    """

    by_name: Dict[str, List[Repository]] = {}
    for item in discovered_repositories(catalog):
        if not item.archived:
            by_name.setdefault(item.key, []).append(item)
    unknown = sorted(set(keys or ()) - set(by_name))
    if unknown:
        raise GitEvidenceError(
            f"没有找到在采集的仓库：{'、'.join(unknown)}；用 lab lifeos git repos list 查看"
        )
    result = []
    for name in sorted(set(keys) if keys else by_name):
        first, *others = by_name[name]
        result.append(first if not others else Repository(
            key=name,
            root=first.root,
            project_key=first.project_key,
            problem=(
                "有同名的仓库目录，提交分不清属于哪个，请改掉其中一个目录名："
                + "、".join(item.root for item in by_name[name])
            ),
        ))
    return result


__all__ = ["collected_repositories", "discovered_repositories"]
