import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from unittest import mock
from datetime import date
from pathlib import Path

from lifeos_calendar.store import CalendarStore
from lifeos_config.core import default_payload
from lifeos_reports import store
from lifeos_sessions.activity_ids import activity_id
from lifeos_sessions.core import AdapterResult, ConversationSlice, TimeWindow
from lifeos_sessions.store import SessionsStore


REPO_DIR = Path(__file__).resolve().parents[1]
SCRIPT = REPO_DIR / "lifeos.py"
ACTIVITY_1 = "ACT-AAAAAAAAAAAAAAAAAAAAAAAA"
ACTIVITY_2 = "ACT-AAAAAAAAAAAAAAAAAAAAAAAB"


class ReportsCLITestCase(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary_directory.name)
        self.reports_root = self.data_dir / "reports"
        self.daily_dir = self.reports_root / "daily"
        self.environment = os.environ.copy()
        self.environment["LIFEOS_HOME"] = str(self.data_dir)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def run_cli(self, *arguments, check=True, input_text=None):
        return subprocess.run(
            [sys.executable, str(SCRIPT), "reports", *arguments],
            env=self.environment,
            check=check,
            text=True,
            capture_output=True,
            input=input_text,
        )

    def report(self, day="2026-08-09"):
        return self.daily_dir / f"{day}.md"

    def write_body(self, day="2026-08-09", body="## 概览\n\n今天只推进了一个项目。\n"):
        path = self.report(day)
        meta, _existing = store.read_report(path)
        store.write_report(path, meta, body)
        return path

    def settle(self, day="2026-08-09", status="recorded"):
        """Put a day in a settled state without going through a Sessions scan."""

        path = self.report(day)
        meta, body = store.read_report(path)
        meta["status"] = status
        meta[f"{status}_at"] = "2026-08-10T09:00:00+08:00"
        store.write_report(path, meta, body)
        return path

    def mode(self, path):
        return stat.S_IMODE(path.stat().st_mode)


class ReportsHelpTest(ReportsCLITestCase):
    def test_reports_help_explains_natural_day_and_state_boundaries(self):
        output = self.run_cli("--help").stdout

        self.assertIn("自然日日报", output)
        self.assertIn("Asia/Shanghai", output)
        self.assertIn("begin/write", output)
        self.assertIn("会写入日报", output)
        self.assertIn("path/list/validate", output)
        self.assertIn("只读", output)

    def test_stateful_reports_help_exposes_confirmation_and_read_only_gates(self):
        begin_help = self.run_cli("begin", "--help").stdout
        self.assertIn("--redo", begin_help)
        self.assertIn("confirmed", begin_help)

        write_help = self.run_cli("write", "--help").stdout
        self.assertIn("recorded", write_help)
        self.assertIn("精力：", write_help)

        validate_help = self.run_cli("validate", "--help").stdout
        self.assertIn("不创建", validate_help)
        self.assertIn("不修改", validate_help)
        self.assertIn("不确认", validate_help)

        periodic_help = self.run_cli("periodic", "--help").stdout
        for phrase in ("周、月、季度、半年或年度", "不重新采集", "YYYY-Www"):
            self.assertIn(phrase, periodic_help)
        self.assertNotIn("import", periodic_help)
        self.assertNotIn("read", periodic_help)

        periodic_confirm_help = self.run_cli(
            "periodic", "confirm", "--help"
        ).stdout
        self.assertIn("不重新读取日报", periodic_confirm_help)


class BeginTest(ReportsCLITestCase):
    def test_begin_creates_private_skeleton_for_the_natural_day(self):
        result = self.run_cli("begin", "--day", "2026-08-09", "--json")
        payload = json.loads(result.stdout)
        self.assertEqual("new", payload["state"])
        self.assertEqual("2026-08-09T00:00:00+08:00", payload["window"]["from"])
        self.assertEqual("2026-08-10T00:00:00+08:00", payload["window"]["to"])
        self.assertIsNone(payload["superseded"])

        path = self.report()
        self.assertTrue(path.is_file())
        self.assertEqual(0o700, self.mode(self.reports_root))
        self.assertEqual(0o700, self.mode(self.daily_dir))
        self.assertEqual(0o600, self.mode(path))

        meta, body = store.read_report(path)
        self.assertEqual("draft", meta["status"])
        self.assertEqual("2026-08-09", meta["day"])
        self.assertIsNone(meta["recorded_at"])
        self.assertEqual(
            "2026-08-09T00:00:00+08:00/2026-08-10T00:00:00+08:00", meta["window"]
        )
        self.assertEqual([], meta["activity_ids"])
        self.assertTrue(body.strip())

    def test_first_line_of_text_output_is_the_path(self):
        result = self.run_cli("begin", "--day", "2026-08-09")
        self.assertEqual(str(self.report()), result.stdout.splitlines()[0])

    def test_begin_overwrites_a_draft_without_leaving_a_snapshot(self):
        self.run_cli("begin", "--day", "2026-08-09")
        self.write_body(body="## 概览\n\n草稿正文。\n")
        result = self.run_cli("begin", "--day", "2026-08-09", "--json")

        self.assertEqual("overwrite", json.loads(result.stdout)["state"])
        self.assertEqual([], store.superseded_paths(self.reports_root, date(2026, 8, 9)))
        _meta, body = store.read_report(self.report())
        self.assertNotIn("草稿正文", body)

    def test_begin_refuses_to_replace_a_settled_day(self):
        for day, status in (("2026-08-08", "confirmed"), ("2026-08-09", "recorded")):
            with self.subTest(status=status):
                self.run_cli("begin", "--day", day)
                self.write_body(day)
                before = self.settle(day, status).read_bytes()

                result = self.run_cli("begin", "--day", day, check=False)

                self.assertEqual(1, result.returncode)
                self.assertIn("--redo", result.stderr)
                self.assertEqual(before, self.report(day).read_bytes())

    def test_redo_keeps_the_settled_report_byte_for_byte(self):
        for day, status in (("2026-08-08", "confirmed"), ("2026-08-09", "recorded")):
            with self.subTest(status=status):
                self.run_cli("begin", "--day", day)
                self.write_body(day)
                before = self.settle(day, status).read_bytes()

                payload = json.loads(self.run_cli("begin", "--day", day, "--redo", "--json").stdout)

                self.assertEqual("redo", payload["state"])
                snapshot = Path(payload["superseded"])
                self.assertEqual(before, snapshot.read_bytes())
                self.assertEqual(0o600, self.mode(snapshot))
                meta, _body = store.read_report(self.report(day))
                self.assertEqual("draft", meta["status"])

    def test_invalid_day_is_an_argument_error(self):
        result = self.run_cli("begin", "--day", "2026-8-9", check=False)
        self.assertEqual(2, result.returncode)


