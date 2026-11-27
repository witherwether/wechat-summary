"""阶段 4 离线命令层的合成数据测试：不读真实聊天库、不取钥、不联网、不登录。"""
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
from wechat_summary.config import DEFAULTS, deep_merge, load_config, load_text_config  # noqa: E402
from wechat_summary.intelligence import OfflineCommandEngine  # noqa: E402
from wechat_summary.intelligence.memory import MemoryStore  # noqa: E402
from wechat_summary.intelligence.triage_state import ProcessStatus, TriageLedger  # noqa: E402
from wechat_summary.models import Chat, Message  # noqa: E402
from wechat_summary.window import Window  # noqa: E402

TZ = timezone(timedelta(hours=8))
WINDOW = Window("daily", datetime(2026, 11, 26, tzinfo=TZ), datetime(2026, 11, 27, tzinfo=TZ), "Asia/Shanghai")
CHATS = [
    Chat("g1", "群一", platform="qq"),
    Chat("g2", "群二", platform="qq"),
    Chat("private", "合成私聊", platform="qq", kind="private"),
]
SKELETON = (
    "schema_version", "command", "command_label", "mode", "privacy", "generated_at", "window",
    "groups", "counts", "NOW", "LATER", "grouped", "open_items", "closed_items", "states",
    "evidence", "uncertain", "gaps", "warnings", "notes", "truth_note", "not_a_live_feed",
)


def msg(
    msg_id: str,
    text: str,
    *,
    sender: str = "alice",
    name: str | None = None,
    chat: str = "g1",
    minute: int = 0,
    type: str = "text",
    extra: dict | None = None,
    is_self: bool = False,
) -> Message:
    metadata = {"platform": "qq", "collection_method": "synthetic_fixture", "evidence_quality": "observed"}
    if chat == "private":
        metadata["chat_kind"] = "private"
    metadata.update(extra or {})
    return Message(
        msg_id=msg_id, chat_id=chat,
        chat_name={"g1": "群一", "g2": "群二", "private": "合成私聊"}[chat],
        sender_id=sender, sender_name=name or sender,
        timestamp=datetime(2026, 11, 26, 9, minute, tzinfo=TZ),
        type=type, text=text, extra=metadata, is_self=is_self,
    )


def config(**offline) -> dict:
    return deep_merge(DEFAULTS, {
        "me": {"ids": ["owner"], "names": ["fortuna"]},
        "intelligence": {"trusted_contact_ids": ["trusted"]},
        "offline_commands": offline,
    })


def engine(messages, *, cfg=None, ledger=None, memory=None) -> OfflineCommandEngine:
    return OfflineCommandEngine(
        cfg or config(), chats=CHATS, messages=messages, window=WINDOW,
        generated_at=datetime(2026, 11, 27, 8, tzinfo=TZ), warnings=["合成数据"],
        ledger=ledger, memory=memory,
    )


