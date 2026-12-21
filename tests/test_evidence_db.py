import os
import stat
import tempfile
import unittest
from pathlib import Path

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


if __name__ == "__main__":
    unittest.main()
