import tempfile
import unittest
from pathlib import Path

from lifeos_sessions.core import AdapterResult, SessionError, SessionsService, TimeWindow, TurnOmission
from lifeos_sessions.evidence import read_evidence
from lifeos_sessions.store import SessionsStore
from tests.test_sessions_core import make_slice


WINDOW = TimeWindow.from_values("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z")
SOURCES = ("codex", "claude", "smartwork", "deepseek", "pi", "antigravity")


class _Adapter:
    def __init__(self, source, slices=()):
        self.name = source
        self.adapter_version = "fixture"
        self._slices = list(slices)

    def scan(self, _request):
        return AdapterResult(source=self.name, slices=self._slices)


def _slice(conversation, turn, at, ended):
    return make_slice(conversation=conversation, native_id=turn, text=f"{conversation} {turn}", at=at, ended=ended)


class RebuildCarryForwardTest(unittest.TestCase):
    def setUp(self):
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.active = SessionsStore(Path(self._temporary.name) / "sessions", create=True)
        self.rotated = _slice("rotated", "turn-1", "2026-08-08T01:00:00Z", "2026-08-08T01:10:00Z").finalize()
        self.stale = _slice("live", "turn-1", "2026-08-08T02:00:00Z", "2026-08-08T02:10:00Z").finalize()
        self.older = _slice("older", "turn-1", "2026-08-01T01:00:00Z", "2026-08-01T01:10:00Z").finalize()
        self.omission = TurnOmission(
            source="codex",
            conversation={"id": "rotated"},
            native_unit={"kind": "turn", "id": "turn-aborted"},
            at="2026-08-08T01:20:00Z",
            adapter={"name": "codex", "version": "fixture"},
        ).finalize()
        self.active.commit_scan(
            "SCN-history",
            [AdapterResult("codex", slices=[self.rotated, self.stale, self.older], omissions=[self.omission])],
            TimeWindow.from_values("2026-08-01T00:00:00Z", "2026-08-09T00:00:00Z"),
        )
        # The rescan still reads the "live" conversation, now with a
        # different turn, and can no longer read the "rotated" one.
        self.fresh = _slice("live", "turn-2", "2026-08-08T03:00:00Z", "2026-08-08T03:10:00Z")
        adapters = {source: _Adapter(source) for source in SOURCES}
        adapters["codex"] = _Adapter("codex", [self.fresh])
        self.service = SessionsService(adapters, self.active)

    def _current_ids(self):
        return {row["slice_id"] for row in self.active.current_slice_identities()}

    def test_apply_keeps_history_the_rescan_cannot_regenerate(self):
        result = self.service.rebuild(WINDOW, sources=list(SOURCES), apply=True)

        self.assertTrue(result["rebuild"]["applied"])
        carried = result["rebuild"]["carried_forward"]
        self.assertEqual({"outside_window": 1, "source_unavailable": 1}, carried["slices"])
        self.assertEqual({"outside_window": 0, "source_unavailable": 1}, carried["omissions"])
        current = self._current_ids()
        self.assertIn(self.rotated.slice_id, current)
        self.assertIn(self.older.slice_id, current)
        self.assertIn(self.fresh.finalize().slice_id, current)
        # A conversation the rescan reproduced is owned by the rescan.
        self.assertNotIn(self.stale.slice_id, current)
        self.assertEqual(self.rotated.to_dict()["blocks"], self.active.show(self.rotated.slice_id)["blocks"])
        self.assertEqual([self.omission.omission_id], [row["omission_id"] for row in self.active.list_omissions()])
        self.assertEqual([], self.active.validate())

    def test_preview_reports_the_carry_and_leaves_active_unchanged(self):
        before = self._current_ids()
        result = self.service.rebuild(WINDOW, sources=list(SOURCES), apply=False)

        self.assertFalse(result["rebuild"]["applied"])
        self.assertEqual({"outside_window": 1, "source_unavailable": 1}, result["rebuild"]["carried_forward"]["slices"])
        self.assertEqual(before, self._current_ids())


