import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from lifeos_config.core import default_payload


REPO_DIR = Path(__file__).resolve().parents[1]
SCRIPT = REPO_DIR / "lifeos.py"
MINE = ("Synthetic User", "synthetic@example.invalid")
COLLEAGUE = ("Colleague", "colleague@example.invalid")
WINDOW = ("--from", "2026-08-15", "--to", "2026-08-16")


@unittest.skipUnless(shutil.which("git"), "git executable is required")
class GitCLITest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        base = Path(self.temporary_directory.name).resolve()
        self.data_dir = base / "lifeos"
        self.projects_root = base / "projects"
        self.remotes = base / "remotes"
        for path in (self.data_dir, self.projects_root, self.remotes):
            path.mkdir()
        config = default_payload()
        config["modules"]["projects"]["roots"] = [str(self.projects_root)]
        config_path = base / "config.json"
        config_path.write_text(json.dumps(config), encoding="utf-8")
        global_config = base / "gitconfig"
        global_config.write_text("[init]\n\tdefaultBranch = main\n", encoding="utf-8")
        self.environment = {
            **os.environ,
            "LIFEOS_HOME": str(self.data_dir),
            "LIFEOS_CONFIG": str(config_path),
            "GIT_CONFIG_GLOBAL": str(global_config),
            "GIT_CONFIG_NOSYSTEM": "1",
        }

    def run_git(self, *arguments, env=None):
        return subprocess.run(
            ["git", *map(str, arguments)],
            env=env or self.environment, check=True, text=True, capture_output=True,
        )

    def project(self, key, status="active", parent=None):
        root = (parent or self.projects_root) / key
        root.mkdir(parents=True)
        (root / "lifeos-project.json").write_text(json.dumps({
            "schema_version": 1, "project_key": key, "name": key, "aliases": [],
            "scope": "project", "status": status, "sources": {},
        }), encoding="utf-8")
        return root

    def checkout(self, path, identity=MINE):
        self.run_git("init", path)
        self.identify(path, identity)
        return path

    def identify(self, path, identity):
        if identity:
            self.run_git("-C", path, "config", "user.name", identity[0])
            self.run_git("-C", path, "config", "user.email", identity[1])

    def commit(self, path, message, timestamp="2026-08-15T18:20:00+08:00", author=None):
        (path / "file.txt").write_text(message + "\n", encoding="utf-8")
        self.run_git("-C", path, "add", "file.txt")
        env = {**self.environment, "GIT_AUTHOR_DATE": timestamp, "GIT_COMMITTER_DATE": timestamp}
        extra = [f"--author={author[0]} <{author[1]}>"] if author else []
        self.run_git("-C", path, "commit", *extra, "-m", message, "-m", "Synthetic body", env=env)

    def run_lifeos(self, *arguments, check=True):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *map(str, arguments)],
            env=self.environment, check=check, text=True, capture_output=True,
        )

    def run_json(self, *arguments, check=True):
        return json.loads(self.run_lifeos(*arguments, "--json", check=check).stdout)

    def test_new_checkout_is_scanned_without_registration_and_keeps_minimal_evidence(self):
        repository = self.checkout(self.project("alpha") / "代码 仓")
        self.commit(repository, "feat: add Git evidence")
        self.commit(repository, "outside daily window", "2026-08-16T01:00:00+08:00")

        payload = self.run_json("git", "scan", *WINDOW)

        self.assertEqual("complete", payload["status"])
        commit, = payload["repositories"][0]["commits"]
        self.assertEqual(
            {"repo_key", "project_key", "sha", "committed_at", "commit_message"}, set(commit)
        )
        self.assertEqual(("代码 仓", "alpha"), (commit["repo_key"], commit["project_key"]))
        self.assertEqual("feat: add Git evidence\n\nSynthetic body", commit["commit_message"])
        self.assertEqual("2026-08-15T18:20:00+08:00", commit["committed_at"])
        shown = self.run_json("git", "show", payload["scan_id"])
        self.assertEqual([commit["sha"]], [item["sha"] for item in shown["commits"]])
        listed = self.run_json("git", "list", "--project", "alpha", *WINDOW)
        self.assertEqual([commit["sha"]], [item["sha"] for item in listed["commits"]])
        self.assertEqual([], self.run_json("git", "validate")["findings"])

    def test_scan_keeps_only_commits_made_with_the_checkout_email(self):
        repository = self.checkout(self.project("alpha") / "app")
        self.commit(repository, "mine", author=("Other Name", MINE[1].upper()))
        self.commit(repository, "theirs", author=COLLEAGUE)
        payload = self.run_json("git", "scan", *WINDOW)
        self.assertEqual(
            ["mine\n\nSynthetic body"],
            [item["commit_message"] for item in payload["repositories"][0]["commits"]],
        )

    def test_one_unusable_repository_does_not_stop_the_others(self):
        healthy = self.checkout(self.project("alpha") / "app")
        self.commit(healthy, "mine")
        anonymous = self.checkout(self.projects_root / "alpha" / "no-email", identity=None)
        (anonymous / "file.txt").write_text("x", encoding="utf-8")
        self.run_git("-C", anonymous, "add", "file.txt")
        self.run_git(
            "-C", anonymous, "-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit", "-m", "x"
        )

        result = self.run_lifeos("git", "scan", *WINDOW, "--json", check=False)

        self.assertEqual(1, result.returncode)
        payload = json.loads(result.stdout)
        self.assertEqual("partial", payload["status"])
        by_key = {item["repo_key"]: item for item in payload["repositories"]}
        self.assertEqual(1, len(by_key["app"]["commits"]))
        self.assertEqual("failed", by_key["no-email"]["status"])
        self.assertIn("user.email", by_key["no-email"]["warnings"][0])

    def test_archived_projects_are_listed_but_not_scanned(self):
        for key, status in (("alpha", "active"), ("retired", "archived")):
            self.commit(self.checkout(self.project(key, status) / f"{key}-app"), "mine")
        listed = self.run_json("git", "repos", "list")["repositories"]
        self.assertEqual(
            {"alpha-app": False, "retired-app": True},
            {item["key"]: item["archived"] for item in listed},
        )
        scanned = self.run_json("git", "scan", *WINDOW)
        self.assertEqual(["alpha-app"], [item["repo_key"] for item in scanned["repositories"]])
        refused = self.run_lifeos("git", "scan", *WINDOW, "--repo-key", "retired-app", check=False)
        self.assertIn("没有找到在采集的仓库：retired-app", refused.stderr)

    def test_checkouts_sharing_a_directory_name_fail_visibly(self):
        for key in ("alpha", "beta"):
            self.commit(self.checkout(self.project(key) / "app"), key)
        result = self.run_lifeos("git", "scan", *WINDOW, "--json", check=False)
        self.assertEqual(1, result.returncode)
        repository, = json.loads(result.stdout)["repositories"]
        self.assertIn("同名的仓库目录", repository["warnings"][0])
        self.assertIn(str(self.projects_root / "beta" / "app"), repository["warnings"][0])
        findings = self.run_json("git", "validate", check=False)["findings"]
        self.assertEqual(["repo:app"], [item["scope"] for item in findings])

    def test_scan_refuses_when_a_project_root_cannot_be_walked(self):
        self.projects_root.rmdir()
        result = self.run_lifeos("git", "scan", *WINDOW, check=False)
        self.assertEqual(1, result.returncode)
        self.assertIn("可能漏掉仓库", result.stderr)

    def test_validate_reports_widened_evidence_db_permissions(self):
        self.checkout(self.project("alpha") / "app")
        scan_id = self.run_json("git", "scan", *WINDOW)["scan_id"]
        os.chmod(self.data_dir / "evidence.sqlite", 0o644)

        result = self.run_lifeos("git", "validate", "--scan", scan_id, "--json", check=False)
        self.assertEqual(1, result.returncode)
        findings = json.loads(result.stdout)["findings"]
        self.assertTrue(any("文件权限" in item["problem"] for item in findings))

    def test_rescan_deduplicates_commits_in_evidence_sqlite(self):
        self.commit(self.checkout(self.project("alpha") / "app"), "dedupe commit")
        for _ in range(2):
            self.run_json("git", "scan", *WINDOW)
        self.assertEqual(1, self.run_json("git", "list", *WINDOW)["total"])
        self.assertEqual(2, self.run_json("git", "scans")["total"])


if __name__ == "__main__":
    unittest.main()
