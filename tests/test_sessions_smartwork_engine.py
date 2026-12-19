"""SmartWork's embedded Claude Code engine transcripts (synthetic sources only)."""

import json
import tempfile
import unittest
from pathlib import Path

from unittest import mock

from lifeos_sessions.adapters import build_adapters, source_roots
from lifeos_sessions.claude import ClaudeAdapter
from lifeos_sessions.core import SourceScanRequest, TimeWindow
from lifeos_sessions.evidence import read_evidence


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


def slice_dict(value):
    return value.to_dict() if hasattr(value, "to_dict") else value


def request(checkpoint=None, includes=()):
    return SourceScanRequest(
        window=TimeWindow.from_values("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z"),
        includes=tuple(includes),
        checkpoint=checkpoint,
    )


class SmartworkEngineTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.home = Path(self.temp.name)
        self.root = self.home / ".SmartWork"
        self.root.mkdir()
        patcher = mock.patch("pathlib.Path.home", return_value=self.home)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tearDown(self):
        self.temp.cleanup()

    def test_engine_transcript_becomes_a_smartwork_slice_with_its_own_identity(self):
        write_engine_session(self.root)
        [adapter] = build_adapters(["smartwork"])
        result = adapter.scan(request())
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
        self.assertTrue(read_evidence(item, ref, source_roots("smartwork"))["source_verified"])

        only = adapter.scan(request(includes=("smartwork:sw-engine",)))
        self.assertEqual([item["slice_id"]], [slice_dict(value)["slice_id"] for value in only.slices])


if __name__ == "__main__":
    unittest.main()
