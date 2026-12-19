import json
import os
import random
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from lifeos_calendar.store import CalendarStore  # noqa: E402
from lifeos_config.core import default_payload  # noqa: E402
from lifeos_reports import store  # noqa: E402
from lifeos_reports.timeledger import build_ledger, render_ledger  # noqa: E402
from lifeos_sessions.core import AdapterResult, ConversationSlice, TimeWindow  # noqa: E402
from lifeos_sessions.projects import ProjectMap  # noqa: E402
from lifeos_sessions.store import SessionsStore  # noqa: E402

SCRIPT = Path(__file__).resolve().parent.parent / "lifeos.py"
DAY = "2026-08-10"
ROOT = "/synthetic/Ai"
WORK = f"{ROOT}/crm/alpha"
PERSONAL = f"{ROOT}/personal/beta"


def _at(clock: str, day: str = DAY) -> str:
    return f"{day}T{clock}:00+08:00"


def _slice(turn: str, workspace: str, clocks, *, thread_source=None, context_clock=None):
    blocks = [
        {"kind": "message", "author_role": "self", "origin": "user", "at": _at(clock), "text": "合成指令"}
        for clock in clocks
    ]
    blocks.append({"kind": "agent_message", "author_role": "agent", "origin": "agent", "at": _at(clocks[-1]), "text": "合成回复"})
    if context_clock:
        # A carried-over message from an earlier turn is context, not new activity.
        blocks.append({"kind": "message", "author_role": "self", "origin": "user", "at": _at(context_clock),
                       "text": "上文", "context": True})
    return {
        "schema_version": 1,
        "source": "codex",
        "native_unit": {"kind": "turn", "id": turn},
        "conversation": {"id": f"conv-{turn}", "title": "合成会话"},
        "workspace": workspace,
        "started_at": _at(clocks[0]),
        "ended_at": _at(clocks[-1]),
        "content_completeness": "complete",
        "turn_completion": "completed",
        "blocks": blocks,
        "execution_evidence": {"changed_targets": [], "other_targets": [], "tool_calls": [],
                               "verifications": [], "failures": [], "user_interrupts": []},
        "delegations": [],
        "source_meta": {"thread_source": thread_source} if thread_source else {},
    }


def _meeting(instance, start, end, rule=None, source=None, project=None, summary="合成会议"):
    return {
        "instance_id": instance,
        "summary": summary,
        "dtstart": _at(start),
        "dtend": _at(end),
        "attendance": {"rule": rule, "source": source, "project": project},
    }


PROJECT_MAP = ProjectMap.from_dict({
    "schema_version": 1,
    "projects": [
        {"key": "alpha", "title": "工作项目", "roots": [WORK]},
        {"key": "beta", "title": "个人工具", "roots": [PERSONAL]},
    ],
})

SLICES = [
    # Both projects are active in the 10:00 cell while a confirmed meeting runs 10:05-10:10.
    _slice("t1", WORK, ["10:02"]),
    _slice("t2", PERSONAL, ["10:12", "10:14"], context_clock="10:01"),
    # Unmapped workspace, and a personal message after work ends.
    _slice("t3", "/tmp/scratch", ["14:02"]),
    _slice("t4", PERSONAL, ["18:40"]),
    # A sub-agent thread speaks with the parent agent's voice: not the person's time.
    _slice("t5", WORK, ["15:00"], thread_source="subagent"),
    # Session activity beats a meeting nobody has answered yet.
    _slice("t6", WORK, ["16:10"]),
]

INDEX = {
    "events": [
        _meeting("CAL-000000000001", "10:05", "10:10", "attend", "instance", "alpha", "需求评审"),
        _meeting("CAL-000000000002", "16:00", "16:30", summary="未答复的会"),
        _meeting("CAL-000000000003", "17:00", "18:00", "skip", "series"),
    ],
}

RECORDS = {DAY: {"started_at": f"{DAY}T09:30+08:00", "ended_at": f"{DAY}T18:30+08:00"}}


def _ledger(slices=SLICES, index=INDEX, records=RECORDS):
    return build_ledger(
        date.fromisoformat(DAY),
        slices=slices,
        calendar_index=index,
        records=records,
        project_map=PROJECT_MAP,
        project_roots=[ROOT],
        inputs={"sessions_scan_id": "SCAN-1", "calendar_scan_id": "CALSCAN-1"},
    )


