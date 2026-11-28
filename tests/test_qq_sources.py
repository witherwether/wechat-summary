from __future__ import annotations

import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wechat_summary.config import DEFAULTS, deep_merge  # noqa: E402
from wechat_summary.errors import WSError  # noqa: E402
from wechat_summary.intelligence import Lane, TriagePolicy, triage_messages  # noqa: E402
from wechat_summary.sources import open_source  # noqa: E402
from wechat_summary.sources.qq_nt import parse_qq_body, pb_fields  # noqa: E402

TZ = timezone(timedelta(hours=8))
TS = int(datetime(2026, 11, 26, 1, 0, tzinfo=timezone.utc).timestamp())


def varint(value: int) -> bytes:
    out = bytearray()
    while value > 0x7F:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    out.append(value)
    return bytes(out)


def vi(number: int, value: int) -> bytes:
    return varint(number << 3) + varint(value)


def vb(number: int, value: str | bytes) -> bytes:
    raw = value.encode("utf-8") if isinstance(value, str) else value
    return varint((number << 3) | 2) + varint(len(raw)) + raw


def text_body(text: str, *, mention_owner=False) -> bytes:
    # L2: 45001 marker, 45002 type, 45101 body, 45102==2 + 45105 mention uid.
    segment = vi(45001, 1) + vi(45002, 1) + vb(45101, text)
    if mention_owner:
        segment += vi(45102, 2) + vb(45105, "u-owner")
    return vb(40800, segment)


def reply_body(text: str) -> bytes:
    nested = vi(45001, 1) + vi(45002, 1) + vb(45101, "周五发版")
    # 47403 is a varint uin; quote body lives in nested 47423, never 47413.
    segment = (
        vi(45001, 1) + vi(45002, 7) + vi(47402, 100) + vi(47403, 10001)
        + vb(47423, nested) + vb(45101, text)
    )
    return vb(40800, segment)


