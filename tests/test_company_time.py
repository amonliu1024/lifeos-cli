import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / "lifeos.py"


class CompanyTimeCLITest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        root = Path(self.temporary.name)
        self.ledger = root / "runtime" / "company-time.json"
        self.environment = {
            **os.environ,
            "LIFEOS_HOME": str(self.ledger.parent),
            "LIFEOS_CONFIG": str(root / "config.json"),
        }

    def command(self, *args):
        return [sys.executable, str(SCRIPT), "company-time", "set", *args]

    def set_time(self, *args, check=True):
        return subprocess.run(
            self.command(*args), env=self.environment,
            capture_output=True, text=True, check=check,
        )

    def read_ledger(self):
        return json.loads(self.ledger.read_text(encoding="utf-8"))

    def test_create_backfill_and_correct_the_same_cross_month_record(self):
        self.set_time("2026-10-31", "--start", "10:04")
        self.assertIsNone(self.read_ledger()["2026-10-31"]["ended_at"])

        result = self.set_time("2026-10-31", "--end", "2026-11-01 00:40")
        self.assertIn("2026-11-01 00:40", result.stdout)
        self.set_time("2026-10-31", "--end", "2026-11-01 00:32")
        self.assertEqual(
            {"2026-10-31": {"started_at": "2026-10-31T10:04+08:00", "ended_at": "2026-11-01T00:32+08:00"}},
            self.read_ledger(),
        )
        self.assertEqual(0o600, self.ledger.stat().st_mode & 0o777)
        self.assertFalse((self.ledger.parent / "work" / "entries.json").exists())

    def test_full_leave_can_be_read_and_cancelled_without_inventing_times(self):
        day = "2026-08-19"
        self.set_time(day, "--leave", "full")
        before = self.ledger.read_bytes()
        self.set_time(day, "--leave", "full")
        self.assertNotEqual(0, self.set_time(day, "--start", "09:00", check=False).returncode)
        self.assertEqual(before, self.ledger.read_bytes())
        result = subprocess.run(
            [sys.executable, str(SCRIPT), "company-time", "show", day],
            env=self.environment, capture_output=True, text=True, check=True,
        )
        self.assertEqual(f"{day}  全天请假", result.stdout.strip())
        self.set_time(day, "--leave", "none")
        self.assertEqual({}, self.read_ledger())

    def test_half_leave_and_time_updates_preserve_each_other(self):
        day = "2026-08-20"
        self.set_time(day, "--start", "13:00")
        self.set_time(day, "--leave", "am")
        self.set_time(day, "--end", "18:00")
        times = {"started_at": f"{day}T13:00+08:00", "ended_at": f"{day}T18:00+08:00"}
        self.assertEqual({**times, "leave": "am"}, self.read_ledger()[day])
        self.assertNotEqual(0, self.set_time(day, "--leave", "full", check=False).returncode)
        self.set_time(day, "--leave", "none")
        self.assertEqual(times, self.read_ledger()[day])

    def test_unrecognized_leave_data_cannot_enter_the_ledger_on_update(self):
        self.set_time("2026-08-21", "--leave", "pm")
        records = self.read_ledger()
        for invalid in ({"leave": "sick"}, {"reason": "private"}):
            records["2026-08-21"] = {"started_at": None, "ended_at": None, "leave": "pm", **invalid}
            self.ledger.write_text(json.dumps(records), encoding="utf-8")
            result = self.set_time("2026-08-22", "--start", "10:00", check=False)
            self.assertNotEqual(0, result.returncode)
            self.assertEqual(records, self.read_ledger())

    def test_invalid_change_keeps_the_previous_record(self):
        self.set_time("2026-10-31", "--start", "10:00")
        before = self.ledger.read_bytes()
        for args in (
            (),
            ("--end", "00:40"),
            ("--start", "2026-11-01 10:00"),
            ("--start", "25:00"),
        ):
            result = self.set_time("2026-10-31", *args, check=False)
            self.assertNotEqual(0, result.returncode, args)
            self.assertEqual(before, self.ledger.read_bytes())

    def test_concurrent_partial_updates_are_merged(self):
        day = "2026-11-20"
        with subprocess.Popen(self.command(day, "--start", "10:04"), env=self.environment) as start:
            self.set_time(day, "--end", "2026-11-21 00:40")
            self.assertEqual(0, start.wait(timeout=10))
        self.assertEqual(
            {"started_at": "2026-11-20T10:04+08:00", "ended_at": "2026-11-21T00:40+08:00"},
            self.read_ledger()[day],
        )