class CommandShapeTests(unittest.TestCase):
    def assert_skeleton(self, payload: dict, command: str) -> None:
        for key in SKELETON:
            self.assertIn(key, payload, f"{command} 缺少字段 {key}")
        self.assertEqual(payload["command"], command)
        self.assertEqual(payload["mode"], "offline")
        self.assertTrue(payload["not_a_live_feed"])
        self.assertEqual(set(payload["states"]), {"delivered", "read", "completed", "pending"})
        self.assertIn("合成数据", payload["warnings"])
        self.assertTrue(any("不联网" in n for n in payload["notes"]))
        for section in payload["grouped"]:
            self.assertIn(section["lane"], ("NOW", "LATER"))
            for group in section["groups"]:
                self.assertTrue(group["group"])
                self.assertTrue(group["items"])

    def assert_item_evidence(self, payload: dict, item: dict) -> None:
        mid = item["message_id"]
        self.assertIn(mid, payload["evidence"])
        ev = payload["evidence"][mid]
        self.assertEqual(item["evidence_id"], mid)
        self.assertEqual(item["speaker"]["display_name"], ev["sender_name"])
        self.assertEqual(item["source"], ev["collection_method"])
        self.assertIn(item["confidence"], ("high", "medium", "low", "none"))
        self.assertIn("uncertain", item)
        self.assertIn("lane", item)
        self.assertIn("status", item)

    def test_four_commands_share_skeleton_and_evidence_attribution(self):
        messages = [
            msg("m1", "@fortuna 请今天确认发布窗口", minute=1),
            msg("m2", "周五团建吃什么", sender="bob", minute=2),
            msg("m3", "转发一段语音", sender="carol", minute=3, type="voice"),
            msg("m4", "有空看下方案", chat="private", sender="dave", minute=4),
        ]
        eng = engine(messages)
        for command, payload in (
            ("summarize_today", eng.summarize_today()),
            ("only_related_to_me", eng.only_related_to_me()),
            ("list_open_items", eng.list_open_items()),
            ("person_recall", eng.person_recall("alice")),
        ):
            with self.subTest(command=command):
                self.assert_skeleton(payload, command)
                for item in payload["NOW"] + payload["LATER"] + payload["open_items"]:
                    if item.get("kind") == "message":
                        self.assert_item_evidence(payload, item)
                self.assertEqual(payload["states"]["pending"], ["m1", "m2", "m3", "m4"])

    def test_summary_keeps_now_and_later_separate(self):
        payload = engine([
            msg("m1", "@fortuna 请今天确认", minute=1),
            msg("m2", "午饭吃什么", sender="bob", minute=2),
        ]).summarize_today()
        self.assertEqual([i["message_id"] for i in payload["NOW"]], ["m1"])
        self.assertEqual([i["message_id"] for i in payload["LATER"]], ["m2"])
        self.assertEqual(payload["counts"], {"NOW": 1, "LATER": 1, "open": 0, "closed": 0, "gaps": 0})
        self.assertEqual([g["group"] for g in payload["grouped"][0]["groups"]], ["群一"])

    def test_only_mine_excludes_ambient_chatter(self):
        payload = engine([
            msg("m1", "@fortuna 请确认", minute=1),
            msg("m2", "群里随便聊天", sender="bob", minute=2),
            msg("m3", "麻烦帮忙定一下", sender="trusted", minute=3),
            msg("m4", "私下问一句", chat="private", sender="dave", minute=4),
            msg("m5", "@fortuna 我已回复", minute=5, is_self=True),
        ]).only_related_to_me()
        ids = [i["message_id"] for i in payload["NOW"] + payload["LATER"]]
        self.assertEqual(set(ids), {"m1", "m3", "m4"})
        self.assertTrue(all(i["related_to_me"] is True for i in payload["NOW"] + payload["LATER"]))
        self.assertTrue(any("普通群聊不作为" in n for n in payload["notes"]))

    def test_uncovered_voice_image_file_are_explicit_gaps(self):
        messages = [
            msg("m1", "语音内容", sender="bob", minute=1, type="voice"),
            msg("m2", "图片内容", sender="bob", minute=2, type="image"),
            msg("m3", "文件内容", sender="bob", minute=3, type="file"),
            msg("m4", "@fortuna 请今天确认", minute=4),
        ]
        for payload in (
            engine(messages).summarize_today(),
            engine(messages).list_open_items(),
        ):
            with self.subTest(command=payload["command"]):
                self.assertEqual(
                    [(g["message_id"], g["type"]) for g in payload["gaps"]],
                    [("m1", "voice"), ("m2", "image"), ("m3", "file")],
                )
                self.assertTrue(all(g["source"] == "synthetic_fixture" for g in payload["gaps"]))
                self.assertTrue(all(g["speaker"] == "bob" for g in payload["gaps"]))
                self.assertEqual(payload["counts"]["gaps"], 3)
                self.assertNotIn("m1", [i["message_id"] for i in payload["NOW"] + payload["LATER"]])


