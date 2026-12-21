import tempfile
import unittest
from datetime import date
from pathlib import Path

from lifeos_sessions.core import AdapterResult, TimeWindow
from lifeos_sessions.semantics import action_labels
from lifeos_sessions.store import SessionsStore
from lifeos_sessions.transcript import build_transcript, render_transcript
from tests.test_sessions_core import make_slice


DAY = date(2026, 8, 8)
# The Asia/Shanghai day, in the UTC the store keeps.
WINDOW = TimeWindow.from_values("2026-08-07T16:00:00Z", "2026-08-08T16:00:00Z")


def evidence(**values):
    return {
        "changed_targets": [], "other_targets": [], "tool_calls": [], "verifications": [],
        "failures": [], "user_interrupts": [], "omitted_count": 0, **values,
    }


def spoken(text, *, reply=None, at="2026-08-08T02:00:00Z", origin="user", reply_at=None):
    blocks = [{
        "kind": "message", "author_role": "self", "origin": origin, "at": at, "text": text,
        "context": False, "source_refs": ["ref:ask"],
    }]
    if reply is not None:
        blocks.append({
            "kind": "agent_message", "author_role": "agent", "origin": "agent", "at": reply_at or at,
            "text": reply, "context": False, "source_refs": ["ref:reply"],
        })
    return blocks


def turn(native_id, minute, text, reply="好了", origin="user", **extra):
    at = f"2026-08-08T02:{minute:02d}:00Z"
    ended = f"2026-08-08T02:{minute:02d}:30Z"
    blocks = spoken(text, reply=reply, origin=origin, at=at, reply_at=ended)
    return make_slice(native_id=native_id, at=at, ended=ended, blocks=blocks, **extra).finalize()


class TranscriptTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = SessionsStore(Path(temporary.name) / "sessions", create=True)

    def commit(self, *slices):
        by_source = {}
        for item in slices:
            by_source.setdefault(item.source, []).append(item)
        self.store.commit_scan(
            "SCN-transcript",
            [AdapterResult(source, slices=items) for source, items in by_source.items()],
            WINDOW,
        )

    def test_turn_keeps_words_choices_reply_actions_and_time(self):
        self.commit(turn(
            "turn-1", 5, "把导出按钮加上，先别推送", reply="已加好导出按钮。" + "说明" * 400,
            execution_evidence=evidence(
                changed_targets=["/synthetic/web/export.ts"],
                tool_calls=[
                    "cd /synthetic && git add web && git commit -m 'feat: 导出': passed",
                    "git push origin main: failed",
                    "rg export web: passed",
                    "mcp__dchat__send_message: passed",
                ],
                verifications=["npm test: passed"],
                failures=["git push origin main: failed: permission denied"],
                user_interrupts=["Request interrupted by user"],
            ),
        ))
        page = build_transcript(self.store, DAY)
        [item] = page["turns"]
        [message] = item["messages"]
        self.assertEqual(
            ("self", "把导出按钮加上，先别推送", False, "2026-08-08T10:05:00+08:00"),
            (message["by"], message["text"], message["truncated"], message["at"]),
        )
        self.assertEqual(30, item["duration_seconds"])
        self.assertEqual(["Request interrupted by user"], item["interrupts"])
        self.assertTrue(item["reply"]["truncated"])
        self.assertEqual(808, item["reply"]["text_chars"])
        self.assertTrue(item["reply"]["text"].startswith("已加好导出按钮。"))
        self.assertEqual("ref:reply", item["reply"]["source_ref"])
        actions = item["actions"]
        self.assertEqual(["web/export.ts"], actions["changed_targets"])
        self.assertEqual(
            {"git add web": (1, 0), "git commit": (1, 0), "git push origin": (1, 1), "mcp__dchat__send_message": (1, 0)},
            {value["label"]: (value["calls"], value["failed"]) for value in actions["commands"]},
        )
        self.assertEqual(1, actions["read_only_calls"])
        self.assertEqual(["npm test: passed"], actions["verifications"])
        self.assertEqual(["git push origin：permission denied"], actions["failures"])
        text = render_transcript(page)
        for expected in ("本人 10:05：把导出按钮加上，先别推送", "〔全文 808 字〕", "git push origin（失败 1）", item["slice_id"]):
            self.assertIn(expected, text)

    def test_a_stopped_request_and_a_left_branch_say_so(self):
        self.commit(
            turn("stopped", 0, "先查一下", None, turn_completion="incomplete",
                 quality_flags=["interrupted_without_result"]),
            turn("left", 1, "改成灰色", "改好了", quality_flags=["branch_left"]),
        )
        text = render_transcript(build_transcript(self.store, DAY))
        self.assertIn("### 10:00 · 30 秒 · 被中断\n本人 10:00：先查一下", text)
        self.assertIn("### 10:01 · 30 秒 · 本人后来跳回更早处另起\n本人 10:01：改成灰色", text)

    def test_long_message_keeps_both_ends_and_says_what_it_dropped(self):
        paste = "报错如下：" + "x" * 5000 + "先别改代码，只告诉我原因"
        self.commit(turn("turn-1", 0, paste))
        [message] = build_transcript(self.store, DAY)["turns"][0]["messages"]
        self.assertTrue(message["truncated"])
        self.assertEqual(len(paste), message["text_chars"])
        self.assertTrue(message["text"].startswith("报错如下："))
        self.assertTrue(message["text"].endswith("先别改代码，只告诉我原因"))
        self.assertIn(f"略 {len(paste) - 1500} 字", message["text"])

    def test_programs_never_speak_as_the_person(self):
        reviewer = {"thread_source": "guardian_review"}
        self.commit(
            turn("relayed", 0, "[T3 Code: 代发]\n审一下", "审完", origin="agent"),
            turn("sub-agent", 1, "去查三个仓库", "查完", conversation="child", source_meta={"thread_source": "subagent"}),
            turn("allowed", 2, "审批材料", '{"outcome":"allow"}', conversation="review-1", source_meta=reviewer),
            turn("parent", 4, "继续", delegations=[
                {"agent_id": "r-1", "status": "completed", "task": "审批材料", "result": '{"outcome":"allow"}'},
                {"agent_id": "w-1", "status": "completed", "task": "查资料", "result": "三个仓库都查完了"},
            ], source_meta={"thread_source": "automation"}),
            turn("denied", 3, "审批材料", '{"outcome":"deny","rationale":"会改生产"}', conversation="review-2", source_meta=reviewer),
        )
        page = build_transcript(self.store, DAY)
        self.assertEqual({"program"}, {message["by"] for item in page["turns"] for message in item["messages"]})
        # A passing review is counted; a refusal is something the day should show.
        self.assertEqual((5, 4, 1), (page["slice_total"], page["turn_total"], page["approval_reviews"]))
        [parent] = [item["actions"] for item in page["turns"] if item["actions"]["delegations"]]
        self.assertEqual(["w-1"], [value["agent"] for value in parent["delegations"]])
        self.assertEqual(1, parent["omitted"]["approval_reviews"])
        self.assertIn("会改生产", render_transcript(page))
        self.assertNotIn("本人 ", render_transcript(page))

    def test_pages_join_into_the_unpaged_record(self):
        slices = [
            turn(f"turn-{index}", index, f"第 {index} 件事" + "细节" * (index * 40), conversation=f"thread-{index % 3}",
                 source=("codex", "claude", "smartwork")[index % 3])
            for index in range(24)
        ]
        self.commit(*slices)
        whole = build_transcript(self.store, DAY, max_chars=None)
        self.assertIsNone(whole["next_offset"])
        self.assertEqual({item.slice_id for item in slices}, {item["slice_id"] for item in whole["turns"]})
        conversations = [item["conversation_id"] for item in whole["turns"]]
        self.assertEqual(sorted(conversations), conversations)
        for budget in (2_000, 3_500, 50_000):
            with self.subTest(budget=budget):
                joined, offset, pages = [], 0, 0
                while offset is not None:
                    page = build_transcript(self.store, DAY, offset=offset, max_chars=budget)
                    self.assertEqual(whole["transcript_id"], page["transcript_id"])
                    body = render_transcript(page).split("\n\n", 1)[1]
                    self.assertTrue(len(page["turns"]) == 1 or len(body) <= budget + 40, len(body))
                    joined += page["turns"]
                    offset, pages = page["next_offset"], pages + 1
                self.assertEqual(whole["turns"], joined)
                self.assertEqual(budget == 50_000, pages == 1)
        with self.assertRaises(ValueError):
            build_transcript(self.store, DAY, offset=24)

    def test_a_turn_crossing_midnight_is_in_both_days(self):
        self.commit(make_slice(
            at="2026-08-08T15:50:00Z", ended="2026-08-08T16:10:00Z",
            blocks=spoken("收个尾", reply="完成", at="2026-08-08T15:50:00Z", reply_at="2026-08-08T16:10:00Z"),
        ).finalize())
        for day, shown in ((DAY, "本人 23:50"), (date(2026, 8, 9), "本人 08-08 23:50")):
            self.assertIn(shown, render_transcript(build_transcript(self.store, day)))
        empty = build_transcript(self.store, date(2026, 8, 10))
        self.assertEqual((0, None), (empty["turn_total"], empty["next_offset"]))
        self.assertIn("先确认当天已经 sessions scan", render_transcript(empty))


class ActionLabelTest(unittest.TestCase):
    def test_labels_name_what_ran_and_skip_what_only_looked(self):
        cases = {
            "cd /repo && npm run build && git push origin main: passed": ["npm run build", "git push origin"],
            "git -C /repo commit -m 'fix: x': passed": ["git commit"],
            "python3 scripts/export.py --all: failed": ["python3 export.py"],
            "python3 -m unittest tests.test_a: passed": ["python3 -m unittest"],
            "python3 - <<'E' import os; os.remove('a') E: passed": ["python3"],
            "PID=$(pgrep -f web | head -1); kill -INT $PID: passed": ["kill"],
            "for f in a b; do rsync -a $f lab:x; done: passed": ["rsync"],
            "git status --short && git log --oneline: passed": [],
            "rg foo src | head -5: passed": [],
            "rg -n 'color-mix\\(|$x' src 2>/dev/null | head: passed": [],
            "cat notes.md > copy.md: passed": ["cat"],
            "Read: passed": [],
            "mcp__t3-code__delegate_task: passed": ["mcp__t3-code__delegate_task"],
        }
        for value, expected in cases.items():
            labels, status = action_labels(value)
            self.assertEqual(expected, labels, value)
            self.assertEqual(value.rsplit(": ", 1)[1], status)


if __name__ == "__main__":
    unittest.main()
