"""Private Git commit evidence backed by unified ``evidence.sqlite`` and global config."""

from __future__ import annotations

import re
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

from lifeos_config.core import (
    ConfigError,
    configure_git_repo_add,
    configure_git_repo_delete,
    configure_git_repo_update,
    load_config,
)
from lifeos_evidence import EvidenceDB, EvidenceDBError, now_iso, parse_epoch_ms

from .core import GIT_SHA_RE, REPO_KEY_RE, GitEvidenceError, Repository, _parse_git_datetime


TIMEZONE = ZoneInfo("Asia/Shanghai")
SCHEMA_VERSION = 1
SCAN_ID_RE = re.compile(r"^GITSCAN-[0-9]{8}T[0-9]{6}[+-][0-9]{4}-[0-9a-f]{8}$")


class GitStoreError(RuntimeError):
    """Raised when Git evidence storage or configuration is missing or malformed."""


def _summary_count(summary: Mapping[str, Any], key: str) -> int:
    value = summary.get(key)
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise GitStoreError(f"Git scan summary.{key} 必须是非负整数")
    return value


class GitStore:
    """Manage Git commit evidence in ``evidence.sqlite`` and repository config in ``config.json``."""

    def __init__(
        self,
        data_dir: str | Path,
        *,
        config_path: Optional[str | Path] = None,
    ):
        self.data_dir = Path(data_dir).expanduser()
        self.db = EvidenceDB(self.data_dir)
        self.config_path = Path(config_path).expanduser() if config_path else None

    # ---- repository registry (backed by global config.json) --------------

    def load_registry(self) -> List[Repository]:
        try:
            config = load_config(self.config_path, allow_missing=True)
        except ConfigError as exc:
            raise GitStoreError(str(exc)) from exc
        return [
            Repository(key=item.key, root=item.root, enabled=item.enabled)
            for item in config.git_repositories
        ]

    def add_repository(self, repository: Repository) -> Dict[str, Any]:
        try:
            return configure_git_repo_add(
                repository.key,
                repository.root,
                enabled=repository.enabled,
                value=self.config_path,
            )
        except ConfigError as exc:
            raise GitStoreError(str(exc)) from exc

    def update_repository(
        self,
        key: str,
        *,
        root: Optional[str] = None,
        enabled: Optional[bool] = None,
    ) -> Dict[str, Any]:
        try:
            return configure_git_repo_update(
                key,
                root=root,
                enabled=enabled,
                value=self.config_path,
            )
        except ConfigError as exc:
            raise GitStoreError(str(exc)) from exc

    def delete_repository(self, key: str) -> Dict[str, Any]:
        try:
            return configure_git_repo_delete(key, value=self.config_path)
        except ConfigError as exc:
            raise GitStoreError(str(exc)) from exc

    def select_repositories(self, keys: Optional[Sequence[str]] = None) -> List[Repository]:
        repositories = self.load_registry()
        if keys:
            selected: List[Repository] = []
            by_key = {item.key: item for item in repositories}
            for key in keys:
                if key not in by_key:
                    raise GitStoreError(f"仓库 key 不存在：{key}")
                if by_key[key].enabled:
                    selected.append(by_key[key])
            return selected
        return [item for item in repositories if item.enabled]

    # ---- scans & commits (backed by evidence.sqlite) ---------------------

    def new_scan_id(self) -> str:
        stamp = datetime.now(TIMEZONE).strftime("%Y%m%dT%H%M%S%z")
        return f"GITSCAN-{stamp}-{uuid.uuid4().hex[:8]}"

    def validate_scan(self, payload: Any) -> None:
        if not isinstance(payload, Mapping):
            raise GitStoreError("Git scan 必须是对象")
        if payload.get("schema_version") != SCHEMA_VERSION:
            raise GitStoreError(f"Git scan schema_version 必须为 {SCHEMA_VERSION}")
        scan_id = payload.get("scan_id")
        if not isinstance(scan_id, str) or not SCAN_ID_RE.fullmatch(scan_id):
            raise GitStoreError(f"Git scan scan_id 非法：{scan_id}")
        if payload.get("status") not in {"complete", "partial", "failed"}:
            raise GitStoreError(f"Git scan status 非法：{payload.get('status')}")
        window = payload.get("window")
        if not isinstance(window, Mapping) or not window.get("from") or not window.get("to"):
            raise GitStoreError("Git scan 缺少 window.from/to")
        repositories = payload.get("repositories")
        if not isinstance(repositories, list):
            raise GitStoreError("Git scan repositories 必须是数组")
        seen_repositories: set[str] = set()
        total_commits = 0
        failures = 0
        for index, repository in enumerate(repositories):
            if not isinstance(repository, Mapping):
                raise GitStoreError(f"Git scan repositories[{index}] 必须是对象")
            key = str(repository.get("repo_key") or "")
            if not REPO_KEY_RE.fullmatch(key):
                raise GitStoreError(f"Git scan repo_key 非法：{key}")
            if key in seen_repositories:
                raise GitStoreError(f"Git scan repo_key 重复：{key}")
            seen_repositories.add(key)
            if repository.get("status") not in {"complete", "failed"}:
                raise GitStoreError(f"Git scan repository status 非法：{key}")
            if repository.get("status") == "failed":
                failures += 1
            if not isinstance(repository.get("project_key"), str) or not repository.get("project_key"):
                raise GitStoreError(f"Git scan 缺少 project_key：{key}")
            commits = repository.get("commits")
            if not isinstance(commits, list):
                raise GitStoreError(f"Git scan commits 必须是数组：{key}")
            seen_shas: set[str] = set()
            for commit in commits:
                if not isinstance(commit, Mapping):
                    raise GitStoreError(f"Git scan commit 必须是对象：{key}")
                sha = str(commit.get("sha") or "")
                if not GIT_SHA_RE.fullmatch(sha):
                    raise GitStoreError(f"Git scan commit SHA 非法：{sha}")
                if sha in seen_shas:
                    raise GitStoreError(f"Git scan commit SHA 重复：{key}@{sha}")
                seen_shas.add(sha)
                if not commit.get("committed_at"):
                    raise GitStoreError(f"Git scan commit 缺少 committed_at：{key}@{sha}")
                try:
                    _parse_git_datetime(str(commit["committed_at"]))
                except (GitEvidenceError, TypeError, ValueError) as exc:
                    raise GitStoreError(f"Git scan committed_at 非法：{key}@{sha}") from exc
                if not isinstance(commit.get("commit_message"), str):
                    raise GitStoreError(f"Git scan commit 缺少 commit_message：{key}@{sha}")
            total_commits += len(commits)
        summary = payload.get("summary")
        if not isinstance(summary, Mapping):
            raise GitStoreError("Git scan 缺少 summary")
        repos_total = _summary_count(summary, "repos_total")
        repos_complete = _summary_count(summary, "repos_complete")
        repos_failed = _summary_count(summary, "repos_failed")
        commits_count = _summary_count(summary, "commits")
        if repos_total != len(repositories):
            raise GitStoreError("Git scan summary.repos_total 与 repositories 不一致")
        if repos_complete != len(repositories) - failures:
            raise GitStoreError("Git scan summary.repos_complete 与 repositories 不一致")
        if repos_failed != failures:
            raise GitStoreError("Git scan summary.repos_failed 与 repositories 不一致")
        if commits_count != total_commits:
            raise GitStoreError("Git scan summary.commits 与 repositories 不一致")
        expected_status = "complete" if failures == 0 else "failed" if not repos_complete else "partial"
        if payload["status"] != expected_status:
            raise GitStoreError(f"Git scan status 与仓库结果不一致：{payload['status']} != {expected_status}")

    def write_scan(self, manifest: Mapping[str, Any]) -> Dict[str, Any]:
        payload = dict(manifest)
        captured_at = str(payload.get("captured_at") or now_iso())
        payload["captured_at"] = captured_at
        scan_id = payload.get("scan_id") or self.new_scan_id()
        if not isinstance(scan_id, str) or not SCAN_ID_RE.fullmatch(scan_id):
            raise GitStoreError(f"scan_id 非法：{scan_id}")
        payload["scan_id"] = scan_id
        self.validate_scan(payload)

        warnings: List[str] = []
        for repo in payload["repositories"]:
            for warning in repo.get("warnings") or []:
                warnings.append(f"{repo['repo_key']}: {warning}")

        try:
            with self.db.connect_write() as conn:
                for repo in payload["repositories"]:
                    for commit in repo.get("commits") or []:
                        conn.execute(
                            """
                            INSERT INTO git_commits(
                                repo_key, sha, project_key, committed_at,
                                commit_message, truncated, captured_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?)
                            ON CONFLICT(repo_key, sha) DO UPDATE SET
                                project_key = excluded.project_key,
                                committed_at = excluded.committed_at,
                                commit_message = excluded.commit_message,
                                truncated = excluded.truncated,
                                captured_at = excluded.captured_at
                            """,
                            (
                                commit["repo_key"],
                                commit["sha"],
                                commit["project_key"],
                                commit["committed_at"],
                                commit["commit_message"],
                                1 if commit.get("commit_message_truncated") else 0,
                                captured_at,
                            ),
                        )
                self.db.record_scan_run(
                    conn,
                    scan_id=scan_id,
                    domain="git",
                    source="git",
                    window_from=payload["window"]["from"],
                    window_to=payload["window"]["to"],
                    status=payload["status"],
                    captured_at=captured_at,
                    summary=payload["summary"],
                    warnings=warnings,
                )
        except EvidenceDBError as exc:
            raise GitStoreError(str(exc)) from exc
        return payload

    def list_scans(
        self,
        from_value: Optional[str] = None,
        to_value: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        try:
            return self.db.list_scan_runs(
                domain="git",
                window_from=from_value,
                window_to=to_value,
                limit=500,
            )
        except EvidenceDBError as exc:
            raise GitStoreError(str(exc)) from exc

    def latest_scan(self, from_value: str, to_value: str) -> Optional[Dict[str, Any]]:
        try:
            return self.db.latest_scan_run(
                domain="git", window_from=from_value, window_to=to_value
            )
        except EvidenceDBError as exc:
            raise GitStoreError(str(exc)) from exc

    def query_commits(
        self,
        from_value: Optional[str] = None,
        to_value: Optional[str] = None,
        *,
        project_key: Optional[str] = None,
        repo_key: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        if not self.db.exists():
            return []
        query = "SELECT * FROM git_commits WHERE 1=1"
        params: List[Any] = []
        if project_key:
            query += " AND project_key = ?"
            params.append(project_key)
        if repo_key:
            query += " AND repo_key = ?"
            params.append(repo_key)
        query += " ORDER BY committed_at ASC, repo_key ASC, sha ASC"
        from_ms = parse_epoch_ms(from_value) if from_value else None
        to_ms = parse_epoch_ms(to_value) if to_value else None
        try:
            with self.db.connect_read() as conn:
                rows = conn.execute(query, params).fetchall()
        except EvidenceDBError as exc:
            raise GitStoreError(str(exc)) from exc
        result: List[Dict[str, Any]] = []
        for row in rows:
            ts_ms = parse_epoch_ms(row["committed_at"])
            if from_ms is not None and ts_ms < from_ms:
                continue
            if to_ms is not None and ts_ms >= to_ms:
                continue
            item: Dict[str, Any] = {
                "repo_key": row["repo_key"],
                "project_key": row["project_key"],
                "sha": row["sha"],
                "committed_at": row["committed_at"],
                "commit_message": row["commit_message"],
            }
            if row["truncated"]:
                item["commit_message_truncated"] = True
            result.append(item)
        return result

    def read_scan(self, scan_id: str) -> Dict[str, Any]:
        if not SCAN_ID_RE.fullmatch(str(scan_id or "")):
            raise GitStoreError(f"scan_id 非法：{scan_id}")
        try:
            run = self.db.get_scan_run(scan_id, domain="git")
        except EvidenceDBError as exc:
            raise GitStoreError(str(exc)) from exc
        if run is None:
            raise GitStoreError(f"scan 不存在：{scan_id}")
        commits = self.query_commits(run["window"]["from"], run["window"]["to"])
        by_repo: Dict[str, List[Dict[str, Any]]] = {}
        for commit in commits:
            by_repo.setdefault(commit["repo_key"], []).append(commit)
        repositories = [
            {
                "repo_key": repo_key,
                "project_key": items[0]["project_key"],
                "commits": items,
            }
            for repo_key, items in sorted(by_repo.items())
        ]
        return {
            "schema_version": SCHEMA_VERSION,
            "scan_id": run["scan_id"],
            "captured_at": run["captured_at"],
            "status": run["status"],
            "window": run["window"],
            "summary": run["summary"],
            "warnings": run["warnings"],
            "repositories": repositories,
            "commits": commits,
        }

    def validate(self, scan_id: Optional[str] = None) -> List[Dict[str, str]]:
        findings: List[Dict[str, str]] = []
        try:
            self.load_registry()
        except GitStoreError as exc:
            findings.append({"scope": "repos", "problem": str(exc)})
        findings.extend(self.db.validate())
        if scan_id:
            if not SCAN_ID_RE.fullmatch(scan_id):
                raise GitStoreError(f"scan_id 非法：{scan_id}")
            try:
                if self.db.get_scan_run(scan_id, domain="git") is None:
                    findings.append({"scope": scan_id, "problem": f"scan 不存在：{scan_id}"})
            except EvidenceDBError as exc:
                findings.append({"scope": scan_id, "problem": str(exc)})
        return findings