class WriteTest(ReportsCLITestCase):
    def body_file(self, body="# 当日概览\n\n今天推进了两个项目。\n"):
        path = self.data_dir / "body.md"
        path.write_text(body, encoding="utf-8")
        return path

    def test_write_atomically_updates_draft_and_derives_id_counts(self):
        self.run_cli("begin", "--day", "2026-08-09")
        before, _body = store.read_report(self.report())
        payload = json.loads(
            self.run_cli(
                "write",
                "--day",
                "2026-08-09",
                "--body-file",
                str(self.body_file()),
                "--sessions-partial",
                "3",
                "--sessions-interrupted",
                "2",
                "--sessions-omitted",
                "1",
                "--user-notes",
                "1",
                "--activity-id",
                ACTIVITY_1,
                "--activity-id",
                ACTIVITY_2,
                "--work-event-id",
                "EVT-1",
                "--json",
            ).stdout
        )

        meta, body = store.read_report(self.report())
        self.assertEqual("draft", payload["status"])
        self.assertEqual(2, payload["sessions_activities"])
        self.assertEqual(1, payload["work_events"])
        self.assertEqual(before["generated_at"], meta["generated_at"])
        self.assertEqual(before["window"], meta["window"])
        self.assertEqual("draft", meta["status"])
        self.assertEqual("2", meta["sessions_activities"])
        self.assertEqual("1", meta["work_events"])
        self.assertEqual([ACTIVITY_1, ACTIVITY_2], meta["activity_ids"])
        self.assertEqual(["EVT-1"], meta["work_event_ids"])
        self.assertIn("今天推进了两个项目", body)
        self.assertEqual(0o600, self.mode(self.report()))
        self.assertEqual(0o600, self.mode(self.data_dir / ".lifeos-reports.lock"))
        self.assertEqual([], store.check_report(self.report()))

    def test_write_accepts_optional_git_scan_and_commit_evidence(self):
        self.run_cli("begin", "--day", "2026-08-09")
        sha = "a" * 40
        scan_id = "GITSCAN-20260809T120000+0800-deadbeef"
        payload = json.loads(
            self.run_cli(
                "write",
                "--day",
                "2026-08-09",
                "--body-file",
                str(self.body_file()),
                "--git-scan-id",
                scan_id,
                "--git-commit-id",
                f"lifeos-cli@{sha}",
                "--json",
            ).stdout
        )

        meta, _body = store.read_report(self.report())
        self.assertEqual(scan_id, meta["git_scan_id"])
        self.assertEqual("1", meta["git_commits"])
        self.assertEqual([f"lifeos-cli@{sha}"], meta["git_commit_ids"])
        self.assertEqual(scan_id, payload["git_scan_id"])
        self.assertEqual(1, payload["git_commits"])
        self.assertEqual([], store.check_report(self.report()))

    def test_write_rejects_invalid_git_evidence_without_changing_report(self):
        self.run_cli("begin", "--day", "2026-08-09")
        before = self.report().read_bytes()
        result = self.run_cli(
            "write",
            "--day",
            "2026-08-09",
            "--body-file",
            str(self.body_file()),
            "--git-scan-id",
            "not-a-scan",
            check=False,
        )
        self.assertEqual(1, result.returncode)
        self.assertIn("git-scan-id", result.stderr)
        self.assertEqual(before, self.report().read_bytes())

    def test_write_requires_begin_and_never_overwrites_confirmed_history(self):
        body_file = self.body_file()
        missing = self.run_cli(
            "write",
            "--day",
            "2026-08-09",
            "--body-file",
            str(body_file),
            check=False,
        )
        self.assertEqual(1, missing.returncode)
        self.assertIn("先运行 reports begin", missing.stderr)

        self.run_cli("begin", "--day", "2026-08-09")
        self.write_body()
        before = self.settle(status="confirmed").read_bytes()
        confirmed = self.run_cli(
            "write",
            "--day",
            "2026-08-09",
            "--body-file",
            str(body_file),
            check=False,
        )
        self.assertEqual(1, confirmed.returncode)
        self.assertIn("已确认", confirmed.stderr)
        self.assertEqual(before, self.report().read_bytes())

    def test_write_accepts_body_from_stdin(self):
        self.run_cli("begin", "--day", "2026-08-09")
        self.run_cli(
            "write",
            "--day",
            "2026-08-09",
            "--body-file",
            "-",
            input_text="# 当日概览\n\n来自标准输入。\n",
        )
        _meta, body = store.read_report(self.report())
        self.assertIn("来自标准输入", body)

    def test_write_rejects_frontmatter_duplicate_ids_and_negative_counts(self):
        self.run_cli("begin", "--day", "2026-08-09")
        before = self.report().read_bytes()
        frontmatter = self.run_cli(
            "write",
            "--day",
            "2026-08-09",
            "--body-file",
            str(self.body_file("---\nstatus: confirmed\n---\n正文\n")),
            check=False,
        )
        self.assertEqual(1, frontmatter.returncode)
        self.assertIn("不能包含 frontmatter", frontmatter.stderr)

        duplicate = self.run_cli(
            "write",
            "--day",
            "2026-08-09",
            "--body-file",
            str(self.body_file()),
            "--activity-id",
            ACTIVITY_1,
            "--activity-id",
            ACTIVITY_1,
            check=False,
        )
        self.assertEqual(1, duplicate.returncode)
        self.assertIn("不能重复", duplicate.stderr)

        negative = self.run_cli(
            "write",
            "--day",
            "2026-08-09",
            "--body-file",
            str(self.body_file()),
            "--sessions-partial",
            "-1",
            check=False,
        )
        self.assertEqual(2, negative.returncode)
        self.assertEqual(before, self.report().read_bytes())


