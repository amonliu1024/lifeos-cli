import json
import os
import stat
import subprocess
import sys
import tempfile
import threading
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import unittest
from datetime import datetime
from pathlib import Path

from lifeos_config.core import configure_dchat, default_payload, load_config
from lifeos_dchat.client import DChatClientError, DwsDChatAdapter
from lifeos_dchat.core import DChatService, TimeWindow
from lifeos_dchat.evidence import build_index, build_pack
from lifeos_dchat.store import DChatStore, DChatStoreError


REPO_DIR = Path(__file__).resolve().parents[1]
SCRIPT = REPO_DIR / "lifeos.py"


class FakeDChatClient:
    def __init__(self, chats, messages, threads=None):
        self.chats = chats
        self.messages = messages
        self.threads = threads or {}
        self.calls = []
        self.thread_calls = []
        self.failures = {}
        self.thread_failures = {}

    def list_chats(self):
        return self.chats

    def dump_messages(self, conversation_id, from_value, to_value, limit):
        self.calls.append((conversation_id, from_value, to_value, limit))
        if conversation_id in self.failures:
            raise DChatClientError(self.failures[conversation_id], "synthetic failure")
        start = datetime.fromisoformat(from_value)
        end = datetime.fromisoformat(to_value)
        selected = [
            item for item in self.messages.get(conversation_id, [])
            if start <= datetime.fromisoformat(item["timestamp"]) < end
        ]
        return selected[-limit:]

    def dump_thread_messages(self, conversation_id, from_value, to_value, limit):
        self.thread_calls.append((conversation_id, from_value, to_value, limit))
        if conversation_id in self.thread_failures:
            raise DChatClientError(self.thread_failures[conversation_id], "synthetic thread failure")
        start = datetime.fromisoformat(from_value)
        end = datetime.fromisoformat(to_value)
        result = []
        for thread in self.threads.get(conversation_id, []):
            selected = [
                item for item in thread.get("messages", [])
                if start <= datetime.fromisoformat(item["timestamp"]) < end
            ][-limit:]
            if selected:
                result.append({
                    "thread_vchannel_id": thread["thread_vchannel_id"],
                    "message_count": len(selected),
                    "messages": selected,
                })
        return result


def message(key, timestamp, text):
    return {"key": key, "timestamp": timestamp, "text": text, "attachment": {"kind": "metadata-only"}}


