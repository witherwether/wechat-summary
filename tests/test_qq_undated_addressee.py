"""窗口无时间戳行不重复计数 + 引用发送者的 addressee 证据口径（合成夹具）。"""
from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_qq_sources import text_body, vi, vb  # noqa: E402

from wechat_summary.config import DEFAULTS, deep_merge  # noqa: E402
from wechat_summary.intelligence import Lane, TriagePolicy  # noqa: E402
from wechat_summary.intelligence.triage import triage_message  # noqa: E402
from wechat_summary.intelligence.coverage import Section, assert_honest  # noqa: E402
from wechat_summary.intelligence.evidence import (  # noqa: E402
    apply_canonical_fields, build_coverage_report, messages_on_day, to_coverage_message,
)
from wechat_summary.models import Message  # noqa: E402
from wechat_summary.sources import open_source  # noqa: E402
from wechat_summary.sources.qq_nt import parse_qq_body  # noqa: E402

TZ = timezone(timedelta(hours=8))
TS = int(datetime(2026, 11, 26, 1, 0, tzinfo=timezone.utc).timestamp())
BASE = datetime.fromtimestamp(TS, timezone.utc).astimezone(TZ)
POLICY = TriagePolicy(
    owner_ids=frozenset({"47403"}), owner_names=frozenset({"fortuna"}),
    trusted_contact_ids=frozenset(), private_chat_ids=frozenset(),
)


def quote_body(uin: int, text: str = "请确认") -> bytes:
    nested = vi(45001, 1) + vi(45002, 1) + vb(45101, "被引用的旧消息")
    segment = (
        vi(45001, 1) + vi(45002, 7) + vi(47402, 100) + vi(47403, uin)
        + vb(47423, nested) + vb(45101, text)
    )
    return vb(40800, segment)


def build_window_fixture(root: Path) -> Path:
    db = root / "synthetic_windows.db"
    con = sqlite3.connect(db)
    con.execute(
        'CREATE TABLE group_msg_table ('
        '"40001" INTEGER, "40003" INTEGER, "40020" TEXT, "40021" TEXT, '
        '"40033" INTEGER, "40050" INTEGER, "40800" BLOB)'
    )
    con.executemany(
        'INSERT INTO group_msg_table ("40001","40003","40020","40021","40033","40050","40800") '
        'VALUES (?,?,?,?,?,?,?)',
        [
            (1, 201, "u-alice", "111", 10002, TS + 10, text_body("窗口一")),
            (2, 202, "u-bob", "111", 10003, TS + 70, text_body("窗口二")),
            (3, 203, "u-carol", "111", 10004, None, text_body("无时间戳一")),
            (4, 204, "u-dave", "111", 10005, 0, text_body("无时间戳二")),
        ],
    )
    con.commit()
    con.close()
    return db


def config(**over):
    base = deep_merge(DEFAULTS, {"me": {"ids": ["47403"], "names": ["fortuna"]}})
    return deep_merge(base, dict(over))


