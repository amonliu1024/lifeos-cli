import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from lifeos_config.core import ConfigError, default_payload, normalize_config
from tests.test_project_records import CURRENT, REQUESTS, write_project
from tests.test_web import FIXTURE_DIR, write_report


REPO_DIR = Path(__file__).resolve().parents[1]
SCRIPT = REPO_DIR / "lifeos.py"
FAKE_RSYNC = """#!{python}
import os, shutil, sys
args = sys.argv[1:]
with open(os.environ["RSYNC_ARGS_FILE"], "w") as handle:
    handle.write("\\n".join(args))
print("cd+++++++ data/")
for source in args[args.index("--") + 1:-1]:
    shutil.copytree(source, os.path.join(os.environ["RSYNC_CAPTURE"], os.path.basename(source)))
sys.exit(int(os.environ.get("FAKE_RSYNC_EXIT", "0")))
"""


class MirrorCLITest(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary_directory.name)
        self.runtime = self.root / "runtime"
        self.config_path = self.root / "private" / "config.json"
        self.args_file = self.root / "rsync-args"
        bin_dir = self.root / "bin"
        bin_dir.mkdir()
        rsync = bin_dir / "rsync"
        rsync.write_text(FAKE_RSYNC.format(python=sys.executable), encoding="utf-8")
        rsync.chmod(0o755)
        self.environment = os.environ.copy()
        self.environment["HOME"] = str(self.root / "home")
        self.environment["LIFEOS_HOME"] = str(self.runtime)
        self.environment["LIFEOS_CONFIG"] = str(self.config_path)
        self.environment["PATH"] = f"{bin_dir}{os.pathsep}{self.environment['PATH']}"
        self.environment["RSYNC_ARGS_FILE"] = str(self.args_file)
        self.capture = self.root / "captured"
        self.capture.mkdir()
        self.environment["RSYNC_CAPTURE"] = str(self.capture)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def run_cli(self, *arguments, check=True):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *arguments],
            env=self.environment,
            check=check,
            text=True,
            capture_output=True,
        )

    def write_runtime(self):
        shutil.copytree(FIXTURE_DIR, self.runtime)
        os.chmod(self.runtime, 0o700)
        os.chmod(self.runtime / "work", 0o700)
        write_report(self.runtime / "reports")
        (self.runtime / "reports" / ".DS_Store").write_text("finder\n")
        (self.runtime / "evidence.sqlite").write_text("private\n")
        (self.runtime / ".state" / "backups").mkdir(parents=True)
        (self.runtime / ".state" / "backups" / "snap.json").write_text("private\n")

    def test_push_sends_necessary_data_and_published_site(self):
        self.write_runtime()
        self.run_cli("config", "mirror", "--target", "lab:lifeos-mirror")
        result = self.run_cli("push", "--json")

        payload = json.loads(result.stdout)
        self.assertEqual(1, payload["reports_published"])
        argv = self.args_file.read_text(encoding="utf-8").splitlines()
        self.assertIn("--delete", argv)
        self.assertNotIn("--dry-run", argv)
        self.assertEqual("lab:lifeos-mirror/", argv[-1])
        self.assertEqual(
            ["data", "site"], [Path(item).name for item in argv[argv.index("--") + 1:-1]]
        )

        data = self.capture / "data"
        self.assertEqual(
            {"work", "reports"},
            {path.name for path in data.iterdir()},
        )
        self.assertEqual(
            {"entries.json", "events.jsonl"},
            {path.name for path in (data / "work").iterdir()},
        )
        self.assertEqual(
            ["2026-08-29.md"],
            sorted(path.name for path in (data / "reports").rglob("*") if path.is_file()),
        )
        site = self.capture / "site"
        snapshot = json.loads((site / "api" / "snapshot").read_text(encoding="utf-8"))
        self.assertTrue(snapshot["published"])
        detail = json.loads((site / "api" / "reports" / "2026-08-29").read_text(encoding="utf-8"))
        self.assertIn("只读 Web 工作台", detail["body"])
        html = (site / "index.html").read_text(encoding="utf-8")
        script = (site / "assets" / "app.js").read_bytes()
        revision = hashlib.sha256(script).hexdigest()[:16]
        self.assertIn(f'src="assets/app.js?v={revision}"', html)
        # 站点可以挂在子路径（如 /lifeos/）下：前端只用相对路径引用资源和接口
        front = (site / "index.html", site / "assets" / "app.js", site / "assets" / "app.css")
        self.assertFalse([
            path.name for path in front
            if re.search(r"[\"'`(]/(assets|api)/", path.read_text(encoding="utf-8"))
        ])
        captured = [path.relative_to(self.capture).as_posix() for path in self.capture.rglob("*")]
        self.assertFalse(
            [item for item in captured if any(
                part in item for part in ("evidence.sqlite", ".state", "backups", "config", ".md.")
            )]
        )
        modes = {oct(path.stat().st_mode & 0o777) for path in data.rglob("*") if path.is_file()}
        self.assertEqual({"0o600"}, modes)

    def test_push_publishes_project_records_only_inside_the_site_snapshot(self):
        self.write_runtime()
        project = write_project(self.root / "projects", "good", CURRENT, REQUESTS)
        self.run_cli("project", "init", project.root, "--name", "合成项目")
        self.run_cli("config", "project-root", "add", str(self.root / "projects"))
        self.run_cli("config", "mirror", "--target", "lab:mirror")
        self.run_cli("push")

        snapshot = (self.capture / "site" / "api" / "snapshot").read_text(encoding="utf-8")
        payload = json.loads(snapshot)
        self.assertEqual(["导出报表"], [item["text"] for item in payload["requests"]])
        self.assertEqual(["上线导出报表"], [item["text"] for item in payload["progress"]])
        self.assertNotIn(str(self.root), snapshot)
        data = "".join(path.read_text(encoding="utf-8") for path in (self.capture / "data").rglob("*") if path.is_file())
        self.assertNotIn("导出报表", data)

    def test_dry_run_does_not_ask_rsync_to_write(self):
        self.write_runtime()
        self.run_cli("config", "mirror", "--target", "lab:mirror")
        result = self.run_cli("push", "-n", "--json")
        argv = self.args_file.read_text(encoding="utf-8").splitlines()
        self.assertIn("--dry-run", argv[:argv.index("--")])
        self.assertTrue(json.loads(result.stdout)["dry_run"])
        self.assertIn("cd+++++++ data/", result.stderr)

    def test_push_refuses_a_ledger_with_an_interrupted_work_transaction(self):
        self.write_runtime()
        self.run_cli("config", "mirror", "--target", "lab:mirror")
        (self.runtime / ".state" / ".work-transaction-interrupted").mkdir(parents=True)

        result = self.run_cli("push", "--json", check=False)

        self.assertNotEqual(0, result.returncode)
        self.assertIn("发现未完成的 Work 事务", result.stderr)
        self.assertFalse(self.args_file.exists())

    def test_push_stages_company_time_once_for_recovery_and_web(self):
        self.write_runtime()
        self.run_cli("company-time", "set", "2026-10-30", "--leave", "full")
        self.run_cli("company-time", "set", "2026-10-31", "--start", "10:00", "--end", "2026-11-01 00:40")
        self.run_cli("config", "mirror", "--target", "lab:mirror")
        self.run_cli("push")

        backup = self.capture / "data" / "company-time.json"
        snapshot = self.capture / "site" / "api" / "snapshot"
        records = json.loads(backup.read_text(encoding="utf-8"))
        self.assertEqual(
            {
                "2026-10-30": {"started_at": None, "ended_at": None, "leave": "full"},
                "2026-10-31": {"started_at": "2026-10-31T10:00+08:00", "ended_at": "2026-11-01T00:40+08:00"},
            },
            records,
        )
        self.assertEqual(records, json.loads(snapshot.read_text(encoding="utf-8"))["company_time"])
        self.assertEqual(0o600, backup.stat().st_mode & 0o777)
        self.assertFalse((self.capture / "data" / ".state").exists())

    def test_push_requires_configured_target(self):
        self.write_runtime()
        result = self.run_cli("push", check=False)
        self.assertEqual(1, result.returncode)
        self.assertIn("尚未配置镜像目标", result.stderr)
        self.assertFalse(self.args_file.exists())

    def test_rsync_failure_is_reported(self):
        self.write_runtime()
        self.run_cli("config", "mirror", "--target", "lab:mirror")
        self.environment["FAKE_RSYNC_EXIT"] = "255"
        result = self.run_cli("push", check=False)
        self.assertEqual(1, result.returncode)
        self.assertIn("rsync 退出码 255", result.stderr)

    def test_configure_rejects_non_ssh_targets(self):
        for target in (
            "/srv/lifeos", "lab:", "-oProxyCommand=x:y", "lab:-rf", "lab:a b",
            "lab:m;touch${IFS}x", "lab:$(id)", "lab:`id`", "lab:a|b", "lab:a&b", "lab:a'b",
        ):
            result = self.run_cli("config", "mirror", f"--target={target}", check=False)
            self.assertEqual(1, result.returncode, target)
        self.assertFalse(self.config_path.exists())

    def test_capabilities_report_mirror_state(self):
        before = json.loads(self.run_cli("capabilities", "--json").stdout)
        self.assertEqual("disabled", before["modules"]["mirror"]["status"])
        self.run_cli("config", "mirror", "--target", "lab:mirror")
        after = json.loads(self.run_cli("capabilities", "--json").stdout)
        self.assertEqual("ready", after["modules"]["mirror"]["status"])


class MirrorConfigTest(unittest.TestCase):
    def test_mirror_is_optional_and_strict(self):
        self.assertIsNone(
            normalize_config(default_payload(), Path("/synthetic"), exists=True).mirror_target
        )
        payload = default_payload()
        payload["modules"]["mirror"] = {"target": "lab:mirror", "password": "x"}
        with self.assertRaisesRegex(ConfigError, "未知字段"):
            normalize_config(payload, Path("/synthetic"), exists=True)


if __name__ == "__main__":
    unittest.main()