class OpenItemsTests(unittest.TestCase):
    def test_three_states_separated_and_reminded_urgent_stays_open(self):
        messages = [
            msg("m1", "@fortuna 请今天确认", minute=1),
            msg("m2", "@fortuna 请明天提交", minute=2),
            msg("m3", "@fortuna 报名截止今晚", minute=3),
            msg("m4", "@fortuna 请把方案给我", minute=4),
        ]
        eng = engine(messages)
        entries = eng.ledger.entries
        # delivered（已提醒）、read（已读）、completed（已完成）三者互不替代。
        entries["m1"].status = ProcessStatus.DELIVERED.value
        entries["m1"].delivered_at = "2026-11-26T09:30:00+08:00"
        entries["m2"].status = ProcessStatus.READ.value
        entries["m2"].delivered_at = "2026-11-26T09:31:00+08:00"
        entries["m2"].read_at = "2026-11-26T09:32:00+08:00"
        entries["m4"].status = ProcessStatus.COMPLETED.value
        entries["m4"].completed_at = "2026-11-26T09:40:00+08:00"

        payload = eng.list_open_items()
        self.assertEqual(payload["states"]["delivered"], ["m1", "m2"])
        self.assertEqual(payload["states"]["read"], ["m2"])
        self.assertEqual(payload["states"]["completed"], ["m4"])
        self.assertEqual(payload["states"]["pending"], ["m3"])

        open_ids = [i["message_id"] for i in payload["open_items"]]
        self.assertEqual(open_ids, ["m1", "m2", "m3"])
        self.assertNotIn("m4", open_ids)
        m1 = next(i for i in payload["open_items"] if i["message_id"] == "m1")
        self.assertTrue(m1["reminded"])
        self.assertTrue(m1["reminded_not_done"])
        self.assertFalse(m1["completed"])
        self.assertEqual(m1["status"], ProcessStatus.DELIVERED.value)
        m2 = next(i for i in payload["open_items"] if i["message_id"] == "m2")
        self.assertTrue(m2["read"] and not m2["completed"])
        self.assertEqual([i["message_id"] for i in payload["closed_items"]], ["m4"])
        self.assertTrue(any("delivered" in n and "completed" in n for n in payload["notes"]))

    def test_cancel_and_deferral_update_by_evidence(self):
        messages = [
            msg("m1", "@fortuna 请周五提交方案", minute=1),
            msg("m2", "取消刚才的提交", sender="bob", minute=2,
                extra={"quote": {"message_id": "m1"}}),
            msg("m3", "@fortuna 请周六交表", minute=3),
            msg("m4", "延期到下周", sender="bob", minute=4,
                extra={"quote": {"message_id": "m3"}}),
        ]
        payload = engine(messages).list_open_items()
        open_ids = [i["message_id"] for i in payload["open_items"] if i.get("kind") == "message"]
        self.assertIn("m1", open_ids)
        self.assertIn("m3", open_ids)
        self.assertNotIn("m2", open_ids)  # 取消消息本身不是待办

        cancelled = [i for i in payload["closed_items"] if i.get("kind") == "topic" and i["status"] == "cancelled"]
        self.assertEqual(len(cancelled), 1)
        self.assertEqual(cancelled[0]["evidence_ids"], ["m1", "m2"])
        self.assertTrue(any("cancelled by bob" in c for c in cancelled[0]["changes"]))
        self.assertIn("m2", cancelled[0]["history"])

        delayed = [i for i in payload["open_items"] if i.get("kind") == "topic" and i["status"] == "delayed"]
        self.assertEqual(len(delayed), 1)
        self.assertEqual(delayed[0]["evidence_ids"], ["m3", "m4"])
        self.assertTrue(any("delayed by bob" in c for c in delayed[0]["changes"]))
        self.assertTrue(any("取消" in n and "延期" in n for n in payload["notes"]))


