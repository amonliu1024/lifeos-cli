import json
import tempfile
import threading
import unittest
from argparse import Namespace
from pathlib import Path
from unittest import mock

from lifeos_sessions.cli import command_rebuild
from lifeos_sessions.core import (
    AdapterResult,
    SessionError,
    SessionsService,
    TimeWindow,
    TurnOmission,
)
from lifeos_sessions.responses import SourceProfile, build_session_document, normalize_sessions
from lifeos_sessions.semantics import build_execution_evidence, has_substantive_result
from lifeos_sessions.store import SessionsStore


WINDOW = TimeWindow.from_values("2026-08-08T00:00:00Z", "2026-08-09T00:00:00Z")


def _record(turn_id, kind, seconds, **payload):
    payload.setdefault("type", kind)
    payload.setdefault("turn_id", turn_id)
    return {
        "timestamp": f"2026-08-08T00:00:{seconds:02d}Z",
        "type": kind,
        "payload": payload,
    }


def _normalize(turn_id, records):
    document = build_session_document(
        source="codex",
        locator=f"fixture-{turn_id}",
        records=[
            _record(turn_id, "session_meta", 0, id="conversation-1"),
            *records,
        ],
    )
    return normalize_sessions([document], WINDOW, SourceProfile("codex", "7"))


