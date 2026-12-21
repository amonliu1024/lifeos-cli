import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from lifeos_config.core import default_payload
from tests.test_sessions_smartwork_engine import write_engine_session


REPO_DIR = Path(__file__).resolve().parents[1]
SCRIPT = REPO_DIR / "lifeos.py"


class SessionsCLIIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.home = self.root / "home"
        self.runtime = self.root / "runtime"
        self.home.mkdir()
        self.runtime.mkdir()
        self.config_path = self.root / "config.json"
        config = default_payload()
        config["modules"]["projects"]["roots"] = [str(self.root)]
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        codex_fixture = Path(__file__).parent / "fixtures" / "sessions" / "codex"
        shutil.copytree(codex_fixture, self.home / ".codex")
        claude_fixture = Path(__file__).parent / "fixtures" / "sessions" / "claude" / "projects"
        shutil.copytree(claude_fixture, self.home / ".claude" / "projects")
        write_engine_session(self.home / ".SmartWork")
        self.environment = {
            **os.environ,
            "HOME": str(self.home),
            "LIFEOS_HOME": str(self.runtime),
            "LIFEOS_CONFIG": str(self.config_path),
            "PYTHONPYCACHEPREFIX": str(self.root / "pycache"),
        }

    def tearDown(self):
        self.temporary_directory.cleanup()

    def run_cli(self, *arguments):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "sessions", *arguments],
            env=self.environment,
            text=True,
            capture_output=True,
            check=False,
        )

    def test_scan_list_show_validate_and_repeat_are_a_runnable_loop(self):
        scan_arguments = (
            "scan",
            "--source",
            "codex",
            "--from",
            "2026-08-08T00:00:00Z",
            "--to",
            "2026-08-09T00:00:00Z",
            "--json",
        )
        first = self.run_cli(*scan_arguments)
        self.assertEqual(1, first.returncode, first.stderr)
        first_manifest = json.loads(first.stdout)
        self.assertEqual("partial", first_manifest["status"])
        self.assertGreater(first_manifest["sources"][0]["stats"]["created"], 0)

        scans = self.run_cli(
            "scans",
            "--from",
            "2026-08-08T00:00:00Z",
            "--to",
            "2026-08-09T00:00:00Z",
            "--status",
            "partial",
            "--json",
        )
        self.assertEqual(0, scans.returncode, scans.stderr)
        scan_records = json.loads(scans.stdout)
        self.assertEqual(first_manifest["scan_id"], scan_records[0]["scan_id"])
        self.assertTrue(scan_records[0]["manifest_valid"])
        self.assertEqual("partial", scan_records[0]["status"])
        self.assertEqual("codex", scan_records[0]["sources"][0]["source"])

        other_window = self.run_cli(
            "scans",
            "--from",
            "2026-08-09T00:00:00Z",
            "--to",
            "2026-08-10T00:00:00Z",
            "--json",
        )
        self.assertEqual(0, other_window.returncode, other_window.stderr)
        self.assertEqual([], json.loads(other_window.stdout))

        listed = self.run_cli("list", "--query", "已检查", "--json")
        self.assertEqual(0, listed.returncode, listed.stderr)
        items = json.loads(listed.stdout)
        self.assertTrue(items)
        shown = self.run_cli("show", items[0]["slice_id"], "--json")
        self.assertEqual(0, shown.returncode, shown.stderr)
        self.assertEqual(items[0]["slice_id"], json.loads(shown.stdout)["slice_id"])
        validated = self.run_cli("validate")
        self.assertEqual(0, validated.returncode, validated.stderr)

        second = self.run_cli(*scan_arguments)
        self.assertEqual(1, second.returncode, second.stderr)
        second_manifest = json.loads(second.stdout)
        self.assertGreater(second_manifest["sources"][0]["stats"]["reused"], 0)
        self.assertEqual(0, second_manifest["sources"][0]["stats"]["files_read"])

    def test_invalid_window_and_read_only_validate_do_not_create_store(self):
        invalid = self.run_cli(
            "scan",
            "--source",
            "codex",
            "--from",
            "2026-08-08T00:00:00",
            "--to",
            "2026-08-09T00:00:00Z",
        )
        self.assertEqual(2, invalid.returncode)
        self.assertFalse((self.runtime / "sessions").exists())
        validated = self.run_cli("validate")
        self.assertEqual(1, validated.returncode)
        self.assertFalse((self.runtime / "sessions").exists())
        listed = self.run_cli("list", "--json")
        self.assertEqual(0, listed.returncode)
        self.assertEqual([], json.loads(listed.stdout))
        scans = self.run_cli(
            "scans",
            "--from",
            "2026-08-08T00:00:00Z",
            "--to",
            "2026-08-09T00:00:00Z",
            "--json",
        )
        self.assertEqual(0, scans.returncode)
        self.assertEqual([], json.loads(scans.stdout))
        self.assertNotIn("Traceback", listed.stderr)

    def test_projects_are_derived_read_only_from_discovered_manifest(self):
        project_root = self.root / "space-workplace-management-system"
        project_root.mkdir()
        manifest = project_root / "lifeos-project.json"
        manifest.write_text(json.dumps({
            "schema_version": 1,
            "project_key": "space-workplace-management-system",
            "name": "空间与工位管理系统",
            "aliases": [],
            "scope": "project",
            "sources": {"dchat": {"groups": []}, "cooper": {"resources": []}},
        }, ensure_ascii=False), encoding="utf-8")
        result = self.run_cli("projects", "--json")
        self.assertEqual(0, result.returncode, result.stderr)
        payload = json.loads(result.stdout)
        self.assertEqual("project-catalog/lifeos-project.json", payload["authority"])
        self.assertEqual(str(project_root), payload["projects"][0]["roots"][0])
        removed = self.run_cli("projects", "add", "--key", "another", "--root", "/another")
        self.assertEqual(2, removed.returncode)

    def test_pack_and_smartwork_scan_are_runnable_public_interfaces(self):
        scanned = self.run_cli(
            "scan",
            "--source",
            "smartwork",
            "--from",
            "2026-08-08T00:00:00Z",
            "--to",
            "2026-08-09T00:00:00Z",
            "--json",
        )
        self.assertEqual(0, scanned.returncode, scanned.stderr)
        manifest = json.loads(scanned.stdout)
        self.assertEqual(1, manifest["sources"][0]["stats"]["created"])
        listed = self.run_cli("list", "--source", "smartwork", "--json")
        self.assertEqual(["sw-engine"], [item["conversation"]["id"] for item in json.loads(listed.stdout)])

        packed = self.run_cli(
            "pack",
            "--from",
            "2026-08-08T00:00:00Z",
            "--to",
            "2026-08-09T00:00:00Z",
            "--max-bytes",
            "20000",
            "--json",
        )
        self.assertEqual(0, packed.returncode, packed.stderr)
        pack = json.loads(packed.stdout)
        self.assertTrue(pack["pack_id"].startswith("PAK-"))
        self.assertTrue(pack["activities"])
        self.assertLessEqual(pack["byte_size"], 20000)
        self.assertEqual(pack["byte_size"], len(packed.stdout.encode("utf-8")))

    def test_transcript_covers_every_slice_of_a_three_source_day(self):
        window = ("--from", "2026-08-07T16:00:00Z", "--to", "2026-08-08T16:00:00Z")
        sources = [value for name in ("codex", "claude", "smartwork") for value in ("--source", name)]
        # The fixtures hold a corrupt record on purpose, so the scan is partial.
        self.assertEqual(1, self.run_cli("scan", *sources, *window).returncode)
        stored = {
            item["slice_id"]: json.loads(self.run_cli("show", item["slice_id"], "--json").stdout)
            for item in json.loads(self.run_cli("list", *window, "--json").stdout)
        }
        self.assertEqual({"codex", "claude", "smartwork"}, {item["source"] for item in stored.values()})

        result = self.run_cli("transcript", "--day", "2026-08-08", "--json")
        self.assertEqual(0, result.returncode, result.stderr)
        page = json.loads(result.stdout)
        self.assertIsNone(page["next_offset"])
        self.assertEqual(set(stored), {turn["slice_id"] for turn in page["turns"]})
        for turn in page["turns"]:
            blocks = stored[turn["slice_id"]]["blocks"]
            self.assertEqual(
                [block["text"].strip() for block in blocks if block["origin"] == "user" and not block["context"]],
                [message["text"] for message in turn["messages"] if message["by"] == "self"],
            )
            replies = [block["text"].strip() for block in blocks if block["origin"] == "agent"]
            self.assertEqual(replies[-1:], [turn["reply"]["text"]] if turn["reply"] else [])
        text = self.run_cli("transcript", "--day", "2026-08-08")
        self.assertTrue(text.stdout.startswith("# 2026-08-08 对话稿"), text.stderr)
        self.assertTrue(text.stdout.endswith("[完]\n"))
        self.assertEqual(2, self.run_cli("transcript", "--day", "2026-8-8").returncode)

    def test_public_help_exposes_only_agent_sources_and_no_persistent_scope(self):
        sessions_help = self.run_cli("--help")
        self.assertEqual(0, sessions_help.returncode, sessions_help.stderr)
        self.assertIn("Agent 应用会话", sessions_help.stdout)
        self.assertIn("可展示 Activity 骨架", sessions_help.stdout)
        self.assertNotIn("全量 Activity 骨架", sessions_help.stdout)
        self.assertNotIn("D-Chat", sessions_help.stdout)
        self.assertNotIn("scope", sessions_help.stdout)

        scan_help = self.run_cli("scan", "--help")
        self.assertEqual(0, scan_help.returncode, scan_help.stderr)
        self.assertIn("codex", scan_help.stdout)
        self.assertIn("claude", scan_help.stdout)
        self.assertIn("smartwork", scan_help.stdout)
        self.assertIn("SOURCE:CONVERSATION-ID", scan_help.stdout)
        self.assertNotIn("--scope", scan_help.stdout)

        unqualified = self.run_cli(
            "scan",
            "--source",
            "codex",
            "--from",
            "2026-08-08T00:00:00Z",
            "--to",
            "2026-08-09T00:00:00Z",
            "--include",
            "thread-codex-1",
        )
        self.assertEqual(2, unqualified.returncode)
        self.assertIn("source:conversation-id", unqualified.stderr)

        mismatched = self.run_cli(
            "scan",
            "--source",
            "codex",
            "--from",
            "2026-08-08T00:00:00Z",
            "--to",
            "2026-08-09T00:00:00Z",
            "--include",
            "smartwork:sw-main",
        )
        self.assertEqual(2, mismatched.returncode)
        self.assertIn("必须同时出现在 --source 中", mismatched.stderr)

        removed = self.run_cli("scope")
        self.assertEqual(2, removed.returncode)

    def test_sessions_help_exposes_write_apply_and_irreversible_boundaries(self):
        scan_help = self.run_cli("scan", "--help").stdout
        self.assertIn("写入私有 Sessions 派生存储", scan_help)

        rebuild_help = self.run_cli("rebuild", "--help").stdout
        self.assertIn("staging", rebuild_help)
        self.assertIn("--apply", rebuild_help)
        self.assertIn("active Sessions", rebuild_help)

        prune_help = self.run_cli("prune", "--help").stdout
        self.assertIn("dry-run", prune_help)
        self.assertIn("--apply", prune_help)
        self.assertIn("不可逆", prune_help)

        validate_help = self.run_cli("validate", "--help").stdout
        self.assertIn("不创建、不修复", validate_help)


if __name__ == "__main__":
    unittest.main()