class DChatScopeTest(unittest.TestCase):
    def test_scope_reads_all_direct_types_and_only_manifest_project_groups(self):
        chats = [
            {"vchannel_id": "dm", "type": "p2p", "name": "项目小助手"},
            {"vchannel_id": "ext-dm", "type": "extp2p", "name": "Official-looking account"},
            {"vchannel_id": "project", "type": "channel", "name": "Silent project"},
            {"vchannel_id": "ops", "type": "channel", "name": "Busy ops"},
            {"vchannel_id": "other", "type": "channel", "name": "Other group"},
            {"vchannel_id": "bot", "type": "p2bot"},
        ]
        messages = {
            key: [message(f"{key}-1", "2026-08-24T08:00:00+00:00", "synthetic")]
            for key in ("dm", "ext-dm", "project", "ops", "other", "bot")
        }
        client = FakeDChatClient(chats, messages)
        result = DChatService(client, {"project"}, limit=10).scan(
            TimeWindow.from_values("2026-08-24", "2026-08-25")
        )

        self.assertEqual("complete", result["status"])
        self.assertEqual({"dm", "ext-dm", "project"}, {call[0] for call in client.calls})
        self.assertEqual(3, result["summary"]["collect_body"])
        self.assertEqual(2, result["summary"]["metadata_only"])
        self.assertEqual(1, result["summary"]["excluded"])
        project = next(row for row in result["conversations"] if row["conversation_id"] == "project")
        self.assertEqual(1, len(project["messages"]))
        ops = next(row for row in result["conversations"] if row["conversation_id"] == "ops")
        self.assertEqual([], ops["messages"])

    def test_inventory_latest_ts_skips_only_conversations_quiet_before_window(self):
        old_ms = int(datetime.fromisoformat("2026-08-23T23:59:59+08:00").timestamp() * 1000)
        chats = [
            {"vchannel_id": "old-dm", "type": "p2p", "latest_ts": old_ms},
            {"vchannel_id": "old-group", "type": "channel", "latest_ts": str(old_ms)},
            {"vchannel_id": "at-start", "type": "p2p", "latest_ts": "2026-08-24T00:00:00+08:00"},
            {"vchannel_id": "after-window", "type": "p2p", "latest_ts": "2026-08-25T08:00:00+08:00"},
            {"vchannel_id": "missing", "type": "p2p"},
            {"vchannel_id": "invalid", "type": "p2p", "latest_ts": "not-a-time"},
        ]
        client = FakeDChatClient(chats, {})

        result = DChatService(client, {"old-group"}, limit=10).scan(
            TimeWindow.from_values("2026-08-24", "2026-08-25")
        )

        self.assertEqual(
            {"at-start", "after-window", "missing", "invalid"},
            {call[0] for call in client.calls},
        )
        self.assertEqual(4, result["summary"]["body_queries"])
        self.assertEqual(2, result["summary"]["skipped_before_window"])
        self.assertEqual(6, result["summary"]["collect_body"])
        old_dm = next(row for row in result["conversations"] if row["conversation_id"] == "old-dm")
        self.assertEqual("complete", old_dm["status"])
        self.assertEqual([], old_dm["messages"])
        self.assertEqual("inventory_latest_ts", old_dm["windows"][0]["strategy"])
        self.assertFalse(old_dm["windows"][0]["queried"])

    def test_inventory_that_rules_out_every_conversation_is_reread_before_it_is_trusted(self):
        window = TimeWindow.from_values("2026-08-24", "2026-08-25")
        stale = [
            {"vchannel_id": "dm", "type": "p2p", "latest_ts": "2026-08-23T20:00:00+08:00"},
            {"vchannel_id": "ops", "type": "channel", "latest_ts": "2026-08-24T10:00:00+08:00"},
        ]
        fresh = [{**stale[0], "latest_ts": "2026-08-24T09:00:00+08:00"}, stale[1]]
        messages = {"dm": [message("dm-1", "2026-08-24T01:00:00+00:00", "synthetic")]}

        client = FakeDChatClient(stale, messages)
        with patch("lifeos_dchat.core.sleep", side_effect=lambda _: setattr(client, "chats", fresh)) as wait:
            recovered = DChatService(client, set()).scan(window)
        self.assertEqual(("complete", 1), (recovered["status"], recovered["summary"]["messages"]))
        self.assertEqual(1, wait.call_count)

        with patch("lifeos_dchat.core.sleep") as wait:
            unproven = DChatService(FakeDChatClient(stale, messages), set()).scan(window)
        self.assertEqual(2, wait.call_count)
        self.assertEqual("failed", unproven["status"])
        self.assertEqual(["all_conversations_skipped"], unproven["warnings"])
        self.assertEqual(1, unproven["summary"]["skipped_before_window"])

        with tempfile.TemporaryDirectory() as directory:
            store = DChatStore(directory)
            store.write_scan(recovered)
            before = store.load_conversations()
            failed = store.write_scan(unproven)
            self.assertEqual(before, store.load_conversations())
            self.assertEqual(["all_conversations_skipped"], store.read_scan(failed["scan_id"])["warnings"])

    def test_limit_recursively_splits_or_reports_truncation(self):
        chat = [{"vchannel_id": "dm", "type": "p2p"}]
        client = FakeDChatClient(chat, {
            "dm": [
                message("m1", "2026-08-24T01:00:00+00:00", "one"),
                message("m2", "2026-08-24T09:00:00+00:00", "two"),
            ]
        })
        result = DChatService(client, set(), limit=2).scan(
            TimeWindow.from_values("2026-08-24", "2026-08-25")
        )
        row = result["conversations"][0]
        self.assertEqual("complete", row["status"])
        self.assertEqual({"m1", "m2"}, {item["message_key"] for item in row["messages"]})
        self.assertGreater(len(client.calls), 1)

        crowded = FakeDChatClient(chat, {
            "dm": [
                message("same-1", "2026-08-24T08:00:00+00:00", "one"),
                message("same-2", "2026-08-24T08:00:00+00:00", "two"),
            ]
        })
        result = DChatService(crowded, set(), limit=2).scan(
            TimeWindow.from_values("2026-08-24T15:59:59+08:00", "2026-08-24T16:00:01+08:00")
        )
        self.assertEqual("partial", result["status"])
        self.assertIn("range_truncated", result["conversations"][0]["warnings"])

    def test_missing_message_time_reports_bounded_shape_diagnostics(self):
        class RawClient(FakeDChatClient):
            def dump_messages(self, conversation_id, from_value, to_value, limit):
                self.calls.append((conversation_id, from_value, to_value, limit))
                return [
                    {"key": f"missing-{index}", "createTime": "not-a-time", "text": "secret"}
                    for index in range(10)
                ]

        client = RawClient([{"vchannel_id": "dm", "type": "p2p"}], {})
        result = DChatService(client, set(), limit=20).scan(
            TimeWindow.from_values("2026-08-24", "2026-08-25")
        )

        row = result["conversations"][0]
        details = [item for item in row["warnings"] if "message_ref=" in item]
        self.assertEqual("partial", row["status"])
        self.assertEqual(8, len(details))
        self.assertTrue(all("timestamp_fields=createTime:str" in item for item in details))
        self.assertIn("message_time_missing:omitted=2", row["warnings"])
        self.assertNotIn("secret", " ".join(row["warnings"]))

    def test_created_ts_is_accepted_as_message_time(self):
        class RawClient(FakeDChatClient):
            def dump_messages(self, conversation_id, from_value, to_value, limit):
                self.calls.append((conversation_id, from_value, to_value, limit))
                return [{
                    "key": "created-ts",
                    "created_at": "not-an-iso-time",
                    "created_ts": 1787875200000,
                }]

        client = RawClient([{"vchannel_id": "dm", "type": "p2p"}], {})
        result = DChatService(client, set(), limit=20).scan(
            TimeWindow.from_values("2026-08-28", "2026-08-29")
        )

        row = result["conversations"][0]
        self.assertEqual("complete", row["status"])
        self.assertEqual([], row["warnings"])
        self.assertEqual("2026-08-28T00:00:00+00:00", row["messages"][0]["occurred_at"])

    def test_group_threads_merge_under_parent_and_skip_dms_and_quiet_groups(self):
        old_ms = int(datetime.fromisoformat("2026-08-23T23:59:59+08:00").timestamp() * 1000)
        chats = [
            {"vchannel_id": "dm", "type": "p2p"},
            {"vchannel_id": "ext-dm", "type": "extp2p"},
            {"vchannel_id": "project", "type": "channel"},
            {"vchannel_id": "ext-project", "type": "extchannel"},
            {"vchannel_id": "quiet-group", "type": "channel", "latest_ts": old_ms},
            {"vchannel_id": "ops", "type": "channel"},
        ]
        main_msgs = {
            "project": [message("shared-key", "2026-08-24T01:00:00+00:00", "main")],
        }
        threads = {
            "project": [{
                "thread_vchannel_id": "thread-1",
                "messages": [
                    {**message("shared-key", "2026-08-24T01:00:00+00:00", "dup"), "vchannel_id": "thread-1"},
                    {**message("reply-1", "2026-08-24T09:00:00+00:00", "cross-day reply"), "vchannel_id": "thread-1"},
                ],
            }],
            "ext-project": [{
                "thread_vchannel_id": "thread-2",
                "messages": [
                    {**message("reply-2", "2026-08-24T10:00:00+00:00", "ext reply"), "vchannel_id": "thread-2"},
                ],
            }],
        }
        client = FakeDChatClient(chats, main_msgs, threads=threads)
        result = DChatService(client, {"project", "ext-project", "quiet-group"}, limit=10).scan(
            TimeWindow.from_values("2026-08-24", "2026-08-25")
        )

        self.assertEqual("complete", result["status"])
        self.assertEqual({"project", "ext-project"}, {call[0] for call in client.thread_calls})
        project = next(row for row in result["conversations"] if row["conversation_id"] == "project")
        self.assertEqual(["shared-key", "reply-1"], [item["message_key"] for item in project["messages"]])
        self.assertEqual("main", project["messages"][0]["payload"]["text"])
        self.assertEqual("thread-1", project["messages"][1]["payload"]["vchannel_id"])
        self.assertTrue(any(w.get("strategy") == "threads" and w.get("threads") == 1 for w in project["windows"]))
        ext = next(row for row in result["conversations"] if row["conversation_id"] == "ext-project")
        self.assertEqual(["reply-2"], [item["message_key"] for item in ext["messages"]])
        self.assertEqual(3, result["summary"]["messages"])

    def test_thread_limit_recursively_splits_or_reports_truncation(self):
        chat = [{"vchannel_id": "project", "type": "channel"}]
        client = FakeDChatClient(chat, {}, threads={
            "project": [{
                "thread_vchannel_id": "thread-1",
                "messages": [
                    message("t1", "2026-08-24T01:00:00+00:00", "one"),
                    message("t2", "2026-08-24T09:00:00+00:00", "two"),
                ],
            }],
        })
        result = DChatService(client, {"project"}, limit=2).scan(
            TimeWindow.from_values("2026-08-24", "2026-08-25")
        )
        row = result["conversations"][0]
        self.assertEqual("complete", row["status"])
        self.assertEqual({"t1", "t2"}, {item["message_key"] for item in row["messages"]})
        self.assertGreater(len(client.thread_calls), 1)

        crowded = FakeDChatClient(chat, {}, threads={
            "project": [{
                "thread_vchannel_id": "thread-1",
                "messages": [
                    message("same-1", "2026-08-24T08:00:00+00:00", "one"),
                    message("same-2", "2026-08-24T08:00:00+00:00", "two"),
                ],
            }],
        })
        result = DChatService(crowded, {"project"}, limit=2).scan(
            TimeWindow.from_values("2026-08-24T15:59:59+08:00", "2026-08-24T16:00:01+08:00")
        )
        self.assertEqual("partial", result["status"])
        self.assertIn("threads_range_truncated", result["conversations"][0]["warnings"])

    def test_thread_failure_preserves_main_messages_as_partial(self):
        client = FakeDChatClient(
            [{"vchannel_id": "project", "type": "channel"}],
            {"project": [message("m1", "2026-08-24T08:00:00+00:00", "main kept")]},
        )
        client.thread_failures["project"] = "temporary_dependency_failure"
        result = DChatService(client, {"project"}, limit=10).scan(
            TimeWindow.from_values("2026-08-24", "2026-08-25")
        )
        row = result["conversations"][0]
        self.assertEqual("partial", result["status"])
        self.assertEqual("partial", row["status"])
        self.assertEqual(["m1"], [item["message_key"] for item in row["messages"]])
        self.assertIn("threads_temporary_dependency_failure", row["warnings"])