class TimeLedgerComputationTest(unittest.TestCase):
    def test_parallel_work_and_a_meeting_never_count_the_same_minute_twice(self):
        ledger = _ledger()
        rows = {(row["category"], row["project_key"]): row for row in ledger["projects"]}

        alpha = rows[("work", "alpha")]
        # 5 meeting minutes, half of the 10 free minutes in the shared 10:00 cell, and the 16:00 cell.
        self.assertEqual({"sessions": 5 + 15, "meetings": 5}, alpha["sources"])
        # A row is only as trustworthy as its weakest source: high meeting + medium sessions.
        self.assertEqual("medium", alpha["confidence"])
        beta = rows[("personal", "beta")]
        # The other half of the shared cell, plus the 18:30-18:45 cell after work ended.
        self.assertEqual({"sessions": 5 + 15, "meetings": 0}, beta["sources"])
        self.assertEqual(15, beta["off_hours_minutes"])
        self.assertEqual(0, alpha["off_hours_minutes"])
        self.assertEqual(15, rows[("unmapped", None)]["minutes"])
        self.assertIsNone(rows[("unmapped", None)]["project_key"])
        pending = rows[("meeting_pending", None)]
        self.assertEqual(15, pending["minutes"])
        self.assertEqual("low", pending["confidence"])

        self.assertEqual(25 + 20 + 15 + 15, ledger["total_minutes"])
        self.assertEqual(ledger["total_minutes"], sum(row["minutes"] for row in ledger["projects"]))
        self.assertEqual(15, ledger["off_hours_minutes"])
        self.assertEqual(1, ledger["inputs"]["delegated_slices_skipped"])
        self.assertEqual(6, ledger["inputs"]["self_messages"])
        counted = {item["instance_id"]: item["counted_minutes"] for item in ledger["meetings"]}
        self.assertEqual({"CAL-000000000001": 5, "CAL-000000000002": 15, "CAL-000000000003": 0}, counted)
        self.assertEqual("recorded", ledger["work_hours"]["status"])
        self.assertEqual(540, ledger["work_hours"]["minutes"])
        self.assertEqual([], ledger["warnings"])

    def test_meeting_minutes_belong_to_the_meeting_project_even_when_sessions_overlap(self):
        index = {"events": [_meeting("CAL-000000000001", "10:00", "11:00", "attend", "series", "beta")]}
        ledger = _ledger(slices=[_slice("t1", WORK, ["10:20", "10:50"])], index=index)

        self.assertEqual(
            [("personal", "beta", 60, "medium")],
            [(row["category"], row["project_key"], row["minutes"], row["confidence"]) for row in ledger["projects"]],
        )
        self.assertEqual(60, ledger["total_minutes"])

    def test_workspace_inside_a_group_but_no_project_counts_for_that_group(self):
        slices = [
            _slice("t1", f"{ROOT}/personal/old-site", ["11:00"]),
            _slice("t2", ROOT, ["12:00"]),
            _slice("t3", f"{ROOT}/crm", ["13:00"]),
        ]
        ledger = _ledger(slices=slices, index={"events": []})

        self.assertEqual(
            [
                ("work", None, "crm", "crm（未归项目）", 15),
                ("personal", None, "personal", "personal（未归项目）", 15),
                ("unmapped", None, None, "未映射工作区", 15),
            ],
            [(row["category"], row["project_key"], row["group"], row["title"], row["minutes"]) for row in ledger["projects"]],
        )

    def test_same_evidence_renders_identical_bytes_whatever_the_read_order(self):
        first = render_ledger(_ledger())
        shuffled = list(SLICES)
        random.Random(7).shuffle(shuffled)
        index = {"events": list(reversed(INDEX["events"]))}

        self.assertEqual(first, render_ledger(_ledger(slices=shuffled, index=index)))

    def test_unknown_work_hours_leave_off_hours_unlabelled(self):
        ledger = _ledger(records={})

        self.assertIsNone(ledger["off_hours_minutes"])
        self.assertTrue(all(row["off_hours_minutes"] is None for row in ledger["projects"]))
        self.assertEqual(["work_hours_missing"], ledger["warnings"])

        leave = _ledger(records={DAY: {"started_at": None, "ended_at": None, "leave": "full"}})
        self.assertEqual(leave["total_minutes"], leave["off_hours_minutes"])

    def test_overnight_shift_from_the_previous_day_counts_as_on_duty(self):
        records = {
            "2026-08-09": {"started_at": "2026-08-09T20:00+08:00", "ended_at": f"{DAY}T00:30+08:00"},
            DAY: {"started_at": f"{DAY}T09:30+08:00", "ended_at": f"{DAY}T18:30+08:00"},
        }
        ledger = _ledger(slices=[_slice("t1", WORK, ["00:10"])], index={"events": []}, records=records)

        self.assertEqual(0, ledger["off_hours_minutes"])
        self.assertEqual(570, ledger["work_hours"]["minutes"])