class PathAndListTest(ReportsCLITestCase):
    def test_path_is_read_only_for_a_day_that_has_no_report(self):
        payload = json.loads(self.run_cli("path", "--day", "2026-08-09", "--json").stdout)
        self.assertFalse(payload["exists"])
        self.assertIsNone(payload["status"])
        self.assertEqual(
            {
                "from": "2026-08-09T00:00:00+08:00",
                "to": "2026-08-10T00:00:00+08:00",
            },
            payload["window"],
        )
        self.assertFalse(self.daily_dir.exists())

    def test_list_reports_missing_days_inside_the_window(self):
        self.run_cli("begin", "--day", "2026-08-09")
        self.write_body()
        payload = json.loads(
            self.run_cli(
                "list", "--from", "2026-08-07", "--to", "2026-08-10", "--json"
            ).stdout
        )
        self.assertEqual(["2026-08-07", "2026-08-08"], payload["missing_days"])
        self.assertEqual(1, payload["total"])
        self.assertEqual("draft", payload["reports"][0]["status"])

    def test_list_window_is_half_open(self):
        for day in ("2026-08-09", "2026-08-10"):
            self.run_cli("begin", "--day", day)
            self.write_body(day=day)
        payload = json.loads(
            self.run_cli(
                "list", "--from", "2026-08-09", "--to", "2026-08-10", "--json"
            ).stdout
        )
        self.assertEqual(["2026-08-09"], [row["day"] for row in payload["reports"]])


class ValidateTest(ReportsCLITestCase):
    def prepare(self):
        self.run_cli("begin", "--day", "2026-08-09")
        self.write_body()
        return self.report()

    def problems(self):
        result = self.run_cli("validate", "--json", check=False)
        return result.returncode, json.loads(result.stdout)["problems"]

    def test_clean_store_passes(self):
        self.prepare()
        code, problems = self.problems()
        self.assertEqual(0, code)
        self.assertEqual([], problems)

    def test_status_day_and_window_are_checked(self):
        path = self.prepare()
        path.write_text(
            path.read_text(encoding="utf-8")
            .replace("status: draft", "status: 完成")
            .replace("day: 2026-08-09", "day: 2026-08-08")
            .replace(
                "window: 2026-08-09T00:00:00+08:00/2026-08-10T00:00:00+08:00",
                "window: 2026-08-09/2026-08-10",
            ),
            encoding="utf-8",
        )
        code, problems = self.problems()
        self.assertEqual(1, code)
        joined = " ".join(item["problem"] for item in problems)
        self.assertIn("status 非法", joined)
        self.assertIn("day 与文件名不一致", joined)
        self.assertIn("window 与自然日不一致", joined)

    def test_settled_status_requires_its_own_moment_only(self):
        self.prepare()
        path = self.settle()
        self.assertEqual((0, []), self.problems())

        recorded = path.read_text(encoding="utf-8")
        for change, expected in (
            (("recorded_at: 2026-08-10T09:00:00+08:00", "recorded_at:"), "recorded 状态缺少 recorded_at"),
            (("status: recorded", "status: draft"), "draft 状态不应带 recorded_at"),
            (("status: recorded", "status: confirmed"), "confirmed 状态缺少 confirmed_at"),
        ):
            with self.subTest(expected=expected):
                path.write_text(recorded.replace(*change), encoding="utf-8")
                _code, problems = self.problems()
                self.assertIn(expected, [item["problem"] for item in problems])

    def test_widened_permissions_are_reported(self):
        path = self.prepare()
        os.chmod(path, 0o644)
        code, problems = self.problems()
        self.assertEqual(1, code)
        self.assertIn("文件权限", " ".join(item["problem"] for item in problems))

    def test_stray_file_is_reported(self):
        self.prepare()
        (self.daily_dir / "notes.md").write_text("x\n", encoding="utf-8")
        code, problems = self.problems()
        self.assertEqual(1, code)
        self.assertIn("既不是日报", " ".join(item["problem"] for item in problems))

    def test_superseded_snapshot_is_not_judged_as_a_current_report(self):
        self.prepare()
        self.settle()
        self.run_cli("begin", "--day", "2026-08-09", "--redo")
        self.write_body()
        code, problems = self.problems()
        self.assertEqual(0, code)
        self.assertEqual([], problems)