class WindowCountTests(unittest.TestCase):
    def test_adjacent_windows_never_repeat_undated_rows(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = build_window_fixture(Path(tmp))
            with open_source(config(), source_qq_nt=str(db)) as source:
                chat = source.list_chats()[0]
                w1 = (BASE, BASE + timedelta(minutes=1))
                w2 = (BASE + timedelta(minutes=1), BASE + timedelta(minutes=5))
                first = source.messages(chat, *w1)
                second = source.messages(chat, *w2)
                self.assertEqual([m.extra["qq_seq"] for m in first], [201])
                self.assertEqual([m.extra["qq_seq"] for m in second], [202])
                self.assertFalse(any(m.extra.get("sent_time_unknown") for m in first + second))
                # 再查一遍也不增加：分母与窗口次数无关。
                again = source.messages(chat, *w1) + source.messages(chat, *w2)
                self.assertEqual([m.extra["qq_seq"] for m in again], [201, 202])

                undated = source.undated_messages(chat)
                self.assertEqual([m.extra["qq_seq"] for m in undated], [203, 204])
                total = first + second + undated
                self.assertEqual(len(total), source.stats()["messages"])  # 库内真实行数
                undated_gap = next(
                    g for g in source.stats()["gaps"] if g["reason"] == "sent_time_unknown"
                )
                self.assertEqual(undated_gap["count"], len(undated))
                for row in undated:
                    self.assertIsNone(row.extra["sent_at"])
                    self.assertTrue(row.extra["sent_time_unknown"])
                    self.assertTrue(row.extra["captured_at"])
                    self.assertNotEqual(row.extra["sent_at"], row.extra["captured_at"])

                report, _ = build_coverage_report(total, day=BASE.date())
                self.assertEqual(
                    len(messages_on_day([to_coverage_message(m) for m in total], BASE.date())), 2,
                )
                self.assertIn("sent_time_unknown", [g["reason"] for g in report.gaps])
                self.assertEqual(report.groups[chat.id]["coverage"], "unknown")
                with self.assertRaises(AssertionError):
                    assert_honest([Section(
                        title="亲耳听到", claimed="heard",
                        messages=[to_coverage_message(m) for m in undated],
                    )])

    def test_opt_in_emits_undated_at_most_once_per_chat(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = build_window_fixture(Path(tmp))
            with open_source(config(), source_qq_nt=str(db)) as source:
                chat = source.list_chats()[0]
                w1 = (BASE, BASE + timedelta(minutes=1))
                w2 = (BASE + timedelta(minutes=1), BASE + timedelta(minutes=5))
                first = source.messages(chat, *w1, include_undated=True)
                second = source.messages(chat, *w2, include_undated=True)
                self.assertEqual(len(first), 3)
                self.assertEqual(len(second), 1)
                self.assertEqual(len(first + second), source.stats()["messages"])


class AddresseeEvidenceTests(unittest.TestCase):
    def _message(self, text: str, extra: dict) -> Message:
        message = Message(
            msg_id="m-evidence", chat_id="qq-group:111", chat_name="合成群",
            sender_id="u-alice", sender_name="阿梨", timestamp=BASE, type="text",
            text=text, extra=extra,
        )
        apply_canonical_fields(message, owner_ids=["47403"], owner_names=["fortuna"])
        return message

    def test_four_addressee_cases(self):
        kind, text, extra = parse_qq_body(quote_body(47403))
        self.assertEqual((kind, extra["quote"]["sender_uin"]), ("quote", 47403))
        self.assertEqual(extra["quote"]["sender_id"], "47403")
        owner_quote = self._message(text, extra)
        self.assertEqual(owner_quote.extra["addressee"], "me")
        self.assertEqual(triage_message(owner_quote, POLICY).lane, Lane.NOW)

        _kind, other_text, other_extra = parse_qq_body(quote_body(99999, "随便聊聊"))
        other_quote = self._message(other_text, other_extra)
        self.assertEqual(other_quote.extra["addressee"], "other")
        self.assertEqual(triage_message(other_quote, POLICY).lane, Lane.LATER)

        at_all = self._message("@all 请确认", {
            "mentions": [{"uid": "@all", "is_all": True, "name": "all"}],
        })
        self.assertNotEqual(at_all.extra["addressee"], "me")
        self.assertEqual(triage_message(at_all, POLICY).lane, Lane.LATER)

        bare_name = self._message("fortuna 请确认", {})
        self.assertEqual(bare_name.extra["addressee"], "none")
        self.assertNotIn("quote", bare_name.extra)  # 正文裸名不产生任何结构证据
        self.assertEqual(triage_message(bare_name, POLICY).lane, Lane.LATER)

    def test_db_quote_of_owner_uses_47403_without_uid_match(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "synthetic_quotes.db"
            con = sqlite3.connect(db)
            con.execute(
                'CREATE TABLE group_msg_table ('
                '"40001" INTEGER, "40003" INTEGER, "40020" TEXT, "40021" TEXT, '
                '"40033" INTEGER, "40050" INTEGER, "40800" BLOB)'
            )
            con.executemany(
                'INSERT INTO group_msg_table ("40001","40003","40020","40021","40033","40050","40800") '
                'VALUES (?,?,?,?,?,?,?)',
                [
                    (1, 301, "u-owner", "111", 47403, TS, text_body("负责人原文")),
                    (2, 302, "u-alice", "111", 10002, TS + 5, quote_body(47403)),
                ],
            )
            con.commit()
            con.close()
            with open_source(config(), source_qq_nt=str(db)) as source:
                chat = source.list_chats()[0]
                messages = source.messages(chat, BASE, BASE + timedelta(minutes=5))
                quoted = next(m for m in messages if m.extra["qq_seq"] == 302)
                self.assertEqual(quoted.extra["quote"]["sender_id"], "47403")
                self.assertEqual(quoted.extra["addressee"], "me")
                self.assertEqual(triage_message(quoted, POLICY).lane, Lane.NOW)
                # 引用别人（且正文不含请求）不会被当成点名负责人。
                self.assertTrue(all(
                    m.extra["addressee"] != "me"
                    for m in messages if m.extra["qq_seq"] == 301
                ))


if __name__ == "__main__":
    unittest.main()