def build_fixture(root: Path) -> tuple[Path, Path]:
    db = root / "synthetic_nt_msg.db"
    con = sqlite3.connect(db)
    con.execute(
        'CREATE TABLE group_msg_table ('
        '"40001" INTEGER, "40003" INTEGER, "40013" INTEGER, "40020" TEXT, "40021" TEXT, '
        '"40033" INTEGER, "40050" INTEGER, "40090" TEXT, "40093" TEXT, "40011" INTEGER, '
        '"40012" INTEGER, "40800" BLOB, "40850" INTEGER, "40100" INTEGER)'
    )
    rows = [
        (1, 100, 1, "u-owner", "123456", 10001, TS, "", "fortuna", 1, 0, text_body("周五发版"), None, 0),
        (2, 101, 0, "u-alice", "123456", 10002, TS + 60, "阿梨", "Alice", 1, 0,
         reply_body("@fortuna 请今天确认"), 100, 1),
        (3, 102, 0, "u-bob", "123456", 10003, TS + 120, "", "Bob", 1, 0, text_body("普通闲聊"), None, 0),
        (4, 103, 0, "u-alice", "123456", 10002, TS + 180, "阿梨", "Alice", 2, 0,
         vb(40800, vi(45002, 3) + vb(45402, "合成方案.pdf")), None, 0),
    ]
    con.executemany("INSERT INTO group_msg_table VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)
    con.commit()
    con.close()
    info = root / "synthetic_group_info.db"
    con = sqlite3.connect(info)
    con.execute('CREATE TABLE group_list ("60001" TEXT, "60007" TEXT)')
    con.execute('INSERT INTO group_list VALUES (?, ?)', ("123456", "合成 NTQQ 群"))
    con.execute('CREATE TABLE group_member3 ("60001" TEXT, "1000" TEXT, "1002" INTEGER, "64003" TEXT, "20002" TEXT)')
    con.executemany("INSERT INTO group_member3 VALUES (?,?,?,?,?)", [
        ("123456", "u-owner", 10001, "", "fortuna"),
        ("123456", "u-alice", 10002, "阿梨", "Alice"),
        ("123456", "u-bob", 10003, "", "Bob"),
    ])
    con.commit()
    con.close()
    return db, info


class ProtobufTests(unittest.TestCase):
    def test_large_field_numbers_and_text(self):
        raw = text_body("合成文本")
        self.assertEqual(next(iter(pb_fields(raw)))[0], 40800)
        kind, text, _extra = parse_qq_body(raw)
        self.assertEqual((kind, text), ("text", "合成文本"))

    def test_reply_file_and_malformed_payload(self):
        kind, text, extra = parse_qq_body(reply_body("请确认"))
        self.assertEqual(kind, "quote")
        self.assertEqual(text, "请确认")
        self.assertEqual(extra["quote"]["text"], "周五发版")
        self.assertEqual(extra["quote"]["sender_uin"], 10001)
        kind, text, _ = parse_qq_body(vb(40800, vi(45002, 3) + vb(45402, "方案.pdf")))
        self.assertEqual(kind, "file")
        self.assertIn("方案.pdf", text)
        kind, text, extra = parse_qq_body(b"\x82\x84\x88\x7d")
        self.assertEqual(kind, "unknown")
        self.assertIn("parse_warning", extra)
        self.assertNotIn("原始二进制", text)


class QqSourceTests(unittest.TestCase):
    def test_nt_plaintext_source_and_triage(self):
        with tempfile.TemporaryDirectory() as tmp:
            db, info = build_fixture(Path(tmp))
            config = deep_merge(DEFAULTS, {"me": {"ids": ["u-owner"], "names": ["fortuna"]}})
            with open_source(config, source_qq_nt=str(db), group_info=str(info)) as source:
                chats = source.list_chats()
                self.assertEqual(len(chats), 1)
                self.assertEqual(chats[0].name, "合成 NTQQ 群")
                self.assertEqual(chats[0].platform, "qq")
                self.assertEqual(chats[0].member_count, 3)
                messages = source.messages(chats[0], datetime(2026, 11, 26, tzinfo=TZ), datetime(2026, 11, 27, tzinfo=TZ))
                self.assertEqual(len(messages), 4)
                self.assertEqual(messages[1].type, "quote")
                self.assertEqual(messages[1].sender_name, "阿梨")
                self.assertEqual(messages[3].type, "file")
                self.assertTrue(all(m.extra["collection_method"] == "ntqq_plaintext_copy" for m in messages))
                results = triage_messages(messages, TriagePolicy.from_config(config))
                self.assertEqual([r.lane for r in results].count(Lane.NOW), 1)
                self.assertEqual(results[1].lane, Lane.NOW)
                diagnosis = source.doctor()
                self.assertEqual(diagnosis["messages"], 4)
                self.assertTrue(any("不取钥" in warning for warning in diagnosis["warnings"]))

    def test_nt_rejects_encrypted_or_unknown_schema(self):
        with tempfile.TemporaryDirectory() as tmp:
            encrypted = Path(tmp) / "encrypted.db"
            encrypted.write_bytes(b"not a sqlite database")
            with self.assertRaises(WSError) as ctx:
                open_source(DEFAULTS, source_qq_nt=str(encrypted), allow_real=True)
            self.assertEqual(ctx.exception.code, "database_unreadable")
            unknown = Path(tmp) / "unknown.db"
            con = sqlite3.connect(unknown)
            con.execute("CREATE TABLE group_msg_table (wrong_column TEXT)")
            con.close()
            with self.assertRaises(WSError) as ctx:
                open_source(DEFAULTS, source_qq_nt=str(unknown), allow_real=True)
            self.assertEqual(ctx.exception.code, "schema_unrecognized")

    def test_neutral_jsonl_source_scope(self):
        fixture = ROOT / "examples" / "qq-neutral.jsonl"
        config = deep_merge(DEFAULTS, {"me": {"ids": ["qq-owner"], "names": ["fortuna"]}})
        with open_source(config, source_qq_jsonl=str(fixture)) as source:
            self.assertEqual(len(source.list_chats()), 1)
            chats = source.list_chats(include_private=True)
            self.assertEqual({c.kind for c in chats}, {"group", "private"})
            self.assertTrue(all(c.platform == "qq" for c in chats))
            group = next(c for c in chats if c.kind == "group")
            messages = source.messages(group, datetime(2026, 11, 26, tzinfo=TZ), datetime(2026, 11, 27, tzinfo=TZ))
            self.assertEqual(len(messages), 3)
            self.assertEqual(messages[0].sender_name, "阿梨")
            self.assertTrue(all(m.extra["evidence_quality"] == "reported" for m in messages))
            self.assertTrue(any("不代表" in w for w in source.doctor()["warnings"]))
        with tempfile.TemporaryDirectory() as tmp:
            duplicate = Path(tmp) / "duplicate.jsonl"
            duplicate.write_text(
                '{"record":"message","id":"same","chat_id":"g1","sender_id":"a","timestamp":1760000000}\n'
                '{"record":"message","id":"same","chat_id":"g2","sender_id":"b","timestamp":1760000001}\n',
                encoding="utf-8",
            )
            with open_source(DEFAULTS, source_qq_jsonl=str(duplicate)) as source:
                with self.assertRaises(WSError):
                    source.list_chats(include_private=True)


if __name__ == "__main__":
    unittest.main()
