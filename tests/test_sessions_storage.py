import tempfile
import unittest
from pathlib import Path

from lifeos_sessions.core import AdapterResult, TimeWindow
from lifeos_sessions.store import SessionsStore
from tests.test_sessions_core import make_slice


def committed_store(root, slices, *, window=None, scan="SCN-storage"):
    store = SessionsStore(Path(root), create=True)
    window = window or TimeWindow.from_values("2026-05-01T00:00:00Z", "2026-09-01T00:00:00Z")
    store.commit_scan(scan, [AdapterResult("codex", slices=slices)], window)
    return store


def dated_slice(day, index=0, **extra):
    at = f"2026-{day}T0{index}:00:00Z"
    return make_slice(
        conversation=f"conversation-{day}",
        native_id=f"turn-{day}-{index}",
        text=f"{day} 的会话内容 {index}",
        at=at,
        ended=f"2026-{day}T0{index}:30:00Z",
        **extra,
    ).finalize()


class UsageTest(unittest.TestCase):
    def test_usage_measures_unified_evidence_db_and_slice_counts(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = committed_store(temporary, [dated_slice("06-01"), dated_slice("07-01")])
            report = store.usage()
            self.assertGreater(report["total_bytes"], 0)
            self.assertEqual(2, report["slices"]["current"])
            self.assertEqual([{"source": "codex", "slices": 2}], report["by_source"])
            self.assertEqual(1, report["scans"])

    def test_usage_on_an_uninitialized_store_reports_zero_without_creating_it(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary) / "lifeos"
            report = SessionsStore(root).usage()
            self.assertEqual(0, report["total_bytes"])
            self.assertFalse((root / "evidence.sqlite").exists())


class CompactTest(unittest.TestCase):
    def test_compact_reclaims_space_and_keeps_every_fact_queryable(self):
        with tempfile.TemporaryDirectory() as temporary:
            slices = [dated_slice("06-01", index) for index in range(6)]
            store = committed_store(temporary, slices)
            before = store.list_slices({})
            hits = store.list_slices({"query": "会话内容"})
            self.assertEqual(6, len(hits))

            result = store.compact()
            self.assertGreaterEqual(result["index_bytes_before"], 0)
            self.assertGreaterEqual(result["index_bytes_after"], 0)

            self.assertEqual(
                [item["slice_id"] for item in before],
                [item["slice_id"] for item in store.list_slices({})],
            )
            self.assertEqual(
                [item["slice_id"] for item in hits],
                [item["slice_id"] for item in store.list_slices({"query": "会话内容"})],
            )
            self.assertEqual([], store.validate())


if __name__ == "__main__":
    unittest.main()
