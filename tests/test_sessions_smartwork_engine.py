"""SmartWork's embedded Claude Code engine transcripts (synthetic sources only)."""

import json
import tempfile
import unittest
from pathlib import Path

from lifeos_sessions.claude import ClaudeAdapter
from lifeos_sessions.core import SourceScanRequest, TimeWindow
from lifeos_sessions.evidence import read_evidence
from lifeos_sessions.smartwork import SmartworkAdapter

from tests.test_sessions import install_smartwork_fixture, slice_dict


ENGINE_EVENTS = [
    {"type": "user", "sessionId": "sw-engine", "uuid": "engine-user", "timestamp": "2026-08-08T03:00:00Z",
     "cwd": "/synthetic/workplace", "message": {"role": "user", "content": "整理本周的工单"}},
    {"type": "assistant", "sessionId": "sw-engine", "uuid": "engine-tool", "parentUuid": "engine-user",
     "timestamp": "2026-08-08T03:00:01Z", "message": {"role": "assistant", "stop_reason": "tool_use", "content": [
         {"type": "tool_use", "id": "toolu_1", "name": "Bash", "input": {"command": "ls tickets"}}]}},
    {"type": "user", "sessionId": "sw-engine", "uuid": "engine-result", "parentUuid": "engine-tool",
     "timestamp": "2026-08-08T03:00:02Z", "toolUseResult": {"stdout": "PRIVATE_TOOL_OUTPUT"},
     "message": {"role": "user", "content": [
         {"type": "tool_result", "tool_use_id": "toolu_1", "content": "PRIVATE_TOOL_OUTPUT", "is_error": False}]}},
    {"type": "atis-latch", "sessionId": "sw-engine", "atis": "synthetic"},
    {"type": "assistant", "sessionId": "sw-engine", "uuid": "engine-final", "parentUuid": "engine-result",
     "timestamp": "2026-08-08T03:00:03Z", "message": {"role": "assistant", "stop_reason": "end_turn",
                                                       "content": "本周工单已整理。"}},
]


def write_engine_session(root: Path) -> Path:
    path = root / "engins" / "claude" / "projects" / "-synthetic-workplace" / "sw-engine.jsonl"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(item, ensure_ascii=False) + "\n" for item in ENGINE_EVENTS), encoding="utf-8")
    return path


def request(checkpoint=None, includes=()):
    return SourceScanRequest(
        window=TimeWindow.from_values("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z"),
        includes=tuple(includes),
        checkpoint=checkpoint,
    )


class SmartworkEngineTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / ".SmartWork"
        self.root.mkdir()

    def tearDown(self):
        self.temp.cleanup()

    def test_engine_transcript_becomes_a_smartwork_slice_with_its_own_identity(self):
        write_engine_session(self.root)
        result = SmartworkAdapter(root=self.root).scan(request())
        self.assertEqual("complete", result.status, result.warnings)
        [item] = [slice_dict(value) for value in result.slices]
        self.assertEqual("smartwork", item["source"])
        self.assertEqual("complete", item["content_completeness"])
        self.assertEqual(["整理本周的工单", "本周工单已整理。"], [block["text"] for block in item["blocks"]])
        self.assertIn("ls tickets: passed", item["execution_evidence"]["tool_calls"])
        self.assertTrue(all(ref.startswith("smartwork:") for ref in item["source_refs"]))
        self.assertNotIn("PRIVATE_TOOL_OUTPUT", json.dumps(item, ensure_ascii=False))
        # The same transcript read as Claude must not collide with it.
        claude = ClaudeAdapter(self.root / "engins" / "claude", name="claude").scan(request())
        self.assertNotEqual(item["slice_id"], slice_dict(claude.slices[0])["slice_id"])

        ref = item["source_meta"]["evidence_records"][0]["ref"]
        roots = (self.root / "engins" / "claude" / "projects", self.root / "sessions")
        self.assertTrue(read_evidence(item, ref, roots)["source_verified"])

        only = SmartworkAdapter(root=self.root).scan(request(includes=("smartwork:sw-engine",)))
        self.assertEqual([item["slice_id"]], [slice_dict(value)["slice_id"] for value in only.slices])

    def test_legacy_rollouts_and_engine_sessions_are_read_together_and_reused(self):
        install_smartwork_fixture(self.root)
        legacy_only = SmartworkAdapter(root=self.root).scan(request())
        write_engine_session(self.root)

        first = SmartworkAdapter(root=self.root).scan(request())
        sources = {slice_dict(value)["conversation"]["id"] for value in first.slices}
        self.assertIn("sw-engine", sources)
        self.assertEqual(len(legacy_only.slices) + 1, len(first.slices))
        self.assertIn("claude_engine", first.checkpoint)

        second = SmartworkAdapter(root=self.root).scan(request(checkpoint=first.checkpoint))
        self.assertEqual(
            sorted(slice_dict(value)["slice_id"] for value in first.slices),
            sorted([*second.reused_slice_ids, *(slice_dict(value)["slice_id"] for value in second.slices)]),
        )
        self.assertEqual(0, len(second.slices))


if __name__ == "__main__":
    unittest.main()