class PersonRecallTests(unittest.TestCase):
    def test_recall_carries_claims_and_message_evidence(self):
        messages = [
            msg("m1", "@fortuna 我会处理发布", minute=1),
            msg("m2", "周末去露营", chat="g2", minute=2),
            msg("m3", "随便聊天", sender="bob", minute=3),
        ]
        memory = MemoryStore()
        memory.get_or_create("alice", "alice").add_claim(
            "explicit_statement", "愿意处理发布", ["m1"], observed_at="2026-11-26T09:01:00+08:00", confidence=0.9,
        )
        payload = engine(messages, memory=memory).person_recall("alice")
        self.assertEqual(payload["query"], "alice")
        self.assertEqual(payload["subject_ids"], ["alice"])
        self.assertEqual(len(payload["facts"]), 1)
        self.assertEqual(payload["facts"][0]["text"], "愿意处理发布")
        self.assertEqual(payload["facts"][0]["evidence_ids"], ["m1"])
        ids = [i["message_id"] for i in payload["NOW"] + payload["LATER"]]
        self.assertEqual(set(ids), {"m1", "m2"})
        for item in payload["NOW"] + payload["LATER"]:
            self.assertEqual(item["speaker"]["display_name"], "alice")
            self.assertEqual(item["source"], "synthetic_fixture")
        self.assertFalse(any(f["message_id"] == "m3" for f in payload["NOW"] + payload["LATER"]))

    def test_interest_candidate_never_promoted_to_fact(self):
        messages = [msg("m1", "最近对露营感兴趣", minute=1)]
        memory = MemoryStore()
        memory.get_or_create("alice", "alice").add_claim("explicit_statement", "会看方案", ["m1"], confidence=0.9)
        eng = engine(messages, cfg=config(interest_candidates=["露营"]), memory=memory)
        payload = eng.person_recall("alice")
        self.assertEqual(len(payload["candidates"]), 1)
        candidate = payload["candidates"][0]
        self.assertEqual(candidate["name"], "露营")
        self.assertFalse(candidate["auto_promoted"])
        self.assertEqual(candidate["status"], "candidate")
        self.assertEqual(candidate["evidence_ids"], ["m1"])
        self.assertTrue(all("露营" not in c["text"] for c in payload["facts"]))
        self.assertTrue(all(c["status"] == "candidate" and not c["auto_promoted"]
                            for c in payload["candidates"]))
        # 多次回查不得把候选写进记忆层。
        eng.person_recall("alice")
        self.assertEqual(len(memory.query_person("alice").query()), 1)
        self.assertTrue(all(c["status"] == "candidate" for c in payload["candidates"]))

    def test_cross_group_same_person_requires_user_confirmation(self):
        messages = [
            msg("m1", "大家好", sender="alice", name="阿梨", chat="g1", minute=1),
            msg("m2", "我也在群里", sender="alice-g2", name="阿梨", chat="g2", minute=2),
        ]
        unconfirmed = engine(messages).person_recall("阿梨")
        self.assertEqual(len(unconfirmed["links"]), 1)
        self.assertEqual(unconfirmed["links"][0]["status"], "unconfirmed")
        self.assertFalse(unconfirmed["links"][0]["merged"])
        self.assertEqual(set(unconfirmed["links"][0]["subject_ids"]), {"alice", "alice-g2"})

        confirmed_cfg = config(person_links=[{
            "subject_ids": ["alice", "alice-g2"], "confirmed_by_user": True,
        }])
        confirmed = engine(messages, cfg=confirmed_cfg).person_recall("阿梨")
        self.assertEqual(len(confirmed["links"]), 1)
        self.assertEqual(confirmed["links"][0]["status"], "confirmed_by_user")
        self.assertTrue(confirmed["links"][0]["merged"])
        self.assertEqual(confirmed["links"][0]["evidence_ids"], ["m1", "m2"])
        recall_ids = {i["message_id"] for i in confirmed["NOW"] + confirmed["LATER"]}
        self.assertEqual(recall_ids, {"m1", "m2"})

    def test_person_recall_requires_a_query(self):
        with self.assertRaises(ValueError):
            engine([msg("m1", "你好")]).person_recall("   ")