class DChatConcurrencyTest(unittest.TestCase):
    def test_bounded_concurrency_order_failures_and_live_progress(self):
        lock = threading.Lock()
        first_wave = threading.Event()
        heartbeat = threading.Event()
        released = {str(i): threading.Event() for i in range(5)}
        active = peak = 0
        events = []
        callback_threads = set()

        class BlockingClient(FakeDChatClient):
            def dump_messages(self, cid, start, end, limit):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                    if active == 3:
                        first_wave.set()
                try:
                    if not released[cid].wait(5):
                        raise RuntimeError("test did not release query")
                    if cid == "1":
                        raise DChatClientError("history_forbidden", "denied")
                    if cid == "2":
                        raise DChatClientError("temporary_dependency_failure", "temporary")
                    return super().dump_messages(cid, start, end, limit)
                finally:
                    with lock:
                        active -= 1

        def progress(event):
            callback_threads.add(threading.get_ident())
            events.append(event)
            if len(events) >= 2 and event["completed"] == 0:
                heartbeat.set()
            if event["completed"]:
                for ready in released.values():
                    ready.set()

        client = BlockingClient(
            [{"vchannel_id": str(i), "type": "p2p"} for i in range(5)],
            {str(i): [message(str(i), "2026-08-24T08:00:00+00:00", "value")] for i in range(5)},
        )
        with patch("lifeos_dchat.core.PROGRESS_INTERVAL_SECONDS", 0.01):
            with ThreadPoolExecutor(max_workers=1) as caller:
                task = caller.submit(DChatService(client, set()).scan,
                                     TimeWindow.from_values("2026-08-24", "2026-08-25"), progress=progress)
                try:
                    self.assertTrue(first_wave.wait(3), "three queries must overlap")
                    self.assertTrue(heartbeat.wait(3), "progress must update during blocked reads")
                    released["2"].set()
                    result = task.result(timeout=5)
                finally:
                    for ready in released.values():
                        ready.set()
        self.assertEqual(3, peak)
        self.assertEqual([str(i) for i in range(5)], [r["conversation_id"] for r in result["conversations"]])
        self.assertEqual(["complete", "failed", "partial", "complete", "complete"], [r["status"] for r in result["conversations"]])
        self.assertEqual("partial", result["status"])
        self.assertEqual(3, result["summary"]["messages"])
        self.assertEqual(5, result["summary"]["body_queries"])
        self.assertEqual(1, result["summary"]["failed"])
        self.assertEqual(1, result["summary"]["partial"])
        self.assertEqual(1, len(callback_threads))
        self.assertEqual(5, events[-1]["completed"])
        self.assertEqual(1, events[-1]["failed"])
        self.assertEqual(1, events[-1]["partial"])
        self.assertEqual([], events[-1]["running"])
        self.assertTrue(all(len(e["running"]) <= 3 for e in events))
        self.assertEqual(sorted(e["completed"] for e in events), [e["completed"] for e in events])

    def test_empty_scan_reports_completion_without_queries(self):
        events = []
        result = DChatService(FakeDChatClient([], {}), set()).scan(
            TimeWindow.from_values("2026-08-24", "2026-08-25"), progress=events.append)
        self.assertEqual("complete", result["status"])
        self.assertEqual(0, result["summary"]["body_queries"])
        self.assertEqual(0, events[-1]["total"])
        self.assertEqual(0, events[-1]["completed"])
        self.assertEqual([], events[-1]["running"])


