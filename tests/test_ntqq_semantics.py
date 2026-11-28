"""ntqq_db 语义与仅统计路径的合成测试：不读真实聊天库。"""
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
from wechat_summary.errors import WSError  # noqa: E402
from wechat_summary.intelligence.coverage import Section, assert_honest, coverage  # noqa: E402
from wechat_summary.intelligence.evidence import (  # noqa: E402
    build_coverage_report, messages_on_day, to_coverage_message,
)
from wechat_summary.sources import open_source  # noqa: E402

TZ = timezone(timedelta(hours=8))
TS = int(datetime(2026, 11, 26, 1, 0, tzinfo=timezone.utc).timestamp())
DAY = datetime(2026, 11, 26, tzinfo=TZ)


def build_fixture(root: Path) -> Path:
    db = root / "synthetic_nt_msg.db"
    con = sqlite3.connect(db)
    con.execute(
        'CREATE TABLE group_msg_table ('
        '"40001" INTEGER, "40003" INTEGER, "40013" INTEGER, "40020" TEXT, "40021" TEXT, '
        '"40033" INTEGER, "40050" INTEGER, "40090" TEXT, "40093" TEXT, "40011" INTEGER, '
        '"40012" INTEGER, "40800" BLOB, "40850" INTEGER, "40100" INTEGER)'
    )
    rows = [
        (1, 100, 1, "u-alice", "111", 10001, TS, "", "阿梨", 1, 0, text_body("甲说的话"), None, 0),
        (2, 101, 0, "u-bob", "111", 10002, TS + 60, "", "阿梨", 1, 0, text_body("乙说的话"), None, 0),
        (1, 100, 0, "u-alice", "222", 10001, TS + 120, "", "阿梨", 1, 0, text_body("跨群同 ID"), None, 0),
        (4, 102, 0, "u-carol", "111", 10003, 0, "", " Carol ", 1, 0, text_body("没有数据库时间"), None, 0),
    ]
    con.executemany("INSERT INTO group_msg_table VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    return db


def config(**over):
    base = deep_merge(DEFAULTS, {"me": {"ids": ["u-owner"], "names": ["fortuna"]}})
    return deep_merge(base, dict(over))


class NtqqSemanticsTests(unittest.TestCase):
    def test_canonical_fields_observed_rowid_and_clocks(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = build_fixture(Path(tmp))
            with open_source(config(), source_qq_nt=str(db), stats_only=True) as source:
                chats = {c.id: c for c in source.list_chats()}
                messages = source.messages(chats["qq-group:111"], DAY, DAY + timedelta(days=1))
                self.assertEqual(len(messages), 2)  # 无时间戳行不属于任何窗口
                first = next(m for m in messages if m.extra.get("qq_seq") == 100).extra
                self.assertEqual(first["source_kind"], "ntqq_db")
                self.assertEqual(first["confidence"], "observed")
                self.assertIn("rowid:", first["source_ref"])
                self.assertTrue(first["captured_at"])
                self.assertEqual(first["sent_at"], "2026-11-26T09:00:00+08:00")
                self.assertNotEqual(first["sent_at"], first["captured_at"])
                undated_rows = source.undated_messages(chats["qq-group:111"])
                self.assertEqual(len(undated_rows), 1)
                undated = undated_rows[0]
                self.assertEqual(undated.extra.get("qq_seq"), 102)
                self.assertIsNone(undated.extra["sent_at"])
                self.assertTrue(undated.extra["sent_time_unknown"])
                self.assertTrue(undated.extra["captured_at"])  # 绝不用 captured_at 冒充 sent_at

    def test_same_name_different_people_and_cross_group_id(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = build_fixture(Path(tmp))
            with open_source(config(), source_qq_nt=str(db), stats_only=True) as source:
                chats = {c.id: c for c in source.list_chats()}
                group = source.messages(chats["qq-group:111"], DAY, DAY + timedelta(days=1))
                self.assertEqual(
                    {m.sender_id for m in group if m.sender_name == "阿梨"},
                    {"u-alice", "u-bob"},
                )
                other = source.messages(chats["qq-group:222"], DAY, DAY + timedelta(days=1))
                dated = next(m for m in group if m.extra.get("qq_seq") == 100)
                cross = next(m for m in other if m.extra.get("qq_seq") == 100)
                self.assertEqual(dated.server_id, cross.server_id)  # 同平台消息 ID
                self.assertNotEqual(dated.msg_id, cross.msg_id)  # 不同群不合并

    def test_undated_rows_are_gaps_not_denominator(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = build_fixture(Path(tmp))
            with open_source(config(), source_qq_nt=str(db), stats_only=True) as source:
                chats = source.list_chats()
                messages = [m for c in chats for m in source.messages(c, DAY, DAY + timedelta(days=1))]
                # 无时间戳行单独取一桶；与窗口结果合起来才是库内真实行数。
                messages.extend(source.undated_messages(chats[0]))
                covs = [to_coverage_message(m) for m in messages]
                self.assertEqual(len(messages_on_day(covs, DAY.date())), 3)
                report, _ = build_coverage_report(messages, day=DAY.date(), sent_counts={"qq-group:111": 99})
                self.assertIn("sent_time_unknown", [g["reason"] for g in report.gaps])
                self.assertEqual(report.groups["qq-group:111"]["sent"], None)
                self.assertEqual(report.groups["qq-group:111"]["coverage"], "unknown")

    def test_stats_only_does_not_export_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = build_fixture(Path(tmp))
            with open_source(config(), source_qq_nt=str(db), stats_only=True) as source:
                stats = source.stats()
                self.assertFalse(stats["text_exported"])
                self.assertEqual(stats["table_counts"]["group_msg_table"], 4)
                self.assertIn("group_msg_table", stats["table_schema"])
                self.assertEqual(stats["undated_messages"], 1)
                self.assertTrue(stats["gaps"])
                diagnosis = source.doctor()
                self.assertEqual(diagnosis["stats"], stats)
                chats = source.list_chats()
                messages = [m for c in chats for m in source.messages(c, DAY, DAY + timedelta(days=1))]
                messages.extend(source.undated_messages(chats[0]))
                self.assertTrue(messages)
                self.assertTrue(all(m.text == "" for m in messages))
                self.assertTrue(all(m.extra.get("text_redacted") for m in messages))

    def test_encrypted_page_and_real_path_guard(self):
        with tempfile.TemporaryDirectory() as tmp:
            encrypted = Path(tmp) / "synthetic_encrypted.db"
            encrypted.write_bytes(b"not a sqlite database")
            with self.assertRaises(WSError) as ctx:
                open_source(config(), source_qq_nt=str(encrypted), stats_only=True)
            self.assertEqual(ctx.exception.code, "database_unreadable")
            real = Path(tmp) / "nt_msg.db"
            real.write_bytes(b"SQLite format 3\x00" + b"\x00" * 64)
            with self.assertRaises(WSError) as ctx:
                open_source(config(), source_qq_nt=str(real), stats_only=True)
            self.assertEqual(ctx.exception.code, "real_db_not_authorized")

    def test_observed_row_rejected_only_in_heard_section(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = build_fixture(Path(tmp))
            with open_source(config(), source_qq_nt=str(db), stats_only=True) as source:
                chats = source.list_chats()
                rows = source.messages(chats[0], DAY, DAY + timedelta(days=1))
                row = next(m for m in rows if m.extra.get("qq_seq") == 100)
                observed = to_coverage_message(row)
                self.assertEqual(observed.confidence, "observed")
                self.assertEqual(observed.source_kind, "ntqq_db")
                with self.assertRaises(AssertionError):
                    assert_honest([Section(title="亲耳听到", claimed="heard", messages=[observed])])
                self.assertIsNone(assert_honest([
                    Section(title="实测", claimed="observed", messages=[observed]),
                ]))
                self.assertIsNone(assert_honest([
                    Section(title="LATER｜留待后续摘要", claimed="reported", messages=[observed]),
                ]))
                self.assertEqual(coverage("qq-group:111", DAY.date(), 1, 10, "ntqq_db"), "unknown")


if __name__ == "__main__":
    unittest.main()