class ConfigTemplateTests(unittest.TestCase):
    def test_template_values_are_all_placeholders(self):
        path = ROOT / "config.offline-commands.example.yaml"
        data = load_text_config(path.read_text(encoding="utf-8"), ".yaml")
        offline = data["offline_commands"]
        for key in (
            "authorized_chats", "interest_candidates", "important_contacts", "quiet_hours", "person_links",
        ):
            self.assertEqual(offline[key], [], key)
        self.assertEqual(offline["authorized_range"], {"from": "", "until": ""})
        self.assertEqual(offline["summary_time"], "")
        self.assertEqual(offline["brief_channel"], "")
        self.assertEqual(set(data), {"offline_commands"})

    def test_defaults_have_no_real_channel_or_schedule(self):
        offline = DEFAULTS["offline_commands"]
        self.assertEqual(offline["brief_channel"], "")
        self.assertEqual(offline["summary_time"], "")
        self.assertEqual(offline["person_links"], [])

    def test_user_config_normalizes_offline_lists(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({
                "me": {"ids": ["owner"], "names": ["fortuna"]},
                "offline_commands": {
                    "interest_candidates": "摄影", "authorized_chats": "示例群",
                    "summary_time": "", "brief_channel": "",
                },
            }), encoding="utf-8")
            cfg = load_config(str(path))
            offline = cfg["offline_commands"]
            self.assertEqual(offline["interest_candidates"], ["摄影"])
            self.assertEqual(offline["authorized_chats"], ["示例群"])
            self.assertEqual(offline["quiet_hours"], [])
            self.assertEqual(offline["authorized_range"], {"from": "", "until": ""})


class CLITests(unittest.TestCase):
    def _run(self, action, *, extra=(), as_json=True):
        import contextlib
        import io

        out = io.StringIO()
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({
                "timezone": "Asia/Shanghai",
                "me": {"ids": ["qq-owner"], "names": ["fortuna"]},
                "intelligence": {"trusted_contact_ids": []},
            }), encoding="utf-8")
            argv = [
                "ask", action, "--config", str(path),
                "--source-qq-jsonl", str(ROOT / "examples" / "qq-neutral.jsonl"),
                "--chats", "合成情报群,合成私聊", "--date", "2026-11-26",
                "--now", "2026-11-27T08:00:00+08:00", *extra,
            ]
            if as_json:
                argv.append("--json")
            with contextlib.redirect_stdout(out):
                code = main(argv)
            return code, out.getvalue()

    def test_all_four_actions_run_offline_from_synthetic_export(self):
        expected = {
            "today": "summarize_today", "mine": "only_related_to_me",
            "open": "list_open_items", "person": "person_recall",
        }
        for action, command in expected.items():
            with self.subTest(action=action):
                extra = ["--name", "阿梨"] if action == "person" else []
                code, text = self._run(action, extra=extra)
                self.assertEqual(code, 0)
                payload = json.loads(text)
                self.assertEqual(payload["command"], command)
                self.assertEqual(payload["mode"], "offline")
                self.assertTrue(payload["not_a_live_feed"])
                self.assertIn("states", payload)
                self.assertIn("evidence", payload)
                self.assertTrue(all("message_id" in i for i in payload["NOW"] + payload["LATER"]))
        code, text = self._run("today", as_json=False)
        self.assertEqual(code, 0)
        self.assertIn("总结今天", text)
        self.assertIn("离线快照", text)

    def test_person_action_requires_name(self):
        code, _text = self._run("person")
        self.assertNotEqual(code, 0)


if __name__ == "__main__":
    unittest.main()