class FrontmatterTest(unittest.TestCase):
    def test_report_without_git_evidence_fields_remains_valid(self):
        with tempfile.TemporaryDirectory() as temporary:
            reports_root = Path(temporary) / "reports"
            directory = store.ensure_daily_dir(reports_root)
            path = directory / "2026-08-09.md"
            meta = store.skeleton(date(2026, 8, 9), "2026-08-10T02:00:00+08:00")
            for key in ("git_scan_id", "git_commits", "git_commit_ids"):
                meta.pop(key)
            store.write_report(path, meta, "## 概览\n\n无 Git 证据的日报正文。\n")

            self.assertEqual([], store.check_report(path))

    def test_roundtrip_keeps_lists_and_empty_scalars(self):
        meta = store.skeleton(date(2026, 8, 9), "2026-08-10T02:00:00+08:00")
        meta["activity_ids"] = [ACTIVITY_1, ACTIVITY_2]
        meta["sessions_activities"] = 2
        text = store.render_report(meta, "## 概览\n\n正文。\n")

        parsed, body = store.parse_frontmatter(text)

        self.assertEqual([ACTIVITY_1, ACTIVITY_2], parsed["activity_ids"])
        self.assertEqual([], parsed["work_event_ids"])
        self.assertIsNone(parsed["recorded_at"])
        self.assertEqual("2", parsed["sessions_activities"])
        self.assertEqual("## 概览\n\n正文。\n", body)

    def test_unclosed_frontmatter_fails_loudly(self):
        with self.assertRaises(store.ReportError):
            store.parse_frontmatter("---\nday: 2026-08-09\n")

    def test_unsupported_shape_fails_loudly(self):
        with self.assertRaises(store.ReportError):
            store.parse_frontmatter("---\nnested:\n  key: value\n---\n\nbody\n")

    def test_day_window_is_the_local_natural_day(self):
        start, end = store.day_window(date(2026, 8, 9))
        self.assertEqual("2026-08-09T00:00:00+08:00", start.isoformat())
        self.assertEqual("2026-08-10T00:00:00+08:00", end.isoformat())

    def test_session_counts_close_over_unique_prefixed_ids(self):
        with tempfile.TemporaryDirectory() as temporary:
            reports_root = Path(temporary) / "reports"
            directory = store.ensure_daily_dir(reports_root)
            path = directory / "2026-08-09.md"
            meta = store.skeleton(date(2026, 8, 9), "2026-08-10T02:00:00+08:00")
            meta.update(
                sessions_activities=2,
                sessions_partial=1,
                sessions_interrupted=1,
                sessions_omitted=3,
                activity_ids=[ACTIVITY_1, ACTIVITY_2],
                work_events=1,
                work_event_ids=["EVT-1"],
            )
            store.write_report(path, meta, "## 概览\n\n正文。\n")
            self.assertEqual([], store.check_report(path))

    def test_session_cleaning_counts_reject_negative_values(self):
        with tempfile.TemporaryDirectory() as temporary:
            reports_root = Path(temporary) / "reports"
            directory = store.ensure_daily_dir(reports_root)
            path = directory / "2026-08-09.md"
            meta = store.skeleton(date(2026, 8, 9), "2026-08-10T02:00:00+08:00")
            for key in ("sessions_partial", "sessions_interrupted", "sessions_omitted"):
                meta[key] = "-1"
            store.write_report(path, meta, "## 概览\n\n正文。\n")
            problems = " ".join(store.check_report(path))
            self.assertIn("sessions_partial 必须是非负整数", problems)
            self.assertIn("sessions_interrupted 必须是非负整数", problems)
            self.assertIn("sessions_omitted 必须是非负整数", problems)

    def test_session_count_list_mismatch_duplicate_and_prefix_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            reports_root = Path(temporary) / "reports"
            directory = store.ensure_daily_dir(reports_root)
            path = directory / "2026-08-09.md"
            meta = store.skeleton(date(2026, 8, 9), "2026-08-10T02:00:00+08:00")
            meta.update(
                sessions_activities=1,
                activity_ids=[ACTIVITY_1, ACTIVITY_1, "BAD-2"],
                work_events=1,
                work_event_ids=["EVT-1", "NOPE-2"],
            )
            store.write_report(path, meta, "## 概览\n\n正文。\n")
            problems = " ".join(store.check_report(path))
            self.assertIn("activity_ids 不能重复", problems)
            self.assertIn("activity_ids 格式非法", problems)
            self.assertIn("work_event_ids 前缀非法", problems)
            self.assertIn("sessions_activities 必须等于唯一 activity_ids 数量", problems)
            self.assertIn("work_events 必须等于唯一 work_event_ids 数量", problems)


class ActivityIdContractTest(unittest.TestCase):
    def test_activity_id_is_stable_compact_base32(self):
        first = activity_id("codex", "conversation-1", "slice-1", "slice-2")
        second = activity_id("codex", "conversation-1", "slice-1", "slice-2")

        self.assertEqual(first, second)
        self.assertRegex(first, r"^ACT-[A-Z2-7]{24}$")