class TimeLedgerCLITest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        base = Path(self.temporary.name)
        self.data_dir = base / "lifeos"
        self.data_dir.mkdir()
        self.projects_root = base / "Ai"
        for relative, key in (("crm/alpha", "alpha"), ("personal/beta", "beta")):
            root = self.projects_root / relative
            root.mkdir(parents=True)
            (root / "lifeos-project.json").write_text(json.dumps({
                "schema_version": 1, "project_key": key, "name": key, "aliases": [], "scope": "project",
                "sources": {"dchat": {"groups": []}, "cooper": {"resources": []}},
            }), encoding="utf-8")
        config = default_payload()
        config["modules"]["sessions"]["sources"] = ["codex"]
        config["modules"]["projects"]["roots"] = [str(self.projects_root)]
        config["modules"]["calendar"] = {"enabled": True}
        self.config_path = base / "config.json"
        self.config_path.write_text(json.dumps(config), encoding="utf-8")
        self.environment = os.environ.copy()
        self.environment["LIFEOS_HOME"] = str(self.data_dir)
        self.environment["LIFEOS_CONFIG"] = str(self.config_path)

    def tearDown(self):
        self.temporary.cleanup()

    def run_lifeos(self, *arguments, check=True):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *arguments],
            env=self.environment, check=check, text=True, capture_output=True,
        )

    def _scan_day(self):
        window_from, window_to = store.day_window(date.fromisoformat(DAY))
        slices = [
            _slice("t1", str(self.projects_root / "crm" / "alpha"), ["10:02"]),
            _slice("t2", str(self.projects_root / "personal" / "beta"), ["10:12"]),
        ]
        SessionsStore(self.data_dir / "sessions").commit_scan(
            "SCAN-20260810-001",
            [AdapterResult(source="codex", status="complete",
                           slices=[ConversationSlice.from_dict(item) for item in slices], stats={"examined": 2})],
            window=TimeWindow.from_values(window_from.isoformat(), window_to.isoformat()),
            status="complete",
        )
        CalendarStore(self.data_dir / "calendar").write_scan({
            "schema_version": 1,
            "status": "complete",
            "window": {"from": window_from.isoformat(), "to": window_to.isoformat()},
            "events": [{
                "instance_id": "CAL-aabbccddeeff", "event_id": "E-1", "series_key": "S-1",
                "summary": "需求评审", "dtstart": _at("10:05"), "dtend": _at("10:10"),
                "type": "Single", "attendees": ["张三"],
            }],
            "summary": {"events": 1},
            "warnings": [],
        })

    def test_time_reports_writes_validates_and_rewrites_only_on_change(self):
        missing = self.run_lifeos("reports", "time", "--day", DAY, check=False)
        self.assertEqual(1, missing.returncode)
        self.assertIn("会话扫描未就绪", missing.stderr)

        self._scan_day()
        self.run_lifeos("company-time", "set", DAY, "--start", "09:30", "--end", "18:30")
        rejected = self.run_lifeos(
            "calendar", "attendance", "set", "--instance", "CAL-aabbccddeeff", "--rule", "attend",
            "--project", "nobody", check=False,
        )
        self.assertEqual(1, rejected.returncode)
        self.assertIn("项目清单里没有 nobody", rejected.stderr)

        before = json.loads(self.run_lifeos("reports", "time", "--day", DAY, "--json").stdout)
        self.assertFalse(store.time_ledger_path(self.data_dir / "reports", date.fromisoformat(DAY)).exists())
        # Unanswered, the meeting only fills free minutes, and the session cell has none left.
        self.assertEqual([(None, 0)], [(item["attendance"], item["counted_minutes"]) for item in before["meetings"]])
        self.assertEqual(15, before["total_minutes"])

        self.run_lifeos("calendar", "attendance", "set", "--instance", "CAL-aabbccddeeff", "--rule", "attend",
                        "--project", "alpha", "--title", "需求评审")
        listed = json.loads(self.run_lifeos("calendar", "attendance", "list", "--json").stdout)
        self.assertEqual("alpha", listed["attendance"][0]["project"])
        written = json.loads(self.run_lifeos("reports", "time", "--day", DAY, "--write", "--json").stdout)
        self.assertTrue(written["changed"])
        rows = {row["project_key"]: row for row in written["projects"]}
        self.assertEqual({"sessions": 5, "meetings": 5}, rows["alpha"]["sources"])
        self.assertEqual("medium", rows["alpha"]["confidence"])
        self.assertEqual({"sessions": 5, "meetings": 0}, rows["beta"]["sources"])
        self.assertEqual("personal", rows["beta"]["category"])
        self.assertEqual("work", rows["alpha"]["category"])
        self.assertEqual("crm", rows["alpha"]["group"])

        path = Path(written["path"])
        self.assertEqual(0o600, stat.S_IMODE(path.stat().st_mode))
        content = path.read_bytes()
        again = json.loads(self.run_lifeos("reports", "time", "--day", DAY, "--write", "--json").stdout)
        self.assertFalse(again["changed"])
        self.assertEqual(content, path.read_bytes())
        self.assertTrue(json.loads(self.run_lifeos("reports", "validate", "--json").stdout)["ok"])

        path.write_text(json.dumps({"schema_version": 1, "day": DAY, "projects": [{"minutes": 3}], "total_minutes": 4}))
        os.chmod(path, 0o600)
        broken = json.loads(self.run_lifeos("reports", "validate", "--json", check=False).stdout)
        self.assertFalse(broken["ok"])


