import json
import os
import sqlite3
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path

from lifeos_evidence.db import TIMEZONE, EvidenceDB


SCRIPT = Path(__file__).resolve().parents[1] / "lifeos.py"


class BackupTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        root = Path(self.temp.name)
        self.data_dir = root / "runtime"
        self.backups = root / "backups"
        self.db = EvidenceDB(self.data_dir)
        self.add_turns(3)

    def tearDown(self):
        self.temp.cleanup()

    def add_turns(self, count):
        with self.db.connect_write() as conn:
            start = conn.execute("SELECT COUNT(*) FROM session_turns").fetchone()[0]
            for number in range(start, start + count):
                conn.execute(
                    "INSERT INTO session_turns VALUES (?, 'codex', 'conv', '标题', NULL, 0, 1, "
                    "'completed', 'complete', 0, NULL, 'hash', x'00', '2026-08-09T00:00:00+08:00')",
                    (f"SLC-{number}",),
                )

    def run_cli(self, *arguments, check=True):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "backup", "--to", str(self.backups), *arguments],
            env={**os.environ, "LIFEOS_HOME": str(self.data_dir)},
            capture_output=True, text=True, check=check,
        )

    def backup(self, *arguments):
        return json.loads(self.run_cli("--json", *arguments).stdout)

    def age(self, path, days):
        """把一份备份改成 ``days`` 天前存的。"""
        taken = datetime.now(TIMEZONE) - timedelta(days=days)
        target = self.backups / f"evidence-{taken:%Y%m%dT%H%M%S}.sqlite"
        Path(path).rename(target)
        return target

    def test_backup_is_a_private_single_file_that_restores_every_turn(self):
        result = self.backup()

        path = Path(result["path"])
        self.assertEqual([path], list(self.backups.iterdir()))
        self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
        self.assertEqual(0o700, stat.S_IMODE(self.backups.stat().st_mode))
        restored = Path(self.temp.name) / "restored"
        restored.mkdir()
        path.rename(restored / "evidence.sqlite")
        with EvidenceDB(restored).connect_read() as conn:
            self.assertEqual(3, conn.execute("SELECT COUNT(*) FROM session_turns").fetchone()[0])
        self.assertEqual([], EvidenceDB(restored).validate())

    def test_if_older_waits_until_the_latest_backup_is_old_enough(self):
        recent = self.age(self.backup()["path"], 6)
        skipped = self.backup("--if-older", "7")
        self.assertFalse(skipped["created"])
        self.assertEqual(str(recent), skipped["path"])

        self.age(recent, 7)
        self.assertTrue(self.backup("--if-older", "7")["created"])
        self.assertEqual(2, len(list(self.backups.iterdir())))

    def test_rotation_keeps_two_latest_but_never_drops_the_fullest(self):
        fullest = self.age(self.backup()["path"], 40)
        with self.db.connect_write() as conn:
            conn.execute("DELETE FROM session_turns WHERE slice_id = 'SLC-2'")
        second = self.age(self.backup()["path"], 30)
        third = self.age(self.backup()["path"], 20)

        shrunk = self.backup()

        self.assertEqual([str(second)], shrunk["removed"])
        self.assertEqual(str(fullest), shrunk["fewer_than"])
        self.assertEqual({fullest, third, Path(shrunk["path"])}, set(self.backups.iterdir()))

        self.age(shrunk["path"], 10)
        self.add_turns(5)
        grown = self.backup()
        self.assertIsNone(grown["fewer_than"])
        self.assertEqual(2, len(list(self.backups.iterdir())))

    def test_damaged_database_fails_and_leaves_existing_backups_alone(self):
        good = self.age(self.backup()["path"], 10)
        with sqlite3.connect(self.db.path) as conn:
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        self.db.path.write_bytes(b"not a database" * 400)

        failed = self.run_cli(check=False)

        self.assertEqual(1, failed.returncode)
        self.assertIn("错误", failed.stderr)
        self.assertNotIn("Traceback", failed.stderr)
        self.assertEqual([good], list(self.backups.iterdir()))


if __name__ == "__main__":
    unittest.main()