class PeriodicReportsTest(ReportsCLITestCase):
    def periodic_report(self, period="2026-W32"):
        return self.reports_root / "periodic" / f"{period}.md"

    def prepare_daily(self, day, *, settled="recorded", body=None):
        self.run_cli("begin", "--day", day)
        path = self.report(day)
        meta, _existing = store.read_report(path)
        store.write_report(
            path,
            meta,
            body or f"# {day}\n\n当天形成了可复用的工作结论。\n",
        )
        if settled:
            self.settle(day, settled)
        return path

    def write_periodic(self, period="2026-W32"):
        body = self.data_dir / "periodic-body.md"
        body.write_text("# 周期总结\n\n这一周期形成了一条跨日变化主线。\n", encoding="utf-8")
        return self.run_cli(
            "periodic",
            "write",
            "--period",
            period,
            "--body-file",
            str(body),
        )

    def test_period_windows_cover_supported_calendar_kinds(self):
        expected = {
            "2026-W01": ("week", "2025-12-29", "2026-01-05"),
            "2026-02": ("month", "2026-02-01", "2026-03-01"),
            "2026-Q3": ("quarter", "2026-07-01", "2026-10-01"),
            "2026-H2": ("half", "2026-07-01", "2027-01-01"),
            "2026": ("year", "2026-01-01", "2027-01-01"),
        }
        for period, result in expected.items():
            kind, start, end = store.period_window(period)
            self.assertEqual(result, (kind, start.isoformat(), end.isoformat()))
        for invalid in ("2026-Q5", "0000-Q1", "0000-H1", "9999-W52"):
            with self.assertRaises(store.ReportError):
                store.period_window(invalid)

    def test_sources_return_recorded_and_confirmed_bodies_and_report_gaps(self):
        self.prepare_daily("2026-08-03", settled="confirmed", body="# 周一\n\n确认正文。\n")
        self.prepare_daily("2026-08-04", settled=None)
        self.prepare_daily("2026-08-05", body="# 周三\n\n已记录正文。\n")

        payload = json.loads(
            self.run_cli(
                "periodic", "sources", "--period", "2026-W32", "--json"
            ).stdout
        )

        self.assertEqual(2, payload["source_total"])
        self.assertIsNone(payload["next_offset"])
        self.assertEqual(["2026-08-03", "2026-08-05"], payload["coverage"]["source_days"])
        self.assertEqual(["2026-08-04"], payload["coverage"]["draft_days"])
        self.assertEqual(
            ["2026-08-06", "2026-08-07", "2026-08-08", "2026-08-09"],
            payload["coverage"]["missing_days"],
        )
        self.assertEqual(
            ["# 周一\n\n确认正文。\n", "# 周三\n\n已记录正文。\n"],
            [report["body"] for report in payload["reports"]],
        )

    def test_sources_paginate_long_period_without_repeating_coverage(self):
        for day in ("2026-08-03", "2026-08-04", "2026-08-05"):
            self.prepare_daily(day)

        first = json.loads(
            self.run_cli(
                "periodic",
                "sources",
                "--period",
                "2026-W32",
                "--limit",
                "2",
                "--json",
            ).stdout
        )
        second = json.loads(
            self.run_cli(
                "periodic",
                "sources",
                "--period",
                "2026-W32",
                "--offset",
                str(first["next_offset"]),
                "--limit",
                "2",
                "--json",
            ).stdout
        )

        self.assertEqual(["2026-08-03", "2026-08-04"], [row["day"] for row in first["reports"]])
        self.assertEqual(2, first["next_offset"])
        self.assertIn("coverage", first)
        self.assertEqual(["2026-08-05"], [row["day"] for row in second["reports"]])
        self.assertIsNone(second["next_offset"])
        self.assertNotIn("coverage", second)

    def test_begin_write_confirm_and_list_keep_compact_periodic_state(self):
        self.prepare_daily("2026-08-03")
        self.prepare_daily("2026-08-04")
        begun = json.loads(
            self.run_cli(
                "periodic", "begin", "--period", "2026-W32", "--json"
            ).stdout
        )
        self.assertEqual("new", begun["state"])
        self.assertEqual(["2026-08-03", "2026-08-04"], begun["source_days"])
        self.assertEqual(0o700, self.mode(self.reports_root / "periodic"))
        self.assertEqual(0o600, self.mode(self.periodic_report()))

        self.write_periodic()
        confirmed = json.loads(
            self.run_cli(
                "periodic", "confirm", "--period", "2026-W32", "--json"
            ).stdout
        )
        self.assertTrue(confirmed["changed"])
        meta, body = store.read_report(self.periodic_report())
        self.assertEqual("confirmed", meta["status"])
        self.assertEqual("week", meta["period_type"])
        self.assertEqual(
            {
                "period",
                "period_type",
                "status",
                "generated_at",
                "confirmed_at",
                "window",
            },
            set(meta),
        )
        self.assertIn("跨日变化主线", body)

        rows = json.loads(self.run_cli("periodic", "list", "--json").stdout)
        self.assertEqual(1, rows["total"])
        self.assertNotIn("source_days", rows["reports"][0])
        self.assertEqual(0, self.run_cli("validate", check=False).returncode)

    def test_confirm_rejects_an_unwritten_skeleton(self):
        self.prepare_daily("2026-08-03")
        self.run_cli("periodic", "begin", "--period", "2026-W32")

        result = self.run_cli(
            "periodic", "confirm", "--period", "2026-W32", check=False
        )

        self.assertEqual(1, result.returncode)
        self.assertIn("正文为空", result.stderr)

    def test_begin_requires_at_least_one_settled_daily(self):
        self.prepare_daily("2026-08-03", settled=None)
        result = self.run_cli(
            "periodic", "begin", "--period", "2026-W32", check=False
        )
        self.assertEqual(1, result.returncode)
        self.assertIn("没有已落定的日报", result.stderr)
        self.assertFalse(self.periodic_report().exists())

    def test_confirm_accepts_the_reviewed_draft_without_rechecking_daily_sources(self):
        self.prepare_daily("2026-08-03")
        self.run_cli("periodic", "begin", "--period", "2026-W32")
        self.write_periodic()
        self.prepare_daily("2026-08-04")

        result = json.loads(
            self.run_cli(
                "periodic", "confirm", "--period", "2026-W32", "--json"
            ).stdout
        )

        self.assertTrue(result["changed"])
        meta, _body = store.read_report(self.periodic_report())
        self.assertEqual("confirmed", meta["status"])

    def test_redo_preserves_confirmed_periodic_report(self):
        self.prepare_daily("2026-08-03")
        self.run_cli("periodic", "begin", "--period", "2026-W32")
        self.write_periodic()
        self.run_cli("periodic", "confirm", "--period", "2026-W32")
        before = self.periodic_report().read_bytes()

        payload = json.loads(
            self.run_cli(
                "periodic",
                "begin",
                "--period",
                "2026-W32",
                "--redo",
                "--json",
            ).stdout
        )

        snapshot = Path(payload["superseded"])
        self.assertEqual(before, snapshot.read_bytes())
        meta, _body = store.read_report(self.periodic_report())
        self.assertEqual("draft", meta["status"])