class CalendarAttendanceTest(unittest.TestCase):
    def test_instance_record_overrides_series_default_and_clears_back(self):
        from lifeos_calendar.evidence import build_index
        from lifeos_calendar.store import CalendarStoreError

        with tempfile.TemporaryDirectory() as directory:
            calendar = CalendarStore(Path(directory) / "calendar")
            window_from, window_to = store.day_window(date.fromisoformat(DAY))
            values = {"from": window_from.isoformat(), "to": window_to.isoformat()}
            calendar.write_scan({
                "schema_version": 1, "status": "complete", "window": values,
                "events": [{
                    "instance_id": "CAL-aabbccddeeff", "event_id": "E-1", "series_key": "S-1",
                    "summary": "周会", "dtstart": _at("10:00"), "dtend": _at("11:00"),
                    "type": "RecurringMaster", "attendees": [],
                }],
                "summary": {"events": 1}, "warnings": [],
            })
            calendar.set_series("S-1", "attend", "周会", project="alpha")
            event = build_index(calendar, values["from"], values["to"])["events"][0]
            self.assertEqual({"rule": "attend", "source": "series", "project": "alpha"}, event["attendance"])

            calendar.set_attendance("CAL-aabbccddeeff", "skip")
            payload = build_index(calendar, values["from"], values["to"])
            self.assertEqual({"rule": "skip", "source": "instance", "project": None}, payload["events"][0]["attendance"])
            self.assertEqual("attend", payload["events"][0]["series_rule"])
            self.assertEqual({"events": 1, "attend": 0, "skip": 1, "unlisted": 0}, payload["summary"])

            calendar.set_attendance("CAL-aabbccddeeff", None)
            self.assertEqual("series", build_index(calendar, values["from"], values["to"])["events"][0]["attendance"]["source"])
            self.assertEqual(2, len(calendar.attendance_path.read_text(encoding="utf-8").splitlines()))

            with self.assertRaises(CalendarStoreError):
                calendar.set_attendance("CAL-000000000000", "attend")
            with self.assertRaises(CalendarStoreError):
                calendar.set_attendance("CAL-aabbccddeeff", "skip", project="alpha")
            self.assertEqual([], calendar.validate())


if __name__ == "__main__":
    unittest.main()