class AbortSemanticsTest(unittest.TestCase):
    def test_final_unknown_and_explicit_abort_matrix(self):
        final = _normalize(
            "final",
            [
                _record("final", "user_message", 1, text="完成"),
                _record("final", "assistant_message", 2, text="已完成", phase="final"),
            ],
        )
        self.assertEqual(["completed"], [item["turn_completion"] for item in final.slices])
        self.assertEqual((), final.omissions)

        unknown = _normalize(
            "unknown",
            [
                _record("unknown", "user_message", 1, text="继续"),
                _record("unknown", "future_payload", 2, value="near miss"),
            ],
        )
        self.assertEqual(["incomplete"], [item["turn_completion"] for item in unknown.slices])
        self.assertIn("format_drift types=future_payload:1", unknown.warnings)

        exact_noise = _normalize(
            "exact-noise",
            [
                _record("exact-noise", "user_message", 1, text="继续"),
                _record("exact-noise", "inter_agent_communication_metadata", 2, opaque="bridge"),
            ],
        )
        self.assertFalse(any("format_drift" in warning for warning in exact_noise.warnings))
        near_miss = _normalize(
            "near-miss",
            [
                _record("near-miss", "user_message", 1, text="继续"),
                _record("near-miss", "inter_agent_communication_metadata_v2", 2),
            ],
        )
        self.assertIn("format_drift types=inter_agent_communication_metadata_v2:1", near_miss.warnings)
        user_text = _normalize(
            "user-text",
            [_record("user-text", "user_message", 1, text="inter_agent_communication_metadata")],
        )
        self.assertFalse(any("format_drift" in warning for warning in user_text.warnings))

        for label, tool in (
            ("user", None),
            ("partial", "prose"),
            ("read", {"arguments": {"cmd": "cat file && sed -n 1p file"}}),
        ):
            records = [_record(label, "user_message", 1, text="停止")]
            if tool == "prose":
                records.append(_record(label, "assistant_message", 2, text="半截说明"))
            elif tool:
                records.append(_record(label, "exec_command", 2, **tool))
            records.append(_record(label, "turn_aborted", 3, reason="用户取消"))
            # Nothing was done, but the person's request is still theirs.
            result = _normalize(label, records)
            self.assertEqual((), result.omissions, label)
            [item] = result.slices
            self.assertEqual("incomplete", item["turn_completion"], label)
            self.assertEqual(["interrupted_without_result"], item["quality_flags"], label)
            self.assertEqual(
                ["停止", *(["半截说明"] if tool == "prose" else [])],
                [block["text"] for block in item["blocks"]], label,
            )

        # A prompt a program sent is nobody's words, so an empty stop leaves
        # only a contentless record.
        relayed = _normalize(
            "relayed",
            [
                _record("relayed", "user_message", 1, text="Continue where you left off."),
                _record("relayed", "turn_aborted", 2, reason="用户取消"),
            ],
        )
        self.assertEqual((), relayed.slices)
        self.assertEqual(["explicit_abort_without_work"], [item["reason"] for item in relayed.omissions])

        mutation = _normalize(
            "mutation",
            [
                _record("mutation", "user_message", 1, text="写入"),
                _record("mutation", "exec_command_end", 2, exit_code=0, arguments={"cmd": "cat file && touch output"}),
                _record("mutation", "turn_aborted", 3),
            ],
        )
        self.assertEqual(["interrupted_with_result"], [item["turn_completion"] for item in mutation.slices])

        # Read-oriented command names do not make known mutating forms safe to
        # omit: an explicit abort after either command still preserves a slice.
        for label, command in (
            ("sed-in-place", "sed -i x file"),
            ("find-delete", "find . -delete"),
        ):
            result = _normalize(
                label,
                [
                    _record(label, "user_message", 1, text="继续处理"),
                    _record(label, "exec_command_end", 2, exit_code=0, arguments={"cmd": command}),
                    _record(label, "turn_aborted", 3),
                ],
            )
            self.assertEqual(["interrupted_with_result"], [item["turn_completion"] for item in result.slices], label)
            self.assertEqual((), result.omissions, label)

        # A wrapper that reports success does not prove its nested command
        # ran; unless that command is provably read-only, it counts as work.
        for label, command, completion in (
            ("wrapper-mutation", "ego-browser nodejs delete.js", "interrupted_with_result"),
            ("wrapper-read", "cat file && sed -n 1p file", "incomplete"),
        ):
            result = _normalize(
                label,
                [
                    _record(label, "user_message", 1, text="删掉测试数据"),
                    _record(label, "custom_tool_call", 2, name="exec", call_id=f"call-{label}",
                            input=f'await tools.exec_command({{cmd: "{command}"}});'),
                    _record(label, "custom_tool_call_output", 3, call_id=f"call-{label}",
                            output="Exit code: 0"),
                    _record(label, "turn_aborted", 4),
                ],
            )
            self.assertEqual([completion], [item["turn_completion"] for item in result.slices], label)
            self.assertEqual((), result.omissions, label)

        verification = _normalize(
            "verification",
            [
                _record("verification", "user_message", 1, text="检查"),
                _record("verification", "exec_command_end", 2, exit_code=0, arguments={"cmd": "pytest tests"}),
                _record("verification", "turn_aborted", 3),
            ],
        )
        self.assertEqual(["interrupted_with_result"], [item["turn_completion"] for item in verification.slices])
        self.assertTrue(verification.slices[0]["execution_evidence"]["verifications"])

        failure = _normalize(
            "failure",
            [
                _record("failure", "user_message", 1, text="排查"),
                _record("failure", "exec_command", 2, status="failed", error="pytest: 3 failed"),
                _record("failure", "turn_aborted", 3),
            ],
        )
        self.assertEqual(["interrupted_with_result"], [item["turn_completion"] for item in failure.slices])
        self.assertEqual(["pytest: 3 failed"], failure.slices[0]["execution_evidence"]["failures"])

        final_after_abort = _normalize(
            "final-after-abort",
            [
                _record("final-after-abort", "user_message", 1, text="完成"),
                _record("final-after-abort", "assistant_message", 2, text="最终结果", phase="final"),
                _record("final-after-abort", "turn_aborted", 3),
            ],
        )
        self.assertEqual(["completed"], [item["turn_completion"] for item in final_after_abort.slices])

        marker_text = _normalize(
            "marker-text",
            [_record("marker-text", "user_message", 1, text="用户说 turn_aborted 只是示例")],
        )
        self.assertEqual(["incomplete"], [item["turn_completion"] for item in marker_text.slices])
        self.assertEqual((), marker_text.omissions)

    def test_completed_delegation_is_substantive_and_only_read_only_compounds_are_empty(self):
        evidence = build_execution_evidence()
        self.assertTrue(
            has_substantive_result(
                evidence,
                completed_delegations=[{"status": "complete", "result": "核对完成"}],
            )
        )
        self.assertFalse(has_substantive_result(evidence, successful_commands=["cat a && sed -n 1p b: passed"]))
        self.assertTrue(has_substantive_result(evidence, successful_commands=["cat a && touch b: passed"]))
        self.assertFalse(has_substantive_result(evidence, unverified_commands=["cat a && sed -n 1p b: unknown"]))
        self.assertTrue(has_substantive_result(evidence, unverified_commands=["rm -rf build: unknown"]))


class _FakeAdapter:
    def __init__(self, source, status="complete"):
        self.name = source
        self.adapter_version = "fixture"
        self.status = status

    def scan(self, _request):
        return AdapterResult(
            source=self.name,
            status=self.status,
            error={"code": "fixture_failed"} if self.status == "failed" else None,
        )


