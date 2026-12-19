"""Codex typed action items and compressed rollouts (synthetic sources only)."""

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from lifeos_sessions.codex import CodexAdapter
from lifeos_sessions.evidence import read_evidence

from tests.test_sessions_codex import as_dict, epoch_ms, request, write_jsonl


def _item(at: str, turn: str, item: dict) -> dict:
    return {"timestamp": at, "type": "event_msg",
            "payload": {"type": "item_completed", "thread_id": "thread-items", "turn_id": turn, "item": item}}


def current_format_rollout() -> list:
    """One turn as Codex writes it since 2026-09: wrapper call plus typed items."""
    turn = "turn-items"
    wrapper_js = 'const r = await tools.exec_command({cmd: "pytest -q"});\nreturn r;'
    return [
        {"timestamp": "2026-08-08T07:00:00Z", "type": "session_meta", "payload": {"id": "thread-items", "cwd": "/repo"}},
        {"timestamp": "2026-08-08T07:00:01Z", "type": "turn_context", "payload": {"turn_id": turn}},
        {"timestamp": "2026-08-08T07:00:02Z", "type": "response_item", "payload": {
            "type": "message", "role": "user", "content": [{"type": "input_text", "text": "修复测试并验证"}]}},
        {"timestamp": "2026-08-08T07:00:02Z", "type": "token_usage_record", "payload": {"input_tokens": 12}},
        {"timestamp": "2026-08-08T07:00:02Z", "type": "response_item", "payload": {"type": "additional_tools", "tools": []}},
        {"timestamp": "2026-08-08T07:00:02Z", "type": "response_item", "payload": {"type": "configuration_update"}},
        {"timestamp": "2026-08-08T07:00:03Z", "type": "world_state", "payload": {"cwd": "/repo"}},
        {"timestamp": "2026-08-08T07:00:04Z", "type": "response_item", "payload": {
            "type": "custom_tool_call", "name": "exec", "call_id": "call-wrapper", "input": wrapper_js}},
        _item("2026-08-08T07:00:05Z", turn, {
            "type": "CommandExecution", "id": "exec-1", "command": ["/bin/zsh", "-lc", "pytest -q"],
            "cwd": "file:///repo", "status": "failed", "exit_code": 1,
            "aggregated_output": "PRIVATE_TOOL_OUTPUT_SHOULD_NOT_APPEAR"}),
        _item("2026-08-08T07:00:06Z", turn, {
            "type": "FileChange", "id": "exec-2", "status": "completed",
            "changes": {"/repo/src/app.py": {"type": "update", "unified_diff": "PRIVATE_DIFF_SHOULD_NOT_APPEAR",
                                             "move_path": None}},
            "stdout": "Success.", "stderr": ""}),
        _item("2026-08-08T07:00:07Z", turn, {
            "type": "McpToolCall", "id": "exec-3", "server": "t3-code", "tool": "preview_open",
            "arguments": {"url": "http://localhost:5173"}, "status": "failed",
            "result": {"content": [{"type": "text", "text": "preview capability is off"}], "isError": True}}),
        {"timestamp": "2026-08-08T07:00:08Z", "type": "response_item", "payload": {
            "type": "function_call", "name": "js", "namespace": "mcp__cua_repl", "call_id": "call-js",
            "arguments": json.dumps({"code": "await cua.getState()"})}},
        _item("2026-08-08T07:00:09Z", turn, {
            "type": "McpToolCall", "id": "call-js", "server": "cua_repl", "tool": "js",
            "arguments": {"code": "await cua.getState()"}, "status": "completed",
            "result": {"content": [{"type": "text", "text": "PRIVATE_TOOL_OUTPUT_SHOULD_NOT_APPEAR"}], "isError": False}}),
        {"timestamp": "2026-08-08T07:00:09Z", "type": "response_item", "payload": {
            "type": "function_call_output", "call_id": "call-js", "output": "{}"}},
        _item("2026-08-08T07:00:10Z", turn, {"type": "Reasoning", "id": "rs-1", "summary": []}),
        {"timestamp": "2026-08-08T07:00:11Z", "type": "response_item", "payload": {
            "type": "custom_tool_call_output", "call_id": "call-wrapper", "output": "done"}},
        {"timestamp": "2026-08-08T07:00:12Z", "type": "response_item", "payload": {
            "type": "message", "role": "assistant", "phase": "final_answer",
            "content": [{"type": "output_text", "text": "测试仍失败，已改 app.py。"}]}},
    ]


ROLLOUT = Path("sessions") / "2026" / "08" / "08" / "rollout-2026-08-08T07-00-00-items.jsonl"


class CodexTypedItemsTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name) / ".codex"

    def tearDown(self):
        self.temp.cleanup()

    def scan(self, root=None):
        return CodexAdapter(root=root or self.root).scan(request("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z"))

    def test_typed_items_are_the_action_evidence_and_bookkeeping_is_known_noise(self):
        write_jsonl(self.root / ROLLOUT, current_format_rollout())
        result = self.scan()
        self.assertEqual("complete", result.status, result.warnings)
        [item] = [as_dict(value) for value in result.slices]
        self.assertEqual("complete", item["content_completeness"])
        self.assertFalse(any(warning.startswith("unknown_record_type") for warning in item["warnings"]))
        evidence = item["execution_evidence"]
        self.assertEqual(["/repo/src/app.py"], evidence["changed_targets"])
        self.assertIn("pytest -q: failed", evidence["verifications"])
        self.assertIn("pytest -q (exit 1)", evidence["failures"])
        self.assertIn("t3-code.preview_open: failed", evidence["tool_calls"])
        self.assertTrue(any("preview capability is off" in value for value in evidence["failures"]))
        # The wrapper is not reported as an action of its own, and a direct
        # call pairs with its item instead of appearing twice.
        calls = evidence["tool_calls"] + evidence["verifications"]
        self.assertFalse(any(value.startswith("exec:") for value in calls), calls)
        self.assertEqual(["js: passed"], [value for value in calls if "js" in value])
        dumped = json.dumps(item, ensure_ascii=False)
        self.assertNotIn("PRIVATE_TOOL_OUTPUT_SHOULD_NOT_APPEAR", dumped)
        self.assertNotIn("PRIVATE_DIFF_SHOULD_NOT_APPEAR", dumped)

    @unittest.skipUnless(shutil.which("zstd"), "zstd is required to build the compressed fixture")
    def test_compressed_rollout_yields_the_same_slice_and_evidence_still_reads_back(self):
        plain_root = Path(self.temp.name) / "plain"
        write_jsonl(plain_root / ROLLOUT, current_format_rollout())
        write_jsonl(self.root / ROLLOUT, current_format_rollout())
        path = self.root / ROLLOUT
        subprocess.run(["zstd", "-q", "--rm", str(path)], check=True)
        self.assertFalse(path.exists())
        self.assertTrue(path.with_name(path.name + ".zst").exists())

        compressed = self.scan()
        plain = self.scan(plain_root)
        self.assertEqual("complete", compressed.status, compressed.warnings)
        self.assertEqual([as_dict(value) for value in plain.slices], [as_dict(value) for value in compressed.slices])

        [item] = [as_dict(value) for value in compressed.slices]
        ref = item["execution_evidence"]["source_refs"][0]
        page = read_evidence(item, ref, self.root)
        self.assertTrue(page["source_verified"])

    def test_without_zstd_the_scan_counts_unread_compressed_sessions(self):
        write_jsonl(self.root / ROLLOUT, current_format_rollout())
        path = self.root / ROLLOUT
        path.rename(path.with_name(path.name + ".zst"))  # content is never opened
        empty_bin = Path(self.temp.name) / "empty-bin"
        empty_bin.mkdir()
        with mock.patch.dict(os.environ, {"PATH": str(empty_bin)}):
            result = self.scan()
        self.assertEqual("partial", result.status)
        self.assertEqual([], list(result.slices))
        self.assertIn("compressed_unreadable:zstd_missing:1", result.warnings)
        self.assertEqual(1, result.stats["compressed_unread"])

    def test_rollouts_outside_the_window_are_not_read_and_rescan_reuses_checkpoint(self):
        old = self.root / "sessions" / "2026" / "08" / "01" / "rollout-2026-08-01T07-00-00-old.jsonl"
        write_jsonl(old, [
            {"timestamp": "2026-08-01T07:00:00Z", "type": "session_meta", "payload": {"id": "thread-old"}},
            {"timestamp": "2026-08-01T07:00:01Z", "type": "event_msg", "payload": {"type": "user_message", "message": "旧会话"}},
        ])
        finished = epoch_ms("2026-08-01T07:00:01Z") / 1000
        os.utime(old, (finished, finished))
        later = self.root / "sessions" / "2026" / "08" / "20" / "rollout-2026-08-20T07-00-00-later.jsonl"
        write_jsonl(later, [
            {"timestamp": "2026-08-20T07:00:00Z", "type": "session_meta", "payload": {"id": "thread-later"}},
            {"timestamp": "2026-08-20T07:00:01Z", "type": "event_msg", "payload": {"type": "user_message", "message": "以后的会话"}},
        ])
        write_jsonl(self.root / ROLLOUT, current_format_rollout())

        first = self.scan()
        self.assertEqual(1, first.stats["files_read"])
        self.assertEqual(2, first.stats["files_skipped"])
        second = CodexAdapter(root=self.root).scan(
            request("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z", checkpoint=first.checkpoint)
        )
        self.assertEqual(0, second.stats["files_read"])
        self.assertEqual(len(first.slices), len(second.reused_slice_ids))


if __name__ == "__main__":
    unittest.main()