class DChatStoreTest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary.name) / "lifeos"
        self.store = DChatStore(self.data_dir)
        self.window = TimeWindow.from_values("2026-08-24", "2026-08-25")

    def tearDown(self):
        self.temporary.cleanup()

    def scan(self, text):
        client = FakeDChatClient(
            [{"vchannel_id": "dm", "type": "p2p", "name": "Synthetic Human"}],
            {"dm": [message("stable-key", "2026-08-24T08:00:00+00:00", text)]},
        )
        return self.store.write_scan(DChatService(client, set(), limit=10).scan(self.window))

    def test_messages_deduplicate_and_update_in_evidence_sqlite(self):
        first = self.scan("original")
        repeated = self.scan("original")
        self.assertNotEqual(first["scan_id"], repeated["scan_id"])
        self.assertEqual(1, self.store.usage()["messages"])
        self.assertEqual(1, self.store.usage()["conversations"])

        changed = self.scan("edited")
        self.assertEqual("complete", changed["status"])
        self.assertEqual(1, self.store.usage()["messages"])
        start, end = self.window.query_bounds()
        rows = self.store.query_messages(start, end, include_payload=True)
        self.assertEqual(1, len(rows))
        self.assertEqual("edited", rows[0]["payload"]["text"])

        index = build_index(self.store, start, end)
        self.assertEqual("supporting", index["evidence_level"])
        self.assertEqual(1, index["summary"]["messages"])
        packed = build_pack(self.store, start, end, None, 100_000)
        self.assertEqual("supporting", packed["evidence_level"])
        self.assertEqual("edited", packed["messages"][0]["payload"]["text"])

    def test_project_candidates_are_supplied_by_project_manifests(self):
        self.scan("project discussion")
        start, end = self.window.query_bounds()
        display = self.window.to_dict()
        index = build_index(
            self.store, start, end,
            source_window=(display["from"], display["to"]),
            project_rows=[{"conversation_id": "dm", "projects": ["alpha", "beta"]}],
        )
        self.assertTrue(index["conversations"][0]["projects_confirmed"])
        self.assertEqual(["alpha", "beta"], index["conversations"][0]["project_candidates"])

    def test_index_summarizes_senders_per_conversation(self):
        client = FakeDChatClient(
            [
                {"vchannel_id": "group-active", "type": "channel", "name": "项目群"},
                {"vchannel_id": "group-quiet", "type": "channel", "name": "安静群"},
            ],
            {
                "group-active": [
                    {**message("m1", "2026-08-24T01:00:00+00:00", "a"), "sender_name": "王涛"},
                    {**message("m2", "2026-08-24T02:00:00+00:00", "b"), "sender_name": "刘顺"},
                    {**message("m3", "2026-08-24T03:00:00+00:00", "c"), "sender_name": "王涛"},
                    message("m4", "2026-08-24T04:00:00+00:00", "no-sender"),
                ],
                "group-quiet": [],
            },
        )
        self.store.write_scan(
            DChatService(client, {"group-active", "group-quiet"}, limit=10).scan(self.window)
        )
        start, end = self.window.query_bounds()
        display = self.window.to_dict()
        index = build_index(
            self.store, start, end,
            source_window=(display["from"], display["to"]),
        )
        by_id = {row["conversation_id"]: row for row in index["conversations"]}
        self.assertEqual({"王涛": 2, "刘顺": 1}, by_id["group-active"]["senders"])
        self.assertEqual(["王涛", "刘顺"], list(by_id["group-active"]["senders"].keys()))
        self.assertEqual(4, by_id["group-active"]["messages"])
        self.assertEqual({}, by_id["group-quiet"]["senders"])

    def test_manifest_removal_stops_reads_without_erasing_archived_body(self):
        configured = FakeDChatClient(
            [{"vchannel_id": "group", "type": "channel"}],
            {"group": [message("group-key", "2026-08-24T08:00:00+00:00", "kept")]},
        )
        self.store.write_scan(DChatService(configured, {"group"}, limit=10).scan(self.window))
        removed = FakeDChatClient(
            [{"vchannel_id": "group", "type": "channel"}],
            {"group": [message("new-key", "2026-08-24T09:00:00+00:00", "must not read")]},
        )
        self.store.write_scan(DChatService(removed, set(), limit=10).scan(self.window))
        self.assertEqual([], removed.calls)
        start, end = self.window.query_bounds()
        display = self.window.to_dict()
        index = build_index(
            self.store, start, end,
            source_window=(display["from"], display["to"]),
        )
        self.assertEqual(1, index["summary"]["messages"])
        self.assertEqual("metadata_only", index["conversations"][0]["scope"])
        self.assertIn("body_not_read_in_source_scan", index["conversations"][0]["warnings"])

    def test_runtime_permissions_and_validation(self):
        self.scan("private")
        db_path = self.data_dir / "evidence.sqlite"
        self.assertTrue(db_path.is_file())
        self.assertEqual(0o600, stat.S_IMODE(db_path.stat().st_mode))
        self.assertEqual([], self.store.validate(set()))
        self.assertFalse((self.data_dir / "dchat").exists())
        self.assertFalse((self.data_dir / "work").exists())
        self.assertFalse((self.data_dir / "sessions").exists())
        self.assertFalse((self.data_dir / "git").exists())
        self.assertFalse((self.data_dir / "reports").exists())

        os.chmod(db_path, 0o644)
        findings = self.store.validate(set())
        self.assertTrue(any("文件权限" in item["problem"] for item in findings))


