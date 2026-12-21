"""Regression tests for sessions pipeline correctness, noise filtering and performance invariants."""

from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from lifeos_sessions.antigravity import AntigravityAdapter
from lifeos_sessions.claude import ClaudeAdapter
from lifeos_sessions.codex import CodexAdapter
from lifeos_sessions.core import (
    MAX_BLOCK_TEXT,
    MAX_SUMMARY_ITEMS,
    AdapterResult,
    SessionsService,
    SourceScanRequest,
    TimeWindow,
)
from lifeos_sessions.deepseek import DeepseekAdapter
from lifeos_sessions.evidence import read_evidence
from lifeos_sessions.pack import build_activity_index, build_analysis_pack
from lifeos_sessions.pi import PiAdapter
from lifeos_sessions.projects import ProjectMap
from lifeos_sessions.responses import SourceProfile, build_session_document, normalize_sessions
from lifeos_sessions.semantics import (
    build_execution_evidence,
    has_substantive_result,
    is_verifying_check,
    prose_lines,
    strip_injected_sections,
)
from lifeos_sessions.store import SessionsStore
from lifeos_sessions.tool_results import failure_text, paired_status
from tests.test_sessions_core import make_slice


def _window(start: str, end: str) -> TimeWindow:
    return TimeWindow.from_values(start, end)


def _write_jsonl(path: Path, records) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n" for item in records),
        encoding="utf-8",
    )
    return path


def _as_dict(item):
    return item.to_dict() if hasattr(item, "to_dict") else item


class ToolResultsHardeningTest(unittest.TestCase):
    def test_explicit_zero_exit_code_beats_session_id_pending(self):
        self.assertEqual("passed", paired_status({"type": "exec_command"}, [{"exit_code": 0, "session_id": "s-1"}]))
        self.assertEqual("passed", paired_status({"type": "exec_command"}, [{"success": True, "session_id": "s-1"}]))
        # Claude/Pi/DeepSeek envelopes set is_error=False even while still running with a session_id.
        self.assertEqual("pending", paired_status({"type": "tool_use"}, [{"is_error": False, "session_id": 42}]))

    def test_inner_stdout_json_and_text_exit_line_do_not_spoof_structured_status(self):
        call = {"type": "function_call", "call_id": "c-1"}
        result = {
            "type": "function_call_output",
            "call_id": "c-1",
            "output": json.dumps({
                "exit_code": 0,
                "stdout": json.dumps({"status": "error", "is_error": True}) + "\nProcess exited with code 1",
            }),
        }
        self.assertEqual("passed", paired_status(call, [result]))

    def test_failure_text_skips_booleans_strips_output_prefix_and_prefers_tail(self):
        self.assertEqual("permission denied", failure_text({"is_error": True, "error": True, "message": "permission denied"}))
        codex_out = "Chunk ID: 1\nWall time: 0.4s\nProcess exited with code 1\nOutput:\nAssertionError: expected 2 got 3"
        text = failure_text({"output": codex_out})
        self.assertIn("AssertionError: expected 2 got 3", text)
        self.assertNotIn("Chunk ID", text)