class PruneTest(ReportsCLITestCase):
    def _recorded_then_redone(self, day="2026-08-09"):
        self.run_cli("begin", "--day", day)
        self.write_body(day)
        self.settle(day)
        self.run_cli("begin", "--day", day, "--redo")
        self.write_body(day, body="## 概览\n\n重做后的正文。\n")
        return self.report(day)

    def test_prune_defaults_to_dry_run_and_apply_removes_only_snapshots(self):
        current = self._recorded_then_redone()
        snapshots = store.superseded_paths(self.reports_root, date(2026, 8, 9))
        self.assertEqual(1, len(snapshots))
        before = current.read_bytes()

        planned = json.loads(self.run_cli("prune", "--json").stdout)
        self.assertFalse(planned["applied"])
        self.assertEqual([str(snapshots[0])], planned["planned"])
        self.assertTrue(snapshots[0].is_file())

        applied = json.loads(self.run_cli("prune", "--apply", "--json").stdout)
        self.assertTrue(applied["applied"])
        self.assertEqual([str(snapshots[0])], applied["removed"])
        self.assertFalse(snapshots[0].exists())
        self.assertEqual(before, current.read_bytes())
        self.assertEqual([], store.superseded_paths(self.reports_root, date(2026, 8, 9)))

        again = json.loads(self.run_cli("prune", "--apply", "--json").stdout)
        self.assertEqual([], again["removed"])

    def test_prune_day_limits_scope_to_that_day(self):
        self._recorded_then_redone("2026-08-09")
        self._recorded_then_redone("2026-08-10")

        payload = json.loads(self.run_cli("prune", "--day", "2026-08-09", "--apply", "--json").stdout)

        self.assertEqual(1, len(payload["removed"]))
        self.assertEqual([], store.superseded_paths(self.reports_root, date(2026, 8, 9)))
        self.assertEqual(1, len(store.superseded_paths(self.reports_root, date(2026, 8, 10))))


