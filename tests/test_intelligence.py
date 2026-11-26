from __future__ import annotations

import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wechat_summary.cli import main  # noqa: E402
from wechat_summary.config import DEFAULTS, deep_merge  # noqa: E402
from wechat_summary.intelligence import Lane, TriagePolicy, build_private_brief, triage_messages  # noqa: E402
from wechat_summary.intelligence.brief import write_private_brief  # noqa: E402
from wechat_summary.models import Chat, Message  # noqa: E402
from wechat_summary.window import Window  # noqa: E402

TZ = timezone(timedelta(hours=8))
OWNER = TriagePolicy(owner_ids=frozenset({"owner"}), owner_names=frozenset({"fortuna"}))


def message(msg_id: str, text: str, *, sender="alice", chat="group", extra=None, self=False) -> Message:
    metadata = {"platform": "qq", "collection_method": "test_fixture", "evidence_quality": "observed"}
    if chat == "private":
        metadata["chat_kind"] = "private"
    metadata.update(extra or {})
    return Message(
        msg_id=msg_id, chat_id=chat, chat_name="合成群" if chat == "group" else "合成私聊",
        sender_id=sender, sender_name="fortuna" if sender == "owner" else sender,
        timestamp=datetime(2026, 11, 26, 9, int(msg_id[-1]) if msg_id[-1].isdigit() else 0, tzinfo=TZ),
        type="text", text=text, extra=metadata, is_self=self,
    )


class TriageTests(unittest.TestCase):
    def test_structural_now_rules(self):
        cases = [
            message("m1", "@fortuna 请确认"),
            message("m2", "收到", extra={"quote": {"sender_id": "owner", "text": "请确认"}}),
            message("m3", "有空看方案", chat="private"),
            message("m4", "普通文本", extra={"addressed_to_owner": True}),
        ]
        results = triage_messages(cases, OWNER)
        self.assertTrue(all(r.lane == Lane.NOW for r in results))
        self.assertTrue(all(r.confidence.value == "high" for r in results))
        self.assertEqual(results[1].evidence.sender_name, "alice")

    def test_conservative_later_rules(self):
        cases = [
            message("m1", "午饭吃什么"),
            message("m2", "@所有人 周末团建"),
            message("m3", "不紧急，不用马上处理"),
            message("m4", "@fortuna 我已回复", self=True),
            message("m5", "周五团建吃什么"),
        ]
        results = triage_messages(cases, OWNER)
        self.assertTrue(all(r.lane == Lane.LATER for r in results))
        self.assertEqual(len({id(r) for r in results}), len(cases))

    def test_deadline_and_expiring_opportunity(self):
        result = triage_messages([message("m1", "报名截止今晚，名额仅剩 2 个")], OWNER)[0]
        self.assertEqual(result.lane, Lane.NOW)
        self.assertEqual(result.confidence.value, "medium")
        self.assertTrue(any("截止" in reason for reason in result.reasons))

    def test_every_message_has_exactly_one_lane_and_evidence(self):
        messages = [message(f"m{i}", text) for i, text in enumerate(["闲聊", "@fortuna 决定", "报名截止今晚"], 1)]
        results = triage_messages(messages, OWNER)
        self.assertEqual(len(results), 3)
        self.assertEqual({r.message_id for r in results}, {"m1", "m2", "m3"})
        self.assertTrue(all(r.lane in (Lane.NOW, Lane.LATER) for r in results))
        self.assertTrue(all(r.evidence.excerpt == m.text for r, m in zip(results, messages)))


class BriefTests(unittest.TestCase):
    def test_brief_is_grouped_attributed_and_never_overwrites(self):
        config = deep_merge(DEFAULTS, {"me": {"ids": ["owner"], "names": ["fortuna"]}})
        chats = [Chat("group", "合成群", platform="qq"), Chat("private", "合成私聊", platform="qq", kind="private")]
        messages = [message("m1", "普通闲聊"), message("m2", "@fortuna 请今天确认"), message("m3", "私聊请求", chat="private")]
        window = Window("daily", datetime(2026, 11, 26, tzinfo=TZ), datetime(2026, 11, 27, tzinfo=TZ), "Asia/Shanghai")
        brief = build_private_brief(config, chats=chats, messages=messages, window=window,
                                    generated_at=datetime(2026, 11, 27, 8, tzinfo=TZ), warnings=["合成数据"])
        payload = brief.to_dict()
        self.assertEqual(payload["counts"], {"messages": 3, "NOW": 2, "LATER": 1})
        self.assertEqual(len(payload["group_events"]), 2)
        self.assertTrue(all(p["relationship_to_owner"] == "未推断" for p in payload["person_profiles"]))
        md = brief.to_markdown()
        self.assertIn("私聊情报简报", md)
        self.assertIn("**alice**", md)
        self.assertIn("合成数据", md)
        with tempfile.TemporaryDirectory() as tmp:
            result = write_private_brief(brief, tmp)
            self.assertTrue(Path(result["brief_json"]).is_file())
            self.assertTrue(Path(result["brief_md"]).is_file())
            from wechat_summary.errors import WSError
            with self.assertRaises(WSError):
                write_private_brief(brief, tmp)

    def test_qq_jsonl_to_private_brief_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            config_path.write_text(json.dumps({
                "timezone": "Asia/Shanghai", "me": {"ids": ["qq-owner"], "names": ["fortuna"]},
                "intelligence": {"trusted_contact_ids": []},
            }), encoding="utf-8")
            out = Path(tmp) / "out"
            code = main([
                "brief", "--config", str(config_path), "--source-qq-jsonl", str(ROOT / "examples" / "qq-neutral.jsonl"),
                "--chats", "合成情报群,合成私聊", "--period", "daily", "--date", "2026-11-26",
                "--now", "2026-11-27T08:00:00+08:00", "--out", str(out), "--json",
            ])
            self.assertEqual(code, 0)
            payload = json.loads((out / "brief.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["counts"]["NOW"], 2)
            self.assertEqual(payload["counts"]["LATER"], 2)
            self.assertEqual(payload["privacy"], "private")
            self.assertTrue(all(item["evidence"]["quality"] == "reported" for item in payload["NOW"] + payload["LATER"]))


if __name__ == "__main__":
    unittest.main()