class SemanticsHardeningTest(unittest.TestCase):
    def test_strip_injected_sections_peels_wrappers_and_keeps_user_prompt(self):
        mixed = (
            "<recommended_plugins>\n大量推荐插件说明\n</recommended_plugins>\n\n"
            "请帮我排查登录接口超时的原因"
        )
        remaining, tags = strip_injected_sections(mixed)
        self.assertEqual("请帮我排查登录接口超时的原因", remaining)
        self.assertEqual(["recommended_plugins"], tags)

        t3_prompt = (
            "<t3_code_instructions>rules</t3_code_instructions>\n"
            "<user_request>给报表加上导出按钮</user_request>\n"
            "<runtime_info>info</runtime_info>\n"
            "<workspace_folders>/repo</workspace_folders>"
        )
        remaining2, tags2 = strip_injected_sections(t3_prompt)
        self.assertEqual("给报表加上导出按钮", remaining2)
        self.assertIn("t3_code_instructions", tags2)
        self.assertIn("workspace_folders", tags2)

        agents_prompt = "# AGENTS.md instructions for /repo\n<INSTRUCTIONS>rules</INSTRUCTIONS>\n实际提问"
        remaining3, tags3 = strip_injected_sections(agents_prompt)
        self.assertEqual("实际提问", remaining3)
        self.assertEqual(["agents_md"], tags3)

    def test_host_preambles_leave_only_what_the_person_typed(self):
        history = "Context handoff (full_thread_summary):\nProvider context handoff. Thread: t-1.\n" + "旧内容\n" * 500
        for preamble, tag in (
            (history, "context_handoff"),
            ("<user_request>\n" + history, "context_handoff"),
            ("You are in a side chat beside the main thread. Answer the user's questions.", "side_chat"),
        ):
            with self.subTest(tag=tag):
                remaining, tags = strip_injected_sections(f"{preamble}\n\nUser message:\n按 B 方案改，别动接口")
                self.assertEqual(("按 B 方案改，别动接口", [tag]), (remaining, tags))
        for opening in ("# Files mentioned by the user:\n\n## a.pptx: /tmp/a.pptx", "# Applications mentioned by the user:\n<appshot>",
                        "## Referenced chats with Codex:\n[]"):
            for marker in ("## My request:", "## My request for Codex:"):
                self.assertEqual(("按模板优化", ["mentions"]), strip_injected_sections(f"{opening}\n{marker}\n按模板优化"))
        self.assertEqual(
            ("做一个心愿墙", ["smartwork_application_context"]),
            strip_injected_sections("<smartwork_application_context>\n记忆\n</smartwork_application_context>\n\n做一个心愿墙"),
        )
        # Codex receives the history as a part of its own, with no message in it.
        self.assertEqual(("", ["context_handoff"]), strip_injected_sections(history))
        quoted = "Context handoff 这个机制是怎么工作的？"
        self.assertEqual((quoted, []), strip_injected_sections(quoted))

    def test_is_verifying_check_requires_command_position_and_handles_wrappers(self):
        self.assertFalse(is_verifying_check("rg pytest lifeos_sessions/: passed"))
        self.assertFalse(is_verifying_check('rg "a|pytest" tests/: passed'))
        self.assertFalse(is_verifying_check("git diff tests/: passed"))
        self.assertTrue(is_verifying_check("uv run pytest -q: passed"))
        self.assertTrue(is_verifying_check('bash -lc "ruff check .": passed'))
        self.assertTrue(is_verifying_check("npm run typecheck: passed"))
        self.assertTrue(is_verifying_check("go vet ./...: passed"))
        self.assertTrue(is_verifying_check("cargo clippy: passed"))
        self.assertTrue(is_verifying_check("python3 -m unittest discover: passed"))

    def test_substantive_result_keeps_concrete_short_failures_and_unverified_write_tools(self):
        filtered = build_execution_evidence(failures=["EACCES", "OOMKilled", "TimeoutError", "error"])
        self.assertEqual(["EACCES", "OOMKilled", "TimeoutError"], filtered["failures"])
        self.assertEqual(1, filtered["omitted_count"])

        empty_evidence = {"changed_targets": [], "verifications": [], "failures": []}
        self.assertTrue(has_substantive_result(build_execution_evidence(failures=["EACCES"])))
        self.assertTrue(has_substantive_result(build_execution_evidence(failures=["OOMKilled"])))
        self.assertTrue(has_substantive_result(build_execution_evidence(failures=["TimeoutError"])))
        self.assertFalse(has_substantive_result(build_execution_evidence(failures=["error"])))
        self.assertTrue(has_substantive_result(empty_evidence, unverified_tools=["apply_patch"]))
        self.assertTrue(has_substantive_result(empty_evidence, unverified_tools=["mcp__jira__update_issue"]))
        self.assertFalse(has_substantive_result(empty_evidence, unverified_tools=["read_file", "grep_search"]))

    def test_prose_lines_keeps_cjk_with_paths_short_english_and_survives_unclosed_fence(self):
        cjk_with_path = "检查 /Users/example/projects/very-long-workspace-name/lifeos_sessions/store.py 的索引问题"
        self.assertEqual([cjk_with_path], prose_lines(cjk_with_path))
        self.assertEqual(["Fix it."], prose_lines("Fix it."))
        unclosed = "```python\nx = 1\n后面忘了闭合围栏但这是中文说明"
        self.assertEqual(["后面忘了闭合围栏但这是中文说明"], prose_lines(unclosed))