class DChatConfigTest(unittest.TestCase):
    def test_config_is_private_idempotent_and_does_not_return_secrets(self):
        with tempfile.TemporaryDirectory() as directory:
            config_path = Path(directory) / "private" / "config.json"
            wrapper = Path(directory) / "dws-wrapper"
            wrapper.write_text("synthetic", encoding="utf-8")
            first = configure_dchat(str(wrapper), config_path)
            second = configure_dchat(str(wrapper), config_path)
            self.assertTrue(first["changed"])
            self.assertFalse(second["changed"])
            self.assertEqual(0o600, stat.S_IMODE(config_path.stat().st_mode))
            config = load_config(config_path, allow_missing=False)
            self.assertEqual(str(wrapper), config.dchat.dws_wrapper)

    def test_dws_adapter_uses_export_files_without_requiring_executable_bit(self):
        with tempfile.TemporaryDirectory() as directory:
            wrapper = Path(directory) / "wrapper.sh"
            wrapper.write_text(
                "#!/usr/bin/env bash\n"
                "set -euo pipefail\n"
                "if [[ \"$1\" == --debug ]]; then shift; fi\n"
                "for last; do true; done\n"
                "if [[ \"$1\" == chat ]]; then\n"
                "  printf '%s' '{\"ok\":true,\"data\":{\"chats\":[{\"vchannel_id\":\"dm\",\"type\":\"p2p\"}]}}' > \"$last\"\n"
                "else\n"
                "  printf '%s' '{\"ok\":true,\"data\":{\"messages\":[{\"key\":\"m1\"}]}}' > \"$last\"\n"
                "fi\n",
                encoding="utf-8",
            )
            os.chmod(wrapper, 0o600)
            client = DwsDChatAdapter(str(wrapper))
            self.assertEqual("dm", client.list_chats()[0]["vchannel_id"])
            self.assertEqual("m1", client.dump_messages("dm", "2026-08-24", "2026-08-25", 10)[0]["key"])

    def test_dws_adapter_reports_sandbox_ipc_denial_without_desktop_fallback(self):
        with tempfile.TemporaryDirectory() as directory:
            wrapper = Path(directory) / "wrapper.sh"
            wrapper.write_text(
                "#!/usr/bin/env bash\n"
                "printf '%s\\n' 'error: failed to dial socket for workspace-server `ipc:///tmp/dc-workspace-server.prod.socket`: Permission denied' >&2\n"
                "exit 1\n",
                encoding="utf-8",
            )
            client = DwsDChatAdapter(str(wrapper))
            with self.assertRaises(DChatClientError) as caught:
                client.list_chats()
            self.assertEqual("client_ipc_forbidden", caught.exception.kind)
            self.assertIn("重跑同一条", str(caught.exception))
            self.assertIn("不要改用桌面操作", str(caught.exception))

    def test_dws_adapter_serializes_concurrent_dump_calls(self):
        with tempfile.TemporaryDirectory() as directory:
            wrapper = Path(directory) / "wrapper.sh"
            wrapper.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            client = DwsDChatAdapter(str(wrapper))
            lock = threading.Lock()
            active = peak = 0

            def fake_run(command, **kwargs):
                nonlocal active, peak
                with lock:
                    active += 1
                    peak = max(peak, active)
                try:
                    threading.Event().wait(0.03)
                    Path(command[-1]).write_text('{"ok":true,"data":{"messages":[{"key":"m1"}]}}', encoding="utf-8")
                    return subprocess.CompletedProcess(command, 0, stdout="", stderr="")
                finally:
                    with lock:
                        active -= 1

            with patch("lifeos_dchat.client.subprocess.run", side_effect=fake_run):
                with ThreadPoolExecutor(max_workers=3) as pool:
                    results = list(pool.map(
                        lambda cid: client.dump_messages(cid, "2026-08-24", "2026-08-25", 10),
                        ["c1", "c2", "c3"],
                    ))
            self.assertEqual(1, peak)
            self.assertEqual(3, len(results))

    def test_dump_messages_retries_transient_client_unavailable(self):
        with tempfile.TemporaryDirectory() as directory:
            wrapper = Path(directory) / "wrapper.sh"
            wrapper.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            client = DwsDChatAdapter(str(wrapper), retry_delays=(0.4, 1.0))
            attempts = 0
            sleeps = []

            def fake_run(command, **kwargs):
                nonlocal attempts
                attempts += 1
                if attempts < 3:
                    return subprocess.CompletedProcess(
                        command, 1, stdout="", stderr="无法连接至 d-chat 客户端"
                    )
                Path(command[-1]).write_text('{"ok":true,"data":{"messages":[{"key":"m1"}]}}', encoding="utf-8")
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

            with patch("lifeos_dchat.client.subprocess.run", side_effect=fake_run), \
                 patch("lifeos_dchat.client.time.sleep", side_effect=sleeps.append):
                messages = client.dump_messages("dm", "2026-08-24", "2026-08-25", 10)
            self.assertEqual(3, attempts)
            self.assertEqual(2, len(sleeps))
            self.assertEqual("m1", messages[0]["key"])

    def test_list_chats_and_deterministic_errors_fail_fast_without_retry(self):
        with tempfile.TemporaryDirectory() as directory:
            wrapper = Path(directory) / "wrapper.sh"
            wrapper.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            client = DwsDChatAdapter(str(wrapper), retry_delays=(0.4, 1.0))

            with patch(
                "lifeos_dchat.client.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="无法连接至 d-chat 客户端"),
            ) as run_mock, patch("lifeos_dchat.client.time.sleep") as sleep_mock:
                with self.assertRaises(DChatClientError) as caught:
                    client.list_chats()
                self.assertEqual("client_unavailable", caught.exception.kind)
                self.assertEqual(1, run_mock.call_count)
                sleep_mock.assert_not_called()

            with patch(
                "lifeos_dchat.client.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="permission denied"),
            ) as run_mock, patch("lifeos_dchat.client.time.sleep") as sleep_mock:
                with self.assertRaises(DChatClientError) as caught:
                    client.dump_messages("dm", "2026-08-24", "2026-08-25", 10)
                self.assertEqual("history_forbidden", caught.exception.kind)
                self.assertEqual(1, run_mock.call_count)
                sleep_mock.assert_not_called()

            with patch(
                "lifeos_dchat.client.subprocess.run",
                return_value=subprocess.CompletedProcess([], 1, stdout="", stderr="无法连接至 d-chat 客户端"),
            ) as run_mock, patch("lifeos_dchat.client.time.sleep") as sleep_mock:
                with self.assertRaises(DChatClientError) as caught:
                    client.dump_messages("dm", "2026-08-24", "2026-08-25", 10)
                self.assertEqual("client_unavailable", caught.exception.kind)
                self.assertEqual(3, run_mock.call_count)
                self.assertEqual(2, sleep_mock.call_count)

    def test_dws_adapter_dumps_threads_with_all_flag_and_retries(self):
        with tempfile.TemporaryDirectory() as directory:
            wrapper = Path(directory) / "wrapper.sh"
            wrapper.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            client = DwsDChatAdapter(str(wrapper), retry_delays=(0.4, 1.0))
            seen = []
            sleeps = []

            def fake_run(command, **kwargs):
                seen.append(list(command))
                if len(seen) == 1:
                    return subprocess.CompletedProcess(
                        command, 1, stdout="", stderr="无法连接至 d-chat 客户端"
                    )
                Path(command[-1]).write_text(
                    '{"ok":true,"data":{"threads":[{"thread_vchannel_id":"t1","message_count":1,"messages":[{"key":"tm1"}]}]}}',
                    encoding="utf-8",
                )
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

            with patch("lifeos_dchat.client.subprocess.run", side_effect=fake_run), \
                 patch("lifeos_dchat.client.time.sleep", side_effect=sleeps.append):
                threads = client.dump_thread_messages("group", "2026-08-24", "2026-08-25", 50)
            self.assertEqual(2, len(seen))
            self.assertEqual(1, len(sleeps))
            self.assertIn("+dump-by-threads", seen[1])
            self.assertIn("--all", seen[1])
            self.assertIn("group", seen[1])
            self.assertEqual("tm1", threads[0]["messages"][0]["key"])

    def test_dump_retries_temporary_dependency_failure_and_fails_fast_on_usage_error(self):
        with tempfile.TemporaryDirectory() as directory:
            wrapper = Path(directory) / "wrapper.sh"
            wrapper.write_text("#!/usr/bin/env bash\n", encoding="utf-8")
            client = DwsDChatAdapter(str(wrapper), retry_delays=(0.4, 1.0))
            attempts = 0
            sleeps = []

            def fake_transient(command, **kwargs):
                nonlocal attempts
                attempts += 1
                if attempts == 1:
                    return subprocess.CompletedProcess(
                        command, 1, stdout="", stderr="backend timeout"
                    )
                Path(command[-1]).write_text(
                    '{"ok":true,"data":{"messages":[{"key":"m1"}]}}', encoding="utf-8"
                )
                return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

            with patch("lifeos_dchat.client.subprocess.run", side_effect=fake_transient), \
                 patch("lifeos_dchat.client.time.sleep", side_effect=sleeps.append):
                messages = client.dump_messages("dm", "2026-08-24", "2026-08-25", 10)
            self.assertEqual(2, attempts)
            self.assertEqual(1, len(sleeps))
            self.assertEqual("m1", messages[0]["key"])

            with patch(
                "lifeos_dchat.client.subprocess.run",
                return_value=subprocess.CompletedProcess(
                    [], 2, stdout="", stderr='{"ok":false,"error":{"type":"usage_error"}}'
                ),
            ) as run_mock, patch("lifeos_dchat.client.time.sleep") as sleep_mock:
                with self.assertRaises(DChatClientError) as caught:
                    client.dump_messages("dm", "2026-08-24", "2026-08-25", 10)
                self.assertEqual("unsupported_payload", caught.exception.kind)
                self.assertEqual(1, run_mock.call_count)
                sleep_mock.assert_not_called()