class RebuildAndOmissionTest(unittest.TestCase):
    def test_rebuild_cleans_temporary_staging_dir_on_every_exit(self):
        for outcome in ("preview", "apply", "failed_scan", "init_error", "scan_error", "activation_error"):
            with self.subTest(outcome=outcome), tempfile.TemporaryDirectory() as temporary:
                parent = Path(temporary)
                active = SessionsStore(parent, create=True)
                adapter = _FakeAdapter("codex", "failed" if outcome == "failed_scan" else "complete")
                service = SessionsService({"codex": adapter}, active)
                if outcome == "init_error":
                    patch = mock.patch.object(SessionsStore, "ensure_initialized", side_effect=RuntimeError("init"))
                elif outcome == "scan_error":
                    patch = mock.patch.object(SessionsService, "scan", side_effect=RuntimeError("scan"))
                elif outcome == "activation_error":
                    patch = mock.patch.object(active, "replace_from_staging", side_effect=RuntimeError("activation"))
                else:
                    patch = mock.patch.object(adapter, "scan", wraps=adapter.scan)
                with patch:
                    if outcome.endswith("error"):
                        with self.assertRaises(RuntimeError):
                            service.rebuild(WINDOW, apply=True)
                    else:
                        result = service.rebuild(WINDOW, apply=outcome != "preview")
                        self.assertEqual(outcome == "apply", result["rebuild"]["applied"])
                self.assertEqual([], list(parent.glob(".evidence-rebuild-*")))
                self.assertEqual([], active.validate())

    def test_omission_is_idempotent_and_never_enters_fts(self):
        with tempfile.TemporaryDirectory() as temporary:
            store = SessionsStore(Path(temporary) / "sessions", create=True)
            omission = TurnOmission(
                source="codex",
                conversation={"id": "conversation-1"},
                native_unit={"kind": "turn", "id": "turn-1"},
                at="2026-08-08T00:00:01Z",
                source_ref="codex://conversation-1/turn/turn-1/event/abort",
                adapter={"name": "codex", "version": "7"},
            ).finalize()
            first = store.commit_scan(
                "SCN-omission-1",
                [AdapterResult("codex", omissions=[omission])],
                WINDOW,
            )
            self.assertEqual(1, len(store.list_omissions()))
            self.assertEqual([], store.list_slices({"query": "explicit_abort_without_work"}))
            second = store.commit_scan(
                "SCN-omission-2",
                [AdapterResult("codex", reused_omission_ids=[omission.omission_id])],
                WINDOW,
            )
            self.assertEqual(1, len(store.list_omissions()))
            self.assertEqual(1, second["sources"][0]["stats"]["reused_omissions"])
            self.assertEqual([], store.validate())

    def test_apply_requires_all_sources_and_failed_staging_keeps_active_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            active_root = Path(temporary)
            active = SessionsStore(active_root, create=True)
            before_ids = active.current_slice_identities()
            failed_adapters = {
                source: _FakeAdapter(source, "failed" if source == "claude" else "complete")
                for source in ("codex", "claude", "smartwork", "deepseek", "pi", "antigravity")
            }
            service = SessionsService(failed_adapters, active)
            result = service.rebuild(WINDOW, sources=list(failed_adapters), apply=True)
            self.assertFalse(result["rebuild"]["applied"])
            self.assertEqual(["claude"], result["rebuild"]["failed_sources"])
            self.assertEqual(before_ids, active.current_slice_identities())
            with self.assertRaises(SessionError):
                service.rebuild(WINDOW, sources=["codex"], apply=True)

    def test_successful_apply_replaces_session_tables_and_cli_rejects_failed_apply(self):
        with tempfile.TemporaryDirectory() as temporary:
            active_root = Path(temporary)
            active = SessionsStore(active_root, create=True)
            adapters = {source: _FakeAdapter(source) for source in ("codex", "claude", "smartwork", "deepseek", "pi", "antigravity")}
            result = SessionsService(adapters, active).rebuild(
                WINDOW, sources=list(adapters), apply=True
            )
            self.assertTrue(result["rebuild"]["applied"])
            self.assertFalse(result["rebuild"]["active_unchanged"])
            self.assertEqual([], active.validate())

            failing_service = mock.Mock()
            failing_service.rebuild.return_value = {
                "status": "partial",
                "sources": [{"source": "claude", "status": "failed"}],
                "rebuild": {
                    "apply_requested": True,
                    "applied": False,
                    "failed_sources": ["claude"],
                    "validation_errors": [],
                },
            }
            args = Namespace(
                from_value="2026-08-08T00:00:00Z",
                to_value="2026-08-09T00:00:00Z",
                source=["all"],
                include=[],
                apply=True,
                json=True,
                data_dir=Path(temporary) / "cli-runtime",
            )
            with mock.patch(
                "lifeos_sessions.cli._sources",
                return_value=["codex", "claude", "smartwork", "deepseek", "pi", "antigravity"],
            ), mock.patch("lifeos_sessions.cli._service", return_value=failing_service):
                with self.assertRaises(SystemExit) as raised:
                    command_rebuild(args)
            self.assertEqual(1, raised.exception.code)


if __name__ == "__main__":
    unittest.main()