class _DayAdapter:
    """Emits the fixture slices inside each requested window and records the requests."""

    def __init__(self, source, slices=(), failing_day=None):
        self.name = source
        self.adapter_version = "fixture"
        self._slices = [item.finalize() for item in slices]
        self._failing_day = failing_day
        self.requests = []

    def scan(self, request):
        self.requests.append(request)
        window = request.window
        if self._failing_day is not None and window.from_iso.startswith(self._failing_day):
            return AdapterResult(source=self.name, status="failed", error={"code": "fixture_failed"})
        inside = [
            item for item in self._slices
            if window.from_iso <= item.started_at < window.to_iso
        ]
        return AdapterResult(
            source=self.name,
            slices=inside,
            checkpoint={"through": window.to_iso},
            warnings=("format_drift types=fixture:1", {"code": "fixture_object", "count": 1}),
        )


class DayByDayRebuildTest(unittest.TestCase):
    WINDOW = TimeWindow.from_values("2026-08-06T00:00:00+08:00", "2026-08-08T12:00:00+08:00")

    def _run(self, codex, apply=True):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        active = SessionsStore(Path(temporary.name) / "sessions", create=True)
        adapters = {source: _DayAdapter(source) for source in SOURCES}
        adapters["codex"] = codex
        result = SessionsService(adapters, active).rebuild(self.WINDOW, sources=list(SOURCES), apply=apply)
        return active, result

    def test_scans_each_local_day_resuming_from_the_previous_checkpoint(self):
        # UTC times; the second turn runs across local (+08:00) midnight.
        first = _slice("c1", "turn-1", "2026-08-06T01:00:00Z", "2026-08-06T01:10:00Z")
        second = _slice("c1", "turn-2", "2026-08-07T15:50:00Z", "2026-08-07T16:20:00Z")
        third = _slice("c2", "turn-1", "2026-08-08T02:00:00Z", "2026-08-08T02:05:00Z")
        codex = _DayAdapter("codex", [first, second, third])

        active, result = self._run(codex)

        self.assertTrue(result["rebuild"]["applied"])
        self.assertEqual(
            [
                ("2026-08-05T16:00:00Z", "2026-08-06T16:00:00Z"),
                ("2026-08-06T16:00:00Z", "2026-08-07T16:00:00Z"),
                ("2026-08-07T16:00:00Z", "2026-08-08T04:00:00Z"),
            ],
            [(request.window.from_iso, request.window.to_iso) for request in codex.requests],
        )
        self.assertEqual(
            [None, {"through": "2026-08-06T16:00:00Z"}, {"through": "2026-08-07T16:00:00Z"}],
            [request.checkpoint for request in codex.requests],
        )
        self.assertEqual(3, len(result["scan_ids"]))
        self.assertEqual("complete", result["status"])
        codex_result = next(item for item in result["sources"] if item["source"] == "codex")
        self.assertEqual(3, codex_result["stats"]["created"])
        self.assertEqual(
            ["format_drift types=fixture:1", {"code": "fixture_object", "count": 1}], codex_result["warnings"]
        )
        self.assertEqual(
            {item.finalize().slice_id for item in (first, second, third)},
            {row["slice_id"] for row in active.current_slice_identities()},
        )
        self.assertEqual([], active.validate())

    def test_one_failed_day_refuses_the_switch(self):
        codex = _DayAdapter("codex", failing_day="2026-08-06T16")
        active, result = self._run(codex)

        self.assertFalse(result["rebuild"]["applied"])
        self.assertEqual(["codex"], result["rebuild"]["failed_sources"])
        codex_result = next(item for item in result["sources"] if item["source"] == "codex")
        self.assertEqual("failed", codex_result["status"])
        self.assertEqual("2026-08-06T16:00:00Z", codex_result["errors"][0]["window"]["from_iso"])
        self.assertEqual([], list(active.current_slice_identities()))


class RotatedEvidenceTest(unittest.TestCase):
    def test_missing_source_file_is_reported_as_rotated(self):
        with tempfile.TemporaryDirectory() as temporary:
            item = {
                "slice_id": "SLC-fixture",
                "source": "claude",
                "source_meta": {"evidence_records": [
                    {"ref": "claude:s:r", "locator": "-project/s.jsonl", "offset": 0, "length": 10, "sha256": "0" * 64},
                ]},
            }
            with self.assertRaisesRegex(SessionError, "rotated"):
                read_evidence(item, "claude:s:r", Path(temporary))


if __name__ == "__main__":
    unittest.main()