class DChatCLITest(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.data_dir = Path(self.temporary.name) / "lifeos"
        self.environment = os.environ.copy()
        self.environment["LIFEOS_HOME"] = str(self.data_dir)
        self.environment["LIFEOS_CONFIG"] = str(Path(self.temporary.name) / "config.json")
        self.wrapper = Path(self.temporary.name) / "fake-dws.sh"
        self.wrapper.write_text(
            "#!/usr/bin/env bash\n"
            "set -euo pipefail\n"
            "if [[ \"$1\" == --debug ]]; then shift; fi\n"
            "for last; do true; done\n"
            "if [[ \"$1\" == chat ]]; then\n"
            "  printf '%s' '{\"ok\":true,\"data\":{\"chats\":["
            "{\"vchannel_id\":\"dm\",\"type\":\"p2p\",\"name\":\"Synthetic DM\"},"
            "{\"vchannel_id\":\"123456\",\"type\":\"channel\"},"
            "{\"vchannel_id\":\"ops\",\"type\":\"channel\"}]}}' > \"$last\"\n"
            "elif [[ \"$2\" == +dump-by-threads ]]; then\n"
            "  printf '%s' '{\"ok\":true,\"data\":{\"threads\":[{\"thread_vchannel_id\":\"thread-1\",\"message_count\":1,"
            "\"messages\":[{\"key\":\"thread-msg-1\",\"vchannel_id\":\"thread-1\",\"timestamp\":\"2026-08-24T10:00:00+00:00\",\"text\":\"synthetic thread\"}]}]}}' > \"$last\"\n"
            "elif [[ \"$4\" == dm ]]; then\n"
            "  printf '%s' '{\"ok\":true,\"data\":{\"messages\":[{\"key\":\"dm-1\",\"timestamp\":\"2026-08-24T08:00:00+00:00\",\"text\":\"synthetic direct\"}]}}' > \"$last\"\n"
            "else\n"
            "  printf '%s' '{\"ok\":true,\"data\":{\"messages\":[{\"key\":\"group-1\",\"timestamp\":\"2026-08-24T09:00:00+00:00\",\"text\":\"synthetic group\"}]}}' > \"$last\"\n"
            "fi\n",
            encoding="utf-8",
        )
        self.data_dir.mkdir(parents=True)
        for index, key in enumerate(("alpha", "beta"), start=1):
            project_root = Path(self.temporary.name) / key
            project_root.mkdir()
            manifest = project_root / "lifeos-project.json"
            manifest.write_text(json.dumps({
                "schema_version": 1,
                "project_key": key,
                "name": key.title(),
                "aliases": [],
                "scope": "project",
                "status": "active",
                "sources": {"dchat": {"groups": [{
                    "vid": "123456",
                    "name": "Synthetic Project",
                    "description": "合成项目群",
                }]}, "cooper": {"resources": []}},
            }), encoding="utf-8")
        config = default_payload()
        config["modules"]["projects"]["roots"] = [str(Path(self.temporary.name))]
        Path(self.environment["LIFEOS_CONFIG"]).write_text(
            json.dumps(config), encoding="utf-8"
        )

    def tearDown(self):
        self.temporary.cleanup()

    def run_lifeos(self, *arguments, check=True):
        return subprocess.run(
            [sys.executable, str(SCRIPT), *arguments],
            env=self.environment,
            check=check,
            text=True,
            capture_output=True,
        )

    def test_public_cli_scan_index_pack_projects_usage_and_validate(self):
        configured = json.loads(self.run_lifeos(
            "dchat", "configure", "--dws-wrapper", str(self.wrapper), "--json",
        ).stdout)
        self.assertTrue(configured["changed"])

        scan_process = self.run_lifeos(
            "dchat", "scan", "--from", "2026-08-24", "--to", "2026-08-25", "--json",
        )
        scanned = json.loads(scan_process.stdout)
        self.assertIn("已完成 2/2", scan_process.stderr)
        self.assertIn("正在保存扫描结果", scan_process.stderr)
        self.assertNotIn("synthetic direct", scan_process.stderr)
        self.assertEqual("complete", scanned["status"])
        self.assertEqual(3, scanned["summary"]["messages"])
        self.assertEqual(1, scanned["summary"]["metadata_only"])

        indexed = json.loads(self.run_lifeos(
            "dchat", "index", "--from", "2026-08-24", "--to", "2026-08-25", "--json",
        ).stdout)
        self.assertEqual("supporting", indexed["evidence_level"])
        self.assertEqual(3, indexed["summary"]["messages"])
        packed = json.loads(self.run_lifeos(
            "dchat", "pack", "--from", "2026-08-24", "--to", "2026-08-25", "--max-bytes", "100000", "--json",
        ).stdout)
        self.assertEqual(3, len(packed["messages"]))
        group_packed = json.loads(self.run_lifeos(
            "dchat", "pack", "--from", "2026-08-24", "--to", "2026-08-25",
            "--conversation", "123456", "--max-bytes", "100000", "--json",
        ).stdout)
        self.assertEqual(["group-1", "thread-msg-1"], [m["message_key"] for m in group_packed["messages"]])
        self.assertEqual("thread-1", group_packed["messages"][1]["payload"]["vchannel_id"])

        listed = json.loads(self.run_lifeos("dchat", "projects", "list", "--json").stdout)
        self.assertEqual(1, listed["total"])
        self.assertEqual(["alpha", "beta"], listed["projects"][0]["projects"])
        usage = json.loads(self.run_lifeos("dchat", "usage", "--json").stdout)
        self.assertEqual(3, usage["messages"])
        self.assertTrue(json.loads(self.run_lifeos("dchat", "validate", "--json").stdout)["ok"])

    def test_archiving_every_owner_stops_collecting_a_group_but_keeps_its_history(self):
        self.run_lifeos("dchat", "configure", "--dws-wrapper", str(self.wrapper))
        window = ("--from", "2026-08-24", "--to", "2026-08-25", "--json")
        for archived, collected in ((("alpha",), 3), (("alpha", "beta"), 1)):
            for key in archived:
                path = Path(self.temporary.name) / key / "lifeos-project.json"
                payload = json.loads(path.read_text(encoding="utf-8"))
                path.write_text(json.dumps({**payload, "status": "archived"}), encoding="utf-8")
            scanned = json.loads(self.run_lifeos("dchat", "scan", *window).stdout)
            self.assertEqual(collected, scanned["summary"]["messages"])
        packed = json.loads(self.run_lifeos(
            "dchat", "pack", *window[:-1], "--conversation", "123456", "--max-bytes", "100000", "--json",
        ).stdout)
        self.assertEqual(["group-1", "thread-msg-1"], [m["message_key"] for m in packed["messages"]])
        refused = self.run_lifeos("dchat", "groups", "list", "--project", "alpha")
        self.assertIn("项目已归档，不再采集群聊", refused.stdout)

    def test_validate_distinguishes_an_unconfigured_optional_domain(self):
        result = self.run_lifeos("dchat", "validate", "--json", check=False)
        self.assertEqual(1, result.returncode)
        payload = json.loads(result.stdout)
        self.assertFalse(payload["ok"])
        self.assertEqual("config", payload["findings"][0]["scope"])
        self.assertFalse((self.data_dir / "evidence.sqlite").exists())

    def test_read_only_commands_do_not_initialize_an_unused_store(self):
        commands = [
            ("dchat", "scans", "--json"),
            ("dchat", "index", "--from", "2026-08-24", "--to", "2026-08-25", "--json"),
            ("dchat", "pack", "--from", "2026-08-24", "--to", "2026-08-25", "--json"),
            ("dchat", "projects", "list", "--json"),
            ("dchat", "usage", "--json"),
        ]
        for command in commands:
            self.run_lifeos(*command)
            self.assertFalse((self.data_dir / "evidence.sqlite").exists(), command)

    def use_chat_directory(self, chats, messages=()):
        """Serve these chats; every message query returns the same messages and no threads."""

        directory = Path(self.temporary.name) / "dws.json"
        directory.write_text(json.dumps({"ok": True, "data": {
            "chats": chats, "messages": list(messages), "threads": [],
        }}), encoding="utf-8")
        self.wrapper.write_text(
            f"#!/usr/bin/env bash\nfor last; do true; done\ncp '{directory}' \"$last\"\n", encoding="utf-8"
        )
        self.run_lifeos("dchat", "configure", "--dws-wrapper", str(self.wrapper))

    def test_groups_add_takes_the_live_name_and_delete_reports_remaining_projects(self):
        self.use_chat_directory([{"vchannel_id": "456", "type": "channel", "name": "Synthetic Ops"}])
        added = json.loads(self.run_lifeos(
            "dchat", "groups", "add", "456", "--project", "alpha", "--description", "值班协作", "--json",
        ).stdout)
        self.assertEqual(("Synthetic Ops", []), (added["name"], added["other_projects"]))
        self.assertIn("同时登记在：alpha", self.run_lifeos(
            "dchat", "groups", "add", "456", "--project", "beta", "--description", "值班协作",
        ).stdout)
        listed = json.loads(self.run_lifeos("dchat", "groups", "list", "--project", "beta", "--json").stdout)
        self.assertEqual(2, listed["total"])
        self.assertIn("值班协作", self.run_lifeos("dchat", "groups", "list", "--project", "beta").stdout)

        first = self.run_lifeos("dchat", "groups", "delete", "456", "--project", "alpha").stdout
        self.assertIn("仍登记在：beta", first)
        last = self.run_lifeos("dchat", "groups", "delete", "456", "--project", "beta").stdout
        self.assertIn("不再采集", last)
        self.assertEqual(1, json.loads(self.run_lifeos("dchat", "groups", "list", "--json").stdout)["total"])

    def test_groups_add_backfills_history_and_backfill_recovers_a_failed_one(self):
        chat = {"vchannel_id": "456", "type": "channel", "name": "Synthetic Ops"}
        history = [message("old-1", "2026-08-21T01:00:00+00:00", "synthetic history")]
        add = ("dchat", "groups", "add", "456", "--project", "alpha", "--description", "值班协作")
        backfill = ("dchat", "groups", "backfill", "456")

        self.use_chat_directory([chat])
        reading = self.wrapper.read_text(encoding="utf-8")
        self.wrapper.write_text(
            reading.replace("for last;", "[[ \"$*\" == *+dump-by-chat* ]] && { echo 权限不足 >&2; exit 1; }\nfor last;"),
            encoding="utf-8",
        )
        self.assertIn("还没登记", self.run_lifeos(*backfill, check=False).stderr)
        incomplete = self.run_lifeos(*add, check=False)
        self.assertEqual(1, incomplete.returncode)
        self.assertIn("已登记：Synthetic Ops", incomplete.stdout)
        self.assertIn("history_forbidden", incomplete.stdout)
        self.assertIn("dchat groups backfill 456", incomplete.stdout)

        self.use_chat_directory([chat], history)
        first = json.loads(self.run_lifeos(*backfill, "--json").stdout)["backfill"]
        self.assertEqual(("complete", 1, 1), (first["status"], first["messages"], first["added"]))
        start, end = (datetime.fromisoformat(first["window"][key]) for key in ("from", "to"))
        self.assertEqual(30, (end - start).days)
        self.assertIn("新增 0 条", self.run_lifeos(*backfill).stdout)

        # One group's history must not make those days look fully scanned.
        self.assertEqual(0, json.loads(self.run_lifeos("dchat", "scans", "--json").stdout)["total"])
        indexed = json.loads(self.run_lifeos(
            "dchat", "index", "--from", "2026-08-21", "--to", "2026-08-22", "--json",
        ).stdout)
        self.assertEqual("unknown", indexed["source_status"])
        self.assertEqual([("456", 1, [])], [
            (row["conversation_id"], row["messages"], row["warnings"]) for row in indexed["conversations"]
        ])

    def test_groups_add_rejects_what_dchat_cannot_confirm(self):
        manifest = Path(self.temporary.name) / "alpha" / "lifeos-project.json"
        before = manifest.read_bytes()
        add = ("dchat", "groups", "add")
        rest = ("--project", "alpha", "--description", "协作")
        self.assertIn("DChat 未启用", self.run_lifeos(*add, "456", *rest, check=False).stderr)
        self.use_chat_directory([
            {"vchannel_id": "789", "type": "p2p", "name": "Synthetic DM"},
            {"vchannel_id": "456", "type": "channel"},
        ])
        for vid, reason in (("789", "不是群聊"), ("456", "没有返回群名"), ("999", "没有这个群"), ("123456", "已登记")):
            with self.subTest(vid=vid):
                result = self.run_lifeos(*add, vid, *rest, check=False)
                self.assertEqual(1, result.returncode)
                self.assertIn(reason, result.stderr)
        self.wrapper.write_text("#!/usr/bin/env bash\nexit 1\n", encoding="utf-8")
        failed = self.run_lifeos(*add, "456", *rest, check=False)
        self.assertEqual(1, failed.returncode)
        self.assertTrue(failed.stderr.startswith("错误："), failed.stderr)
        self.assertEqual(before, manifest.read_bytes())

    def test_groups_list_reports_manifests_it_could_not_read(self):
        broken = Path(self.temporary.name) / "broken"
        broken.mkdir()
        (broken / "lifeos-project.json").write_text("{}", encoding="utf-8")
        listed = self.run_lifeos("dchat", "groups", "list")
        self.assertIn("123456", listed.stdout)
        self.assertIn("没有列出", listed.stderr)

    def test_project_mapping_write_command_is_removed(self):
        rejected = self.run_lifeos(
            "dchat", "projects", "set", "--conversation", "project",
            check=False,
        )
        self.assertEqual(2, rejected.returncode)
        self.assertIn("invalid choice", rejected.stderr)


if __name__ == "__main__":
    unittest.main()
