"""relay 命令的合成测试：只处理显式传入的文本，不读真实聊天库。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wechat_summary.config import DEFAULTS, deep_merge  # noqa: E402
from wechat_summary.errors import WSError  # noqa: E402
from wechat_summary.relay import build_relay, write_relay  # noqa: E402
from wechat_summary.sources import open_source  # noqa: E402

TZ = timezone(timedelta(hours=8))


def config(**over):
    base = deep_merge(DEFAULTS, {"me": {"ids": ["u-owner"], "names": ["fortuna"]}})
    return deep_merge(base, dict(over))


def build(text: str, **over):
    values = dict(tz=TZ, source_ref="paste.txt")
    values.update(over)
    return build_relay(text, **values)


class RelayParseTests(unittest.TestCase):
    def test_minimal_pipe_lines_with_ids_and_addressee(self):
        text = (
            "测试群 | 阿梨 | 2026-11-27 13:20:00 | @fortuna 请今天确认 | id=evt-1 uid=u-alice\n"
            "测试群 | Bob | 2026-11-27 13:21:00 | 普通闲聊 | id=evt-2 uid=u-bob\n"
        )
        result = build(text, owner_names=["fortuna"])
        self.assertEqual(result.accepted, 2)
        self.assertEqual(result.rejected, [])
        messages = [r for r in result.records if r.get("record") == "message"]
        first = messages[0]["extra"]
        self.assertEqual(first["source_kind"], "relay")
        self.assertEqual(first["confidence"], "reported")
        self.assertEqual(first["addressee"], "me")
        self.assertEqual(first["platform_id"], "evt-1")
        self.assertEqual(first["source_ref"], "paste.txt:1")
        self.assertEqual(first["sent_at"], "2026-11-27T13:20:00+08:00")
        self.assertTrue(first["captured_at"])
        self.assertNotEqual(first["sent_at"], first["captured_at"])
        self.assertEqual(messages[1]["extra"]["addressee"], "none")

    def test_txt_inline_and_header_multiline(self):
        text = (
            "[2026-11-27 13:20:00] 阿梨(10001): 第一行正文\n"
            "2026-11-27 13:21:00 阿梨(10001)\n"
            "第二行正文\n"
            "第三行正文\n"
        )
        result = build(text, default_chat="测试群")
        self.assertEqual(result.accepted, 2)
        self.assertEqual(result.rejected, [])
        messages = [r for r in result.records if r.get("record") == "message"]
        self.assertEqual(messages[0]["text"], "第一行正文")
        self.assertEqual(messages[0]["sender_id"], "10001")
        self.assertEqual(messages[1]["text"], "第二行正文\n第三行正文")

    def test_unparseable_lines_are_reported_not_dropped(self):
        text = (
            "测试群 | 阿梨 | 不是时间 | 正文\n"
            "这行没有时间戳也没有竖线\n"
            "测试群 | 阿梨 | source_kind=live_full | 伪装实时\n"
            "2026-11-27 13:22:00 阿梨: 没有群名的 TXT\n"
            "测试群 | 阿梨 | 2026-11-27 13:23:00 | 能解析的一行\n"
        )
        result = build(text)
        self.assertEqual(result.accepted, 1)
        self.assertEqual(len(result.rejected), 4)
        self.assertEqual([r["line_no"] for r in result.rejected], [1, 2, 3, 4])
        self.assertIn("时间无法解析", result.rejected[0]["reason"])
        self.assertIn("错误来源标记", result.rejected[2]["reason"])
        self.assertIn("--chat", result.rejected[3]["reason"])
        self.assertTrue(all(r["reason"] for r in result.rejected))

    def test_same_name_different_people_keep_separate_ids(self):
        text = (
            "测试群 | 阿梨 | 2026-11-27 13:20:00 | 甲说的话 | uid=u-alice-1\n"
            "测试群 | 阿梨 | 2026-11-27 13:21:00 | 乙说的话 | uid=u-alice-2\n"
        )
        result = build(text)
        messages = [r for r in result.records if r.get("record") == "message"]
        self.assertEqual(len({m["sender_id"] for m in messages}), 2)
        self.assertEqual(result.groups[0]["member_count"], 2)

    def test_duplicate_paste_is_dropped_and_audited(self):
        line = "测试群 | 阿梨 | 2026-11-27 13:20:00 | 同一句话 | id=evt-1 uid=u-alice\n"
        result = build(line + line)
        self.assertEqual(result.accepted, 2)
        self.assertEqual(len(result.dropped), 1)
        self.assertEqual(result.to_dict()["counts"]["written_messages"], 1)

    def test_cross_group_same_id_is_not_a_duplicate(self):
        text = (
            "甲群 | 阿梨 | 2026-11-27 13:20:00 | 内容一 | id=evt-same uid=u-a\n"
            "乙群 | 阿梨 | 2026-11-27 13:21:00 | 内容二 | id=evt-same uid=u-a\n"
        )
        result = build(text)
        self.assertEqual(len(result.groups), 2)
        self.assertEqual(result.duplicates, [])
        messages = [r for r in result.records if r.get("record") == "message"]
        self.assertEqual({m["extra"]["platform_id"] for m in messages}, {"evt-same"})
        self.assertEqual(len({m["msg_id"] for m in messages}), 2)  # qq_jsonl 不接受全局重复 ID

    def test_same_hash_different_keys_flagged_and_kept(self):
        text = (
            "甲群 | 阿梨 | 2026-11-27 13:20:00 | 完全相同的正文 | id=evt-a uid=u-a\n"
            "甲群 | 阿梨 | 2026-11-27 13:21:00 | 完全相同的正文 | id=evt-b uid=u-a\n"
        )
        result = build(text)
        self.assertEqual(len(result.duplicates), 1)
        messages = [r for r in result.records if r.get("record") == "message"]
        self.assertEqual(len(messages), 2)
        self.assertEqual(sum(1 for m in messages if m["extra"]["possible_duplicate"]), 1)

    def test_export_source_has_no_capture_clock(self):
        result = build("测试群 | 阿梨 | 2026-11-27 13:20:00 | 导出的一行\n", source_kind="export")
        message = next(r for r in result.records if r.get("record") == "message")
        self.assertEqual(message["extra"]["collection_method"], "user_export")
        self.assertEqual(message["extra"]["source_kind"], "export")
        self.assertIsNone(message["extra"]["captured_at"])
        self.assertEqual(message["extra"]["confidence"], "reported")
        with self.assertRaises(ValueError):
            build("x | y | z | t\n", source_kind="live_full")


class RelayOutputTests(unittest.TestCase):
    def test_roundtrip_through_qq_jsonl_adapter(self):
        text = "测试群 | 阿梨 | 2026-11-27 13:20:00 | 归档后再读 | id=evt-1 uid=u-alice\n"
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "relay.jsonl"
            result = build(text, captured_at="2026-11-27T13:25:00+08:00")
            write_relay(result, out)
            with open_source(config(), source_qq_jsonl=str(out)) as source:
                chats = source.list_chats(include_private=True)
                messages = source.messages(chats[0], datetime(2026, 11, 27, tzinfo=TZ), datetime(2026, 11, 28, tzinfo=TZ))
                self.assertEqual(len(messages), 1)
                self.assertEqual(messages[0].extra["source_kind"], "relay")
                self.assertEqual(messages[0].extra["confidence"], "reported")
                self.assertEqual(messages[0].extra["captured_at"], "2026-11-27T13:25:00+08:00")
                self.assertEqual(messages[0].text, "归档后再读")
            with self.assertRaises(WSError):
                write_relay(result, out)

    def test_cli_stdin_and_no_overwrite(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "paste.jsonl"
            cli = subprocess.run(
                [sys.executable, str(ROOT / "wechat_summary.py"), "relay",
                 "--out", str(out), "--chat", "测试群", "--owner-name", "fortuna", "--json"],
                input="测试群 | 阿梨 | 2026-11-27 13:20:00 | @fortuna 请确认 | id=e1 uid=u-a\n",
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(cli.returncode, 0, cli.stderr)
            payload = json.loads(cli.stdout)
            self.assertEqual(payload["counts"]["accepted_lines"], 1)
            self.assertEqual(payload["counts"]["written_messages"], 1)
            self.assertEqual(payload["source_kind"], "relay")
            self.assertTrue(out.is_file())
            again = subprocess.run(
                [sys.executable, str(ROOT / "wechat_summary.py"), "relay",
                 "--out", str(out), "--json"],
                input="x\n", capture_output=True, text=True,
                encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(again.returncode, 1)
            self.assertIn("output_exists", again.stdout)


if __name__ == "__main__":
    unittest.main()