class ResponsesAndCodexHardeningTest(unittest.TestCase):
    def test_cross_midnight_turn_produces_identical_revision_across_windows(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _write_jsonl(
                root / "sessions" / "2026" / "08" / "08" / "rollout-midnight.jsonl",
                [
                    {"timestamp": "2026-08-08T23:59:00Z", "type": "session_meta", "payload": {"id": "t-mid", "session_id": "s-mid"}},
                    {"timestamp": "2026-08-08T23:59:05Z", "type": "turn_context", "payload": {"turn_id": "turn-mid", "cwd": "/repo/app"}},
                    {"timestamp": "2026-08-08T23:59:10Z", "type": "event_msg", "payload": {"type": "user_message", "message": "跨午夜请求", "id": "u-mid"}},
                    {"timestamp": "2026-08-09T00:01:00Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final", "content": [{"type": "output_text", "text": "跨午夜答复"}], "id": "a-mid"}},
                ],
            )
            adapter = CodexAdapter(root)
            day1 = adapter.scan(SourceScanRequest(_window("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z")))
            day2 = adapter.scan(SourceScanRequest(_window("2026-08-09T00:00:00Z", "2026-08-10T00:00:00Z")))
            s1 = day1.slices[0].finalize()
            s2 = day2.slices[0].finalize()
            self.assertEqual(s1.slice_id, s2.slice_id)
            self.assertEqual(s1.revision, s2.revision)
            self.assertTrue(all(block["context"] is False for block in s1.blocks))
            self.assertEqual("/repo/app", s1.workspace)

    def test_recommended_plugins_prefix_stripped_and_allow_verdict_excluded(self):
        records_mixed = [
            {"timestamp": "2026-08-08T01:00:00Z", "type": "session_meta", "payload": {"id": "t-mix", "session_id": "s-mix"}},
            {"timestamp": "2026-08-08T01:00:01Z", "type": "turn_context", "payload": {"turn_id": "turn-mix"}},
            {"timestamp": "2026-08-08T01:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "<recommended_plugins>noise</recommended_plugins>\n真正的提问"}},
            {"timestamp": "2026-08-08T01:00:03Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": "答复内容"}]}},
            {"timestamp": "2026-08-08T01:00:04Z", "type": "event_msg", "payload": {"type": "task_complete"}},
        ]
        records_allow = [
            {"timestamp": "2026-08-08T02:00:00Z", "type": "session_meta", "payload": {"id": "t-allow", "session_id": "s-allow"}},
            {"timestamp": "2026-08-08T02:00:01Z", "type": "turn_context", "payload": {"turn_id": "turn-allow"}},
            {"timestamp": "2026-08-08T02:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "The following is the Codex agent history whose request action you are assessing."}},
            {"timestamp": "2026-08-08T02:00:03Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final", "content": [{"type": "output_text", "text": '{"outcome":"allow","risk_level":"low","rationale":"safe"}'}]}},
        ]
        records_deny = [
            {"timestamp": "2026-08-08T02:05:00Z", "type": "session_meta", "payload": {"id": "t-deny", "session_id": "s-deny"}},
            {"timestamp": "2026-08-08T02:05:01Z", "type": "turn_context", "payload": {"turn_id": "turn-deny"}},
            {"timestamp": "2026-08-08T02:05:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "The following is the Codex agent history whose request action you are assessing."}},
            {"timestamp": "2026-08-08T02:05:03Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final", "content": [{"type": "output_text", "text": '{"outcome":"deny","risk_level":"high","rationale":"blocked"}'}]}},
        ]
        profile = SourceProfile("codex", "test")
        docs = [
            build_session_document(source="codex", locator="a.jsonl", records=records_mixed),
            build_session_document(source="codex", locator="b.jsonl", records=records_allow),
            build_session_document(source="codex", locator="c.jsonl", records=records_deny),
        ]
        res = normalize_sessions(docs, _window("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z"), profile)
        self.assertEqual(1, res.stats["approval_verdicts_excluded"])
        by_turn = {item["native_unit"]["id"]: item for item in res.slices}
        self.assertNotIn("turn-allow", by_turn)
        self.assertIn("turn-deny", by_turn)
        mix = by_turn["turn-mix"]
        self.assertEqual("complete", mix["content_completeness"])
        self.assertEqual("user", mix["blocks"][0]["origin"])
        self.assertEqual("真正的提问", mix["blocks"][0]["text"])
        self.assertIn("injected_section:recommended_plugins", mix["omissions"])

    def test_aborted_turn_preserves_unverified_write_tools_long_mutating_cmd_and_move_to_and_bounds_large_text(self):
        long_cmd = "echo " + ("a" * 220) + " && rm -rf build/"
        patch = "*** Begin Patch\n*** Update File: old.py\n*** Move to: new.py\n*** End Patch\n"
        huge_text = "开头提问\n" + ("x" * (MAX_BLOCK_TEXT + 5_000)) + "\n结尾真实需求"
        records = [
            {"timestamp": "2026-08-08T03:00:00Z", "type": "session_meta", "payload": {"id": "t-abort", "session_id": "s-abort"}},
            {"timestamp": "2026-08-08T03:00:01Z", "type": "turn_context", "payload": {"turn_id": "turn-abort"}},
            {"timestamp": "2026-08-08T03:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": huge_text}},
            {"timestamp": "2026-08-08T03:00:03Z", "type": "response_item", "payload": {"type": "function_call", "name": "exec_command", "call_id": "c-long", "arguments": json.dumps({"cmd": long_cmd})}},
            {"timestamp": "2026-08-08T03:00:04Z", "type": "response_item", "payload": {"type": "function_call", "name": "apply_patch", "call_id": "c-patch", "input": patch}},
            {"timestamp": "2026-08-08T03:00:04.500Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c-patch", "output": '{"exit_code":0}'}},
            {"timestamp": "2026-08-08T03:00:05Z", "type": "event_msg", "payload": {"type": "turn_aborted", "reason": "interrupted"}},
        ]
        doc = build_session_document(source="codex", locator="abort.jsonl", records=records)
        res = normalize_sessions([doc], _window("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z"), SourceProfile("codex", "test"))
        self.assertEqual(1, len(res.slices))
        self.assertEqual(0, len(res.omissions))
        item = res.slices[0]
        self.assertEqual("interrupted_with_result", item["turn_completion"])
        self.assertEqual("complete", item["content_completeness"])
        self.assertIn("new.py", item["execution_evidence"]["changed_targets"])
        user_text = item["blocks"][0]["text"]
        self.assertLessEqual(len(user_text), MAX_BLOCK_TEXT)
        self.assertTrue(user_text.startswith("开头提问"))
        self.assertTrue(user_text.endswith("结尾真实需求"))
        self.assertTrue(any(str(w).startswith("block_text_omitted") for w in item["warnings"]))

    def test_noise_targets_filtered_before_summary_cap_and_subagent_matched_by_timestamp(self):
        noise_paths = [f"/tmp/cache-{i}.png" for i in range(MAX_SUMMARY_ITEMS + 5)]
        real_paths = ["/repo/src/real.py"]
        parent_doc = build_session_document(
            source="antigravity",
            locator="parent.jsonl",
            records=[
                {"timestamp": "2026-08-08T01:00:00Z", "type": "session_meta", "payload": {"id": "p-1"}},
                {"timestamp": "2026-08-08T01:00:01Z", "type": "turn_context", "payload": {"turn_id": "turn-1"}},
                {"timestamp": "2026-08-08T01:00:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "第一轮"}},
                {"timestamp": "2026-08-08T01:00:05Z", "type": "response_item", "payload": {"type": "function_call", "name": "write", "call_id": "w-1", "arguments": json.dumps({"changed_files": noise_paths + real_paths})}},
                {"timestamp": "2026-08-08T01:00:06Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "w-1", "output": '{"exit_code":0}'}},
                {"timestamp": "2026-08-08T01:05:00Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final", "content": [{"type": "output_text", "text": "第一轮完成"}]}},
                {"timestamp": "2026-08-08T02:00:00Z", "type": "turn_context", "payload": {"turn_id": "turn-2"}},
                {"timestamp": "2026-08-08T02:00:01Z", "type": "event_msg", "payload": {"type": "user_message", "message": "第二轮"}},
                {"timestamp": "2026-08-08T02:05:00Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final", "content": [{"type": "output_text", "text": "第二轮完成"}]}},
            ],
        )
        child_doc = build_session_document(
            source="antigravity",
            locator="child.jsonl",
            records=[
                {"timestamp": "2026-08-08T01:01:00Z", "type": "session_meta", "payload": {"id": "child-1", "parent_thread_id": "p-1"}},
                {"timestamp": "2026-08-08T01:01:01Z", "type": "turn_context", "payload": {"turn_id": "child-turn"}},
                {"timestamp": "2026-08-08T01:01:02Z", "type": "event_msg", "payload": {"type": "user_message", "message": "子代理调研"}},
                {"timestamp": "2026-08-08T01:02:00Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final", "content": [{"type": "output_text", "text": "调研结论"}]}},
            ],
        )
        res = normalize_sessions([parent_doc, child_doc], _window("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z"), SourceProfile("antigravity", "test"))
        by_turn = {item["native_unit"]["id"]: item for item in res.slices}
        self.assertEqual(["/repo/src/real.py"], by_turn["turn-1"]["execution_evidence"]["changed_targets"])
        self.assertEqual(1, len(by_turn["turn-1"]["delegations"]))
        self.assertEqual([], by_turn["turn-2"]["delegations"])

    def test_codex_streaming_slim_preserves_evidence_hash_exit_code_and_tail_failure(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            big_stdout = "Chunk ID: 1\nProcess exited with code 1\nOutput:\n" + ("noise line\n" * 4000) + "AssertionError: real tail error"
            big_image = "data:image/png;base64," + ("A" * 100_000)
            _write_jsonl(
                root / "sessions" / "2026" / "08" / "08" / "rollout-2026-08-08T01-00-00-slim.jsonl",
                [
                    {"timestamp": "2026-08-08T01:00:00Z", "type": "session_meta", "payload": {"id": "t-slim", "session_id": "s-slim"}},
                    {"timestamp": "2026-08-08T01:00:01Z", "type": "compacted", "payload": {"blob": "X" * 200_000}},
                    {"timestamp": "2026-08-08T01:00:02Z", "type": "turn_context", "payload": {"turn_id": "turn-slim"}},
                    {
                        "timestamp": "2026-08-08T01:00:03Z", "type": "response_item",
                        "payload": {"type": "message", "role": "user", "content": [{"type": "input_image", "image_url": big_image}, {"type": "input_text", "text": "查一下失败原因"}]},
                    },
                    {"timestamp": "2026-08-08T01:00:04Z", "type": "response_item", "payload": {"type": "function_call", "call_id": "c-big", "name": "exec_command", "arguments": json.dumps({"cmd": "pytest -q"})}},
                    {"timestamp": "2026-08-08T01:00:05Z", "type": "response_item", "payload": {"type": "function_call_output", "call_id": "c-big", "output": big_stdout}},
                    {"timestamp": "2026-08-08T01:00:06Z", "type": "response_item", "payload": {"type": "message", "role": "assistant", "phase": "final", "content": [{"type": "output_text", "text": "定位到断言失败"}]}},
                ],
            )
            res = CodexAdapter(root).scan(SourceScanRequest(_window("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z")))
            self.assertEqual("complete", res.status, res.warnings)
            item = _as_dict(res.slices[0])
            self.assertEqual("查一下失败原因", item["blocks"][0]["text"])
            self.assertEqual(["pytest -q: failed"], item["execution_evidence"]["verifications"])
            self.assertTrue(any("AssertionError: real tail error" in f for f in item["execution_evidence"]["failures"]))
            # Evidence readback against untouched raw file on disk still verifies SHA-256!
            ev_ref = item["source_meta"]["evidence_records"][-1]["ref"]
            page = read_evidence(item, ev_ref, root)
            self.assertTrue(page["source_verified"])


class ClaudeHardeningTest(unittest.TestCase):
    def test_delegation_list_content_agent_id_no_hijack_and_user_text_rules(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _write_jsonl(
                root / "projects" / "-proj" / "session.jsonl",
                [
                    {
                        "type": "user", "sessionId": "s-1", "uuid": "u-1", "timestamp": "2026-08-08T01:00:00Z",
                        "message": {"role": "user", "content": [
                            {"type": "text", "text": "<system-reminder>hook</system-reminder>"},
                            {"type": "text", "text": "为什么 isCompactSummary 和 compact_boundary 会影响切轮"},
                        ]},
                    },
                    {
                        "type": "assistant", "sessionId": "s-1", "uuid": "a-1", "parentUuid": "u-1", "timestamp": "2026-08-08T01:00:01Z",
                        "message": {"role": "assistant", "content": [
                            {"type": "tool_use", "id": "t-del-1", "name": "Agent", "input": {"subagent_type": "Explore", "prompt": "查代码"}},
                            {"type": "tool_use", "id": "t-del-2", "name": "Agent", "input": {"subagent_type": "Explore", "prompt": "未返回的子代理"}},
                            {"type": "tool_use", "id": "t-read", "name": "Read", "input": {"file_path": "README.md"}},
                        ], "stop_reason": "tool_use"},
                    },
                    {
                        "type": "user", "sessionId": "s-1", "uuid": "r-1", "parentUuid": "a-1", "timestamp": "2026-08-08T01:00:02Z",
                        "toolUseResult": {"agentId": "sub-99"},
                        "message": {"role": "user", "content": [
                            {"type": "tool_result", "tool_use_id": "t-del-1", "content": [{"type": "text", "text": "第一段结果"}, {"type": "text", "text": "第二段结果"}]},
                            {"type": "tool_result", "tool_use_id": "t-read", "content": "unrelated readme content"},
                        ]},
                    },
                    {
                        "type": "assistant", "sessionId": "s-1", "uuid": "a-text", "parentUuid": "r-1", "timestamp": "2026-08-08T01:00:03Z",
                        "message": {"role": "assistant", "content": [{"type": "text", "text": "流式输出文本"}], "stop_reason": None},
                    },
                    {
                        "type": "assistant", "sessionId": "s-1", "uuid": "a-end", "parentUuid": "a-text", "timestamp": "2026-08-08T01:00:04Z",
                        "message": {"role": "assistant", "content": [], "stop_reason": "end_turn"},
                    },
                    # Second turn aborted via textual [Request interrupted by user]
                    {
                        "type": "user", "sessionId": "s-1", "uuid": "u-2", "parentUuid": "a-end", "timestamp": "2026-08-08T01:01:00Z",
                        "message": {"role": "user", "content": "跑一个会被取消的查询"},
                    },
                    {
                        "type": "user", "sessionId": "s-1", "uuid": "cancel-2", "parentUuid": "u-2", "timestamp": "2026-08-08T01:01:01Z",
                        "message": {"role": "user", "content": "[Request interrupted by user]"},
                    },
                ],
            )
            res = ClaudeAdapter(root).scan(SourceScanRequest(_window("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z")))
            self.assertEqual("complete", res.status, res.warnings)
            self.assertEqual(0, len(res.omissions))
            item, stopped = map(_as_dict, res.slices)
            self.assertEqual(["跑一个会被取消的查询"], [b["text"] for b in stopped["blocks"]])
            self.assertEqual(["interrupted_without_result"], stopped["quality_flags"])
            self.assertEqual("incomplete", stopped["turn_completion"])
            self.assertEqual("complete", item["content_completeness"])
            self.assertEqual("为什么 isCompactSummary 和 compact_boundary 会影响切轮", item["blocks"][0]["text"])
            self.assertEqual("流式输出文本", item["blocks"][1]["text"])
            self.assertIn("injected_section:system-reminder", item["omissions"])
            self.assertEqual(["-proj/session.jsonl"], item["source_meta"]["files"])
            by_task = {d["task"]: d for d in item["delegations"]}
            self.assertEqual("sub-99", by_task["查代码"]["agent_id"])
            self.assertEqual("第一段结果\n第二段结果", by_task["查代码"]["result"])
            # Must NOT hijack unrelated Read tool_result for the pending second delegation.
            self.assertIsNone(by_task["未返回的子代理"]["result"])
            self.assertEqual("partial", by_task["未返回的子代理"]["status"])

    def test_mid_turn_broken_parent_recovers_reply_and_incremental_skip_skips_old_files_and_sidechains(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _write_jsonl(
                root / "projects" / "-proj" / "day1.jsonl",
                [
                    {"type": "user", "sessionId": "s-day1", "uuid": "u-d1", "timestamp": "2026-08-08T01:00:00Z", "message": {"role": "user", "content": "第一天"}},
                    {"type": "assistant", "sessionId": "s-day1", "uuid": "a-d1", "parentUuid": "missing-uuid", "timestamp": "2026-08-08T01:00:05Z", "message": {"role": "assistant", "content": "断链后的最终答复", "stop_reason": "end_turn"}},
                ],
            )
            _write_jsonl(
                root / "projects" / "-proj" / "day2.jsonl",
                [
                    {"type": "user", "sessionId": "s-day2", "uuid": "u-d2", "timestamp": "2026-08-09T01:00:00Z", "message": {"role": "user", "content": "第二天" + ("x" * (MAX_BLOCK_TEXT + 500))}},
                    {"type": "assistant", "sessionId": "s-day2", "uuid": "a-d2", "parentUuid": "u-d2", "timestamp": "2026-08-09T01:00:05Z", "message": {"role": "assistant", "content": "第二天答复", "stop_reason": "end_turn"}},
                ],
            )
            _write_jsonl(
                root / "projects" / "-proj" / "subagents" / "agent-unused.jsonl",
                [
                    {"type": "user", "sessionId": "side-1", "uuid": "su-1", "timestamp": "2026-08-08T01:00:02Z", "message": {"role": "user", "content": "未引用的子代理"}},
                ],
            )
            adapter = ClaudeAdapter(root)
            r1 = adapter.scan(SourceScanRequest(_window("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z")))
            self.assertEqual(1, len(r1.slices))
            s1 = _as_dict(r1.slices[0])
            self.assertEqual("partial", s1["content_completeness"])
            self.assertIn("断链后的最终答复", [b["text"] for b in s1["blocks"]])
            # Unused sidechain was never read!
            self.assertEqual(2, r1.stats["files_read"])
            self.assertEqual(1, r1.stats["files_skipped"])

            # Day 2 scan with Day 1 checkpoint skips unchanged day1.jsonl AND unused sidechain!
            r2 = adapter.scan(SourceScanRequest(_window("2026-08-09T00:00:00Z", "2026-08-10T00:00:00Z"), checkpoint=r1.checkpoint))
            self.assertEqual(1, r2.stats["files_read"])
            self.assertEqual(2, r2.stats["files_skipped"])
            self.assertEqual(1, len(r2.slices))
            s2 = _as_dict(r2.slices[0])
            self.assertEqual("complete", s2["content_completeness"])
            self.assertLessEqual(len(s2["blocks"][0]["text"]), MAX_BLOCK_TEXT)

    def test_trailing_noise_in_next_day_does_not_emit_out_of_window_turn(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _write_jsonl(
                root / "projects" / "-proj" / "midnight-noise.jsonl",
                [
                    {"type": "user", "sessionId": "s-noise", "uuid": "u-prev", "timestamp": "2026-08-08T23:50:00Z", "message": {"role": "user", "content": "前一天提问"}},
                    {"type": "assistant", "sessionId": "s-noise", "uuid": "a-prev", "parentUuid": "u-prev", "timestamp": "2026-08-08T23:55:00Z", "message": {"role": "assistant", "content": "前一天答复", "stop_reason": "end_turn"}},
                    {"type": "file-history-snapshot", "sessionId": "s-noise", "uuid": "snap-next", "parentUuid": "a-prev", "timestamp": "2026-08-09T00:05:00Z", "snapshot": {}},
                ],
            )
            res = ClaudeAdapter(root).scan(SourceScanRequest(_window("2026-08-09T00:00:00Z", "2026-08-10T00:00:00Z")))
            self.assertEqual("complete", res.status, res.warnings)
            self.assertEqual(0, len(res.slices))


    def test_resume_placeholder_is_not_the_answer_the_outcome_or_the_end(self):
        def scan(model):
            with tempfile.TemporaryDirectory() as temporary:
                root = Path(temporary)
                _write_jsonl(
                    root / "projects" / "-proj" / "resumed.jsonl",
                    [
                        {"type": "user", "sessionId": "s-r", "uuid": "u-1", "timestamp": "2026-08-08T01:00:00Z", "message": {"role": "user", "content": "重建并核对"}},
                        {"type": "assistant", "sessionId": "s-r", "uuid": "a-1", "parentUuid": "u-1", "timestamp": "2026-08-08T01:00:05Z", "message": {"role": "assistant", "model": "claude", "content": [{"type": "text", "text": "正在后台重建"}], "stop_reason": "tool_use"}},
                        {"type": "assistant", "sessionId": "s-r", "uuid": "a-2", "parentUuid": "a-1", "timestamp": "2026-08-08T11:00:00Z", "message": {"role": "assistant", "model": model, "content": [{"type": "text", "text": "No response requested."}], "stop_reason": "stop_sequence"}},
                    ],
                )
                res = ClaudeAdapter(root).scan(SourceScanRequest(_window("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z")))
                [item] = map(_as_dict, res.slices)
                return item["blocks"][-1]["text"], item["turn_completion"], item["ended_at"]

        self.assertEqual(("正在后台重建", "incomplete", "2026-08-08T01:00:05.000Z"), scan("<synthetic>"))
        # The same words from the model itself are an answer.
        self.assertEqual("No response requested.", scan("claude")[0])


class OtherAdaptersHardeningTest(unittest.TestCase):
    def test_deepseek_format_drift_abort_omission_and_write_changed_targets(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "session-ds-1" / "session.jsonl.zstd"
            path.parent.mkdir(parents=True, exist_ok=True)
            records = [
                {"type": "session", "time": 1786150800000, "id": "ds-1", "cwd": "/repo/ds"},
                {"type": "turn/start", "time": 1786150801000, "data": {"turn": 1}},
                {"type": "user/message", "time": 1786150802000, "data": {"turn": 1, "content": "修改文件"}},
                {"type": "future/event", "time": 1786150803000, "data": {"turn": 1}},
                {"type": "tool/call", "time": 1786150804000, "data": {"turn": 1, "callId": "c-1", "message": {"id": "c-1", "name": "write_file", "arguments": {"file_path": "src/main.py"}}}},
                {"type": "tool/result", "time": 1786150805000, "data": {"turn": 1, "callId": "c-1", "message": {"content": [{"isError": False, "content": [{"type": "text", "text": "ok"}]}]}}},
                {"type": "assistant/message", "time": 1786150806000, "data": {"turn": 1, "message": {"content": [{"type": "text", "text": "已完成"}]}}},
                {"type": "turn/end", "time": 1786150807000, "data": {"turn": 1, "reason": {"kind": "completed"}}},
                {"type": "turn/start", "time": 1786150860000, "data": {"turn": 2}},
                {"type": "user/message", "time": 1786150861000, "data": {"turn": 2, "content": "取消这轮"}},
                {"type": "turn/end", "time": 1786150862000, "data": {"turn": 2, "reason": {"kind": "cancelled"}}},
            ]
            body = "".join(json.dumps(r, ensure_ascii=False, separators=(",", ":")) + "\n" for r in records).encode("utf-8")
            subprocess.run(["zstd", "-q", "-o", str(path), "-f", "-"], input=body, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)

            res = DeepseekAdapter(root).scan(SourceScanRequest(_window("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z")))
            self.assertEqual("partial", res.status)
            self.assertTrue(any("format_drift" in str(w) and "future/event" in str(w) for w in res.warnings))
            self.assertEqual(0, len(res.omissions))
            self.assertEqual(2, len(res.slices))
            self.assertEqual(["取消这轮"], [b["text"] for b in _as_dict(res.slices[1])["blocks"]])
            self.assertEqual(["src/main.py"], _as_dict(res.slices[0])["execution_evidence"]["changed_targets"])

    def test_pi_keeps_and_marks_the_turns_a_tree_jump_left_behind(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            _write_jsonl(
                root / "--proj--" / "branch.jsonl",
                [
                    {"type": "session", "version": 3, "id": "pi-b", "timestamp": "2026-08-31T01:00:00Z", "cwd": "/repo/pi"},
                    {"type": "message", "id": "u-1", "parentId": None, "timestamp": "2026-08-31T01:00:01Z", "message": {"role": "user", "content": "第一轮"}},
                    {"type": "message", "id": "a-1", "parentId": "u-1", "timestamp": "2026-08-31T01:00:02Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "答复一"}], "stopReason": "stop"}},
                    # Work done before the person jumped back to a-1
                    {"type": "message", "id": "u-left", "parentId": "a-1", "timestamp": "2026-08-31T01:01:00Z", "message": {"role": "user", "content": "跳回前的提问"}},
                    {"type": "message", "id": "a-left", "parentId": "u-left", "timestamp": "2026-08-31T01:01:01Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "跳回前的答复"}], "stopReason": "stop"}},
                    # Where they went on from a-1
                    {"type": "message", "id": "u-on", "parentId": "a-1", "timestamp": "2026-08-31T01:02:00Z", "message": {"role": "user", "content": "跳回后的提问"}},
                    {"type": "message", "id": "a-on", "parentId": "u-on", "timestamp": "2026-08-31T01:02:01Z", "message": {"role": "assistant", "content": [{"type": "text", "text": "跳回后的答复"}], "stopReason": "stop"}},
                ],
            )
            res = PiAdapter(root).scan(SourceScanRequest(_window("2026-08-31T00:00:00Z", "2026-09-01T00:00:00Z")))
            self.assertEqual(
                [
                    (["第一轮", "答复一"], []),
                    (["跳回前的提问", "跳回前的答复"], ["branch_left"]),
                    (["跳回后的提问", "跳回后的答复"], []),
                ],
                [
                    ([b["text"] for b in item["blocks"]], item["quality_flags"])
                    for item in map(_as_dict, res.slices)
                ],
            )

    def test_antigravity_strips_t3_wrappers_handles_literal_tag_and_stdout_exit_line(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            path = root / "brain" / "ag-1" / ".system_generated" / "logs" / "transcript_full.jsonl"
            _write_jsonl(
                path,
                [
                    {
                        "step_index": 0,
                        "source": "USER_EXPLICIT",
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-11-20T01:00:00Z",
                        "content": (
                            "<USER_REQUEST>\n"
                            "<t3_code_instructions>rules</t3_code_instructions>\n"
                            "<user_request>检查字面量 </USER_REQUEST> 标签解析</user_request>\n"
                            "<runtime_info>env</runtime_info>\n"
                            "</USER_REQUEST>"
                        ),
                    },
                    {
                        "step_index": 1,
                        "source": "MODEL",
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-11-20T01:00:05Z",
                        "content": "已跑完校验命令",
                        "tool_calls": [{"name": "run_command", "args": {"CommandLine": "pytest -q"}}],
                    },
                    {
                        "step_index": 2,
                        "source": "MODEL",
                        "type": "GENERIC",
                        "status": "DONE",
                        "created_at": "2026-11-20T01:00:06Z",
                        "content": "Command exited with code 0.\n\nCommand output:\nCommand exited with code 1.\nall tests passed",
                    },
                ],
            )
            res = AntigravityAdapter(root).scan(SourceScanRequest(_window("2026-11-20T00:00:00Z", "2026-11-21T00:00:00Z")))
            self.assertEqual("complete", res.status, res.warnings)
            self.assertEqual(1, len(res.slices))
            item = _as_dict(res.slices[0])
            self.assertEqual("complete", item["content_completeness"])
            self.assertEqual("检查字面量 </USER_REQUEST> 标签解析", item["blocks"][0]["text"])
            self.assertEqual(["pytest -q: passed"], item["execution_evidence"]["verifications"])
            self.assertEqual([], item["execution_evidence"]["failures"])


class EvidenceProjectsStorePackHardeningTest(unittest.TestCase):
    def test_codex_evidence_falls_back_to_archived_sessions(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            record = json.dumps({"type": "event_msg", "payload": {"type": "test"}}, separators=(",", ":")).encode("utf-8") + b"\n"
            import hashlib
            digest = hashlib.sha256(record).hexdigest()
            archived = root / "archived_sessions" / "rollout-old.jsonl"
            archived.parent.mkdir(parents=True, exist_ok=True)
            archived.write_bytes(record)
            slice_item = {
                "slice_id": "SLC-test",
                "source": "codex",
                "source_meta": {"evidence_records": [{
                    "ref": "codex://t/turn/u/event/e",
                    "locator": "sessions/2026/08/08/rollout-old.jsonl",
                    "offset": 0,
                    "length": len(record),
                    "sha256": digest,
                }]},
            }
            out = read_evidence(slice_item, "codex://t/turn/u/event/e", root)
            self.assertTrue(out["source_verified"])
            self.assertEqual("event_msg", json.loads(out["text"])["type"])

    def test_project_map_resolves_subdirectory_inside_worktree(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            repo = base / "repos" / "my-proj"
            worktree_root = base / "worktrees"
            subdir = worktree_root / "wt-1" / "my-proj" / "packages" / "api"
            repo.mkdir(parents=True)
            subdir.mkdir(parents=True)
            pmap = ProjectMap.from_dict({
                "schema_version": 1,
                "worktree_roots": [str(worktree_root)],
                "projects": [{"key": "my-proj", "title": "My Proj", "roots": [str(repo)]}],
            })
            res = pmap.resolve(str(subdir))
            self.assertEqual("my-proj", res.project_key)
            self.assertEqual("project", res.kind)

    def test_store_fts_excludes_injected_indexes_delegations_preserves_pruned_days_and_scoped_validate(self):
        with tempfile.TemporaryDirectory() as temporary:
            active_root = Path(temporary) / "sessions"
            store = SessionsStore(active_root, create=True)
            window = _window("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z")
            item = make_slice(
                native_id="turn-fts",
                blocks=[
                    {"kind": "message", "author_role": "self", "origin": "system_injected", "at": "2026-08-08T00:00:00Z", "text": "注入关键字SecretNoiseToken", "context": False, "source_refs": ["codex:1"]},
                    {"kind": "message", "author_role": "self", "origin": "user", "at": "2026-08-08T00:00:01Z", "text": "真实提问VisiblePrompt", "context": False, "source_refs": ["codex:2"]},
                ],
                delegations=[{
                    "agent_id": "sub-1", "agent_path": "Explore", "thread_id": "t-sub", "child_thread_id": "t-sub",
                    "turn_id": "u-sub", "task": "子代理调研任务DelegationQueryKey", "result": "子代理结论DelegationResultKey",
                    "status": "complete", "source_refs": ["codex:sub"],
                }],
            ).finalize()
            old_item = make_slice(
                conversation="old-conv", native_id="turn-old", text="历史旧记录",
                at="2026-07-01T00:00:00Z", ended="2026-07-01T00:01:00Z",
            ).finalize()
            store.commit_scan("SCN-old", [AdapterResult("codex", slices=[old_item])], _window("2026-07-01T00:00:00Z", "2026-07-02T00:00:00Z"))
            store.commit_scan("SCN-new", [AdapterResult("codex", slices=[item])], window)

            # Injected text excluded; user text & delegation task/result searchable.
            self.assertEqual([], store.list_slices({"query": "SecretNoiseToken"}))
            self.assertEqual([item.slice_id], [r["slice_id"] for r in store.list_slices({"query": "VisiblePrompt"})])
            self.assertEqual([item.slice_id], [r["slice_id"] for r in store.list_slices({"query": "DelegationQueryKey"})])
            self.assertEqual([item.slice_id], [r["slice_id"] for r in store.list_slices({"query": "DelegationResultKey"})])

            # Re-committing unchanged revision does not rewrite fts_rowid.
            conn = sqlite3.connect(active_root / "index.sqlite3")
            before_rowid = conn.execute("SELECT fts_rowid FROM slices_current WHERE slice_id = ?", (item.slice_id,)).fetchone()[0]
            conn.close()
            store.commit_scan("SCN-repeat", [AdapterResult("codex", slices=[item])], window)
            conn = sqlite3.connect(active_root / "index.sqlite3")
            after_rowid = conn.execute("SELECT fts_rowid FROM slices_current WHERE slice_id = ?", (item.slice_id,)).fetchone()[0]
            conn.close()
            self.assertEqual(before_rowid, after_rowid)

            # Prune old slice -> tombstone must survive rebuild!
            store.prune(slices_before_ms=int(datetime(2026, 8, 1, tzinfo=timezone.utc).timestamp() * 1000), dry_run=False)
            self.assertEqual(1, len(store.pruned_overlap()))

            class _KeepAdapter:
                def __init__(self, name, slices=()):
                    self.name = name
                    self.adapter_version = "1"
                    self._slices = slices
                def scan(self, _req):
                    return AdapterResult(source=self.name, slices=self._slices)

            adapters = {s: _KeepAdapter(s) for s in ("codex", "claude", "smartwork", "deepseek", "pi", "antigravity")}
            adapters["codex"] = _KeepAdapter("codex", [item])
            rebuilt = SessionsService(adapters, store).rebuild(window, sources=list(adapters), apply=True)
            self.assertTrue(rebuilt["rebuild"]["applied"])
            self.assertEqual(1, len(store.pruned_overlap()))
            self.assertEqual([], store.validate())
            self.assertEqual([], store.validate(rebuilt["scan_ids"][0]))

    def test_pack_keeps_short_prompt_accounts_unreadable_and_prefers_project_workspace(self):
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            proj_dir = base / "my-proj"
            proj_dir.mkdir()
            pmap = ProjectMap.from_dict({
                "schema_version": 1,
                "projects": [{"key": "my-proj", "title": "My Proj", "roots": [str(proj_dir)]}],
            })
            store = SessionsStore(base / "sessions", create=True)
            window = _window("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z")
            log = "\n".join(f'  File "/app/m_{i}.py", line {i}' for i in range(40))
            slices = []
            for idx in range(6):
                slices.append(make_slice(
                    conversation=f"t-short-{idx}",
                    native_id=f"turn-{idx}",
                    workspace="/tmp",
                    text="继续\n\n" + log,
                    at=f"2026-08-08T0{idx}:00:00Z",
                    ended=f"2026-08-08T0{idx}:01:00Z",
                ).finalize())
            # Add a second turn in t-short-0 inside the real project directory.
            slices.append(make_slice(
                conversation="t-short-0",
                native_id="turn-0b",
                workspace=str(proj_dir),
                text="改完主逻辑了",
                at="2026-08-08T00:05:00Z",
                ended="2026-08-08T00:06:00Z",
            ).finalize())
            # Add a completely unreadable cluster.
            slices.append(make_slice(
                conversation="t-empty",
                native_id="turn-empty",
                blocks=[],
                at="2026-08-08T07:00:00Z",
                ended="2026-08-08T07:01:00Z",
            ).finalize())
            store.commit_scan("SCN-pack-hard", [AdapterResult("codex", slices=slices)], window)

            index = build_activity_index(store, window, project_map=pmap)
            self.assertEqual(1, index["suppressed_activities"]["no_quotable_text"])
            by_conv = {row["opening"]: row for row in index["activities"]}
            self.assertIn("继续", by_conv)
            proj_rows = [row for row in index["activities"] if row["project_key"] == "my-proj"]
            self.assertEqual(1, len(proj_rows))

            pack = build_analysis_pack(store, window, project_map=pmap, max_bytes=320_000)
            act0 = next(a for a in pack["activities"] if a["conversation"]["id"] == "t-short-0")
            self.assertEqual("my-proj", act0["project_key"])
            self.assertEqual("继续", act0["content"][0]["text"])


if __name__ == "__main__":
    unittest.main()