class PrepareWriteScanAndLintTest(ReportsCLITestCase):
    def setUp(self):
        super().setUp()
        self.config_path = self.data_dir / "config.json"
        payload = default_payload()
        payload["modules"]["sessions"]["sources"] = ["codex"]
        self.config_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
        self.environment["LIFEOS_CONFIG"] = str(self.config_path)

    def _commit_sessions_scan(self, day="2026-08-09", scan_id="SCAN-20260809-001", *, status="complete"):
        w_from, w_to = store.day_window(date.fromisoformat(day))
        tw = TimeWindow.from_values(w_from.isoformat(), w_to.isoformat())
        raw_slice = {
            "schema_version": 1,
            "source": "codex",
            "native_unit": {"kind": "turn", "id": "turn-1"},
            "conversation": {"id": "conv-1", "title": "合成任务"},
            "workspace": str(self.data_dir / "proj"),
            "started_at": f"{day}T09:00:00+08:00",
            "ended_at": f"{day}T09:10:00+08:00",
            "content_completeness": "complete" if status == "complete" else "partial",
            "turn_completion": "completed",
            "blocks": [
                {"kind": "message", "author_role": "user", "origin": "user", "at": f"{day}T09:00:00+08:00", "text": "完成合成能力"},
                {"kind": "agent_message", "author_role": "assistant", "origin": "agent", "at": f"{day}T09:05:00+08:00", "text": "已实现合成能力"},
            ],
            "execution_evidence": {
                "changed_targets": ["src/app.py"],
                "other_targets": [],
                "tool_calls": [],
                "verifications": [],
                "failures": [],
                "user_interrupts": [],
            },
            "delegations": [],
            "source_meta": {},
        }
        conv_slice = ConversationSlice.from_dict(raw_slice)
        sessions_store = SessionsStore(self.data_dir / "sessions")
        sessions_store.commit_scan(
            scan_id,
            [AdapterResult(source="codex", status=status, slices=[conv_slice], stats={"examined": 1})],
            window=tw,
            status=status,
        )
        return scan_id

    def _commit_calendar_scan(self, day="2026-08-09"):
        w_from, w_to = store.day_window(date.fromisoformat(day))
        cal_store = CalendarStore(self.data_dir / "calendar")
        return cal_store.write_scan({
            "schema_version": 1,
            "status": "complete",
            "window": {"from": w_from.isoformat(), "to": w_to.isoformat()},
            "events": [
                {
                    "instance_id": "CAL-aabbccddeeff",
                    "event_id": "E-1",
                    "series_key": "S-1",
                    "summary": "需求评审",
                    "dtstart": f"{day}T10:00:00+08:00",
                    "dtend": f"{day}T11:00:00+08:00",
                    "type": "Single",
                    "attendees": ["张三"],
                }
            ],
            "summary": {"events": 1},
            "warnings": [],
        })

    def test_prepare_is_read_only_and_summarizes_previous_sources_and_work(self):
        empty = json.loads(self.run_cli("prepare", "--day", "2026-08-09", "--json").stdout)
        self.assertFalse(empty["report"]["exists"])
        self.assertIsNone(empty["previous_report"])
        self.assertFalse(empty["sources"]["sessions"]["ready"])
        self.assertFalse(empty["work"]["initialized"])
        self.assertFalse(self.daily_dir.exists())

        # 2026-08-05 confirmed, 2026-08-06 recorded, 2026-08-07 draft, 2026-08-08 missing.
        for day, status in (("2026-08-05", "confirmed"), ("2026-08-06", "recorded")):
            self.run_cli("begin", "--day", day)
            self.write_body(day, f"# 当日概览\n\n{status}。\n")
            self.settle(day, status)
        self.run_cli("begin", "--day", "2026-08-07")
        self.write_body("2026-08-07", "# 当日概览\n\n草稿。\n")

        self._commit_sessions_scan("2026-08-09", "SCAN-20260809-001")
        cal_scan = self._commit_calendar_scan("2026-08-09")
        cfg = json.loads(self.config_path.read_text(encoding="utf-8"))
        cfg["modules"]["calendar"] = {"enabled": True}
        self.config_path.write_text(json.dumps(cfg, ensure_ascii=False), encoding="utf-8")

        (self.data_dir / "entries.json").write_text(
            json.dumps({
                "updated_at": "2026-08-09T18:00:00+08:00",
                "entries": [
                    {
                        "id": "NOTE-20260809-001",
                        "kind": "note",
                        "text": "今日关键取舍：放弃重重写解析器",
                        "project": None,
                        "status": "open",
                        "note": None,
                        "ref": None,
                        "context": None,
                        "created_at": "2026-08-09T17:30:00+08:00",
                        "updated_at": "2026-08-09T17:30:00+08:00",
                    }
                ],
            }, ensure_ascii=False),
            encoding="utf-8",
        )
        (self.data_dir / "events.jsonl").write_text(
            json.dumps({
                "event_id": "EVT-20260809-001",
                "kind": "note_added",
                "entry_id": "NOTE-20260809-001",
                "occurred_at": "2026-08-09T17:30:00+08:00",
                "summary": "记下随记",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )

        prepared = json.loads(self.run_cli("prepare", "--day", "2026-08-09", "--json").stdout)
        self.assertEqual("2026-08-06", prepared["previous_report"]["day"])
        self.assertEqual("recorded", prepared["previous_report"]["status"])
        self.assertEqual(["2026-08-08"], prepared["previous_report"]["gap_missing_days"])
        self.assertEqual(["2026-08-07"], prepared["previous_report"]["gap_draft_days"])
        self.assertTrue(prepared["sources"]["sessions"]["ready"])
        self.assertEqual("SCAN-20260809-001", prepared["sources"]["sessions"]["latest_scan"]["scan_id"])
        self.assertTrue(prepared["sources"]["calendar"]["ready"])
        self.assertEqual(cal_scan["scan_id"], prepared["sources"]["calendar"]["latest_scan"]["scan_id"])
        self.assertTrue(prepared["work"]["initialized"])
        self.assertEqual(1, len(prepared["work"]["same_day_entries"]))
        self.assertEqual(1, len(prepared["work"]["window_events"]))

    def test_write_absorbs_sessions_and_calendar_scans_and_rejects_conflicts(self):
        scan_id = self._commit_sessions_scan("2026-08-09", "SCAN-20260809-002", status="partial")
        cal_scan = self._commit_calendar_scan("2026-08-09")
        self.run_cli("begin", "--day", "2026-08-09")

        conflict = self.run_cli(
            "write", "--day", "2026-08-09", "--body-file", "-",
            "--sessions-scan-id", scan_id, "--sessions-partial", "0",
            input_text="# 当日概览\n\n测试。\n", check=False,
        )
        self.assertEqual(1, conflict.returncode)
        self.assertIn("不能与", conflict.stderr)

        written = json.loads(
            self.run_cli(
                "write", "--day", "2026-08-09", "--body-file", "-",
                "--sessions-scan-id", scan_id,
                "--calendar-scan-id", cal_scan["scan_id"],
                "--json",
                input_text="# 当日概览\n\n完成合成能力接入。\n",
            ).stdout
        )
        self.assertEqual(1, written["sessions_activities"])
        self.assertEqual(1, written["sessions_partial"])
        self.assertEqual(1, written["calendar_events"])
        self.assertEqual([], written["lint_warnings"])

        meta, _body = store.read_report(self.report("2026-08-09"))
        self.assertEqual(["CAL-aabbccddeeff"], meta["calendar_event_ids"])
        self.assertEqual("recorded", written["status"])
        self.assertEqual("recorded", meta["status"])
        self.assertTrue(meta["recorded_at"])
        self.assertEqual(0, self.run_cli("validate", check=False).returncode)

        wrong_day = self.run_cli("begin", "--day", "2026-08-10")
        self.assertEqual(0, wrong_day.returncode)
        mismatch = self.run_cli(
            "write", "--day", "2026-08-10", "--body-file", "-",
            "--sessions-scan-id", scan_id,
            input_text="# 当日概览\n\n测试。\n", check=False,
        )
        self.assertEqual(1, mismatch.returncode)
        self.assertIn("窗口不是 2026-08-10", mismatch.stderr)

    def _write(self, body, *arguments, day="2026-08-09", check=True):
        return self.run_cli(
            "write", "--day", day, "--body-file", "-", *arguments, "--json",
            input_text=body, check=check,
        )

    def test_day_settles_only_when_every_needed_source_was_read(self):
        scan_id = self._commit_sessions_scan()
        self.run_cli("begin", "--day", "2026-08-09")

        body = "# 当日概览\n\n完成合成能力接入。\n"
        self.assertEqual("draft", json.loads(self._write(body).stdout)["status"])
        held = json.loads(self._write(body, "--sessions-scan-id", scan_id, "--draft").stdout)
        self.assertEqual("draft", held["status"])
        self.assertIsNone(held["recorded_at"])

        settled = json.loads(self._write(body, "--sessions-scan-id", scan_id).stdout)
        self.assertEqual("recorded", settled["status"])
        self.assertIsNone(settled["superseded"])

    def test_answers_replace_the_prose_and_keep_evidence_and_the_old_text(self):
        scan_id = self._commit_sessions_scan()
        cal_scan = self._commit_calendar_scan()
        self.run_cli("begin", "--day", "2026-08-09")
        self._write(
            "# 当日概览\n\n接入完成。\n\n## 待回答\n\n- 需求评审去了没有？\n",
            "--sessions-scan-id", scan_id, "--calendar-scan-id", cal_scan["scan_id"],
            "--unresolved", "1",
        )
        before = self.report().read_bytes()
        first_meta, _body = store.read_report(self.report())

        # Two answers in a row land within the same second.
        first = json.loads(self._write("# 当日概览\n\n第一次改。\n", "--unresolved", "0").stdout)
        second = json.loads(self._write("# 当日概览\n\n第二次改。\n").stdout)

        self.assertEqual(before, Path(first["superseded"]).read_bytes())
        self.assertIn("第一次改", Path(second["superseded"]).read_text(encoding="utf-8"))
        self.assertEqual(2, len(store.superseded_paths(self.reports_root, date(2026, 8, 9))))
        meta, body = store.read_report(self.report())
        self.assertIn("第二次改", body)
        self.assertEqual("0", meta["unresolved"])
        self.assertEqual({**first_meta, "unresolved": "0"}, meta)
        self.assertEqual(0, self.run_cli("validate", check=False).returncode)

    def test_recorded_day_never_falls_back_to_a_draft(self):
        scan_id = self._commit_sessions_scan()
        self.run_cli("begin", "--day", "2026-08-09")
        self._write("# 当日概览\n\n接入完成。\n", "--sessions-scan-id", scan_id)
        before = self.report().read_bytes()

        for arguments in (("--activity-id", ACTIVITY_1), ("--sessions-scan-id", scan_id, "--draft")):
            with self.subTest(arguments=arguments):
                refused = self._write("# 当日概览\n\n改写。\n", *arguments, check=False)
                self.assertEqual(1, refused.returncode)
                self.assertIn("已记录", refused.stderr)
                self.assertEqual(before, self.report().read_bytes())
                self.assertEqual([], store.superseded_paths(self.reports_root, date(2026, 8, 9)))

    def test_write_rejects_leaks_and_broken_main_threads(self):
        self.run_cli("begin", "--day", "2026-08-09")
        before = self.report().read_bytes()

        def threads(count, effort="精力：约 1 小时"):
            return "".join(f"## 主线{index}\n\n{effort}\n\n做成了。\n\n" for index in range(count))

        bad_bodies = [
            ("内部 ID", "# 当日概览\n\n完成了 TASK-20260809-001。\n"),
            ("完整 commit SHA", f"# 当日概览\n\n已提交 {'a' * 40}。\n"),
            ("本机绝对路径", "# 当日概览\n\n改了 /Users/demo/project/main.py。\n"),
            ("主线最多 3 条", "# 当日概览\n\n" + threads(4)),
            ("第一行须是", "# 当日概览\n\n" + threads(1, "做成了一件事。")),
            ("第一行须是", "# 当日概览\n\n" + threads(1, "精力：")),
            ("第一行须是", "# 当日概览\n\n## 只有标题\n"),
            ("第一行须是", "# 当日概览\n\n## 待办与依赖\n\n- 等张三反馈\n"),
        ]
        for label, bad_body in bad_bodies:
            with self.subTest(case=label, body=bad_body[-20:]):
                rejected = self._write(bad_body, check=False)
                self.assertEqual(1, rejected.returncode)
                self.assertIn("正文检查未通过", rejected.stderr)
                self.assertIn(label, rejected.stderr)
                self.assertEqual(before, self.report().read_bytes())

        # Fewer than three main threads, or none at all, is a normal day.
        others = "## 还做了\n\n" + "".join(f"- 项目：事项 {index}（约 1 小时）\n" for index in range(12))
        for count in (0, 1, 3):
            with self.subTest(threads=count):
                written = json.loads(self._write("# 当日概览\n\n正常。\n\n" + threads(count) + others).stdout)
                self.assertEqual([], written["lint_warnings"])

    def test_lint_judges_the_form_of_new_days_but_not_confirmed_history(self):
        old_form = "# 当日概览\n\n推进正常。\n\n## 旧写法的主线\n\n没有精力行。\n\n## 待办与依赖\n\n- 等张三反馈\n"
        for day in ("2026-08-08", "2026-08-09"):
            self.run_cli("begin", "--day", day)
            self.write_body(day, old_form)
        self.settle("2026-08-08", "confirmed")
        self.settle("2026-08-09", "recorded")

        strict = self.run_cli("lint", "--strict", "--json", check=False)
        self.assertEqual(1, strict.returncode)
        results = {item["day"]: item for item in json.loads(strict.stdout)["reports"]}
        self.assertEqual([], results["2026-08-08"]["errors"] + results["2026-08-08"]["warnings"])
        self.assertIn("第一行须是", results["2026-08-09"]["errors"][0])
        self.assertEqual(0, self.run_cli("validate", check=False).returncode)


if __name__ == "__main__":
    unittest.main()
