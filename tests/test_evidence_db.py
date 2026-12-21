import os
import stat
import tempfile
import unittest
from pathlib import Path

from lifeos_config.core import (
    ConfigError,
    configure_git_repo_add,
    configure_git_repo_delete,
    configure_git_repo_update,
    load_config,
)
from lifeos_evidence import EvidenceDB, compress_json, decompress_json


class EvidenceDBTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temp.name)
        self.db = EvidenceDB(self.data_dir)

    def tearDown(self):
        self.temp.cleanup()

    def test_initialize_sets_private_mode_wal_and_scan_runs_roundtrip(self):
        self.assertFalse(self.db.exists())
        self.assertEqual([], self.db.validate())

        with self.db.connect_write() as conn:
            self.db.record_scan_run(
                conn,
                scan_id="GITSCAN-20260809T120000+0800-deadbeef",
                domain="git",
                source="git",
                window_from="2026-08-09T00:00:00+08:00",
                window_to="2026-08-10T00:00:00+08:00",
                status="complete",
                summary={"commits": 2},
                warnings=[],
            )

        self.assertTrue(self.db.exists())
        self.assertEqual(0o600, stat.S_IMODE(self.db.path.stat().st_mode))
        self.assertEqual([], self.db.validate())

        got = self.db.latest_scan_run(
            domain="git",
            window_from="2026-08-09T00:00:00+08:00",
            window_to="2026-08-10T00:00:00+08:00",
        )
        self.assertIsNotNone(got)
        self.assertEqual("GITSCAN-20260809T120000+0800-deadbeef", got["scan_id"])
        self.assertEqual({"commits": 2}, got["summary"])

        covering = self.db.covering_scan_run(
            domain="git",
            window_from="2026-08-09T06:00:00+08:00",
            window_to="2026-08-09T18:00:00+08:00",
        )
        self.assertEqual(got["scan_id"], covering["scan_id"])

        os.chmod(self.db.path, 0o644)
        self.assertTrue(any("权限" in item["problem"] for item in self.db.validate()))

    def test_zlib_json_roundtrip_preserves_unicode(self):
        payload = {"text": "今天完成了统一证据库", "items": [1, 2, 3]}
        blob = compress_json(payload)
        self.assertIsInstance(blob, bytes)
        self.assertEqual(payload, decompress_json(blob))

    def test_config_git_repositories_crud_and_uniqueness(self):
        cfg_path = self.data_dir / "config.json"
        repo_a = self.data_dir / "repo-a"
        repo_b = self.data_dir / "repo-b"
        repo_a.mkdir()
        repo_b.mkdir()

        added = configure_git_repo_add("alpha", repo_a, value=cfg_path)
        self.assertTrue(added["changed"])
        self.assertEqual(1, len(load_config(cfg_path).git_repositories))

        with self.assertRaises(ConfigError):
            configure_git_repo_add("alpha", repo_b, value=cfg_path)
        with self.assertRaises(ConfigError):
            configure_git_repo_add("beta", repo_a, value=cfg_path)

        updated = configure_git_repo_update("alpha", root=repo_b, enabled=False, value=cfg_path)
        self.assertTrue(updated["changed"])
        loaded = load_config(cfg_path).git_repositories[0]
        self.assertEqual(("alpha", os.path.realpath(repo_b), False), (loaded.key, loaded.root, loaded.enabled))

        deleted = configure_git_repo_delete("alpha", value=cfg_path)
        self.assertTrue(deleted["changed"])
        self.assertEqual((), load_config(cfg_path).git_repositories)


if __name__ == "__main__":
    unittest.main()
