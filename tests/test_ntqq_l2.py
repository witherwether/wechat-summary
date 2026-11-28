"""按实测 L2 结构验证 NTQQ 适配器；只用合成的 40800 夹具，不含真实正文。"""
from __future__ import annotations

import json
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_qq_sources import vi, vb  # noqa: E402

from wechat_summary.config import DEFAULTS, deep_merge  # noqa: E402
from wechat_summary.intelligence import build_private_brief  # noqa: E402
from wechat_summary.intelligence.coverage import Section, assert_honest, coverage  # noqa: E402
from wechat_summary.intelligence.evidence import to_coverage_message  # noqa: E402
from wechat_summary.sources import open_source  # noqa: E402
from wechat_summary.sources.qq_nt import parse_qq_body  # noqa: E402
from wechat_summary.window import compute_window  # noqa: E402

TZ = timezone(timedelta(hours=8))
MANIFEST = ROOT / "tests" / "fixtures" / "fixtures_manifest.json"
SINCE = datetime(2026, 11, 26, tzinfo=TZ)
UNTIL = datetime(2026, 11, 27, tzinfo=TZ)


def config(**over):
    base = deep_merge(DEFAULTS, {"me": {"ids": ["u_0123456789abcdef0123"], "names": ["fortuna"]}})
    return deep_merge(base, dict(over))


class L2FixtureTests(unittest.TestCase):
    """从受版本控制的 manifest 现场生成合成库；不依赖被 .gitignore 排除的 .db。"""

    @classmethod
    def setUpClass(cls):
        cls._tmp = tempfile.TemporaryDirectory()
        root = Path(cls._tmp.name)
        manifest = json.loads(MANIFEST.read_text(encoding="utf-8"))
        cls.DB = root / "synthetic_nt_msg_l2.db"
        con = sqlite3.connect(cls.DB)
        con.execute(
            'CREATE TABLE group_msg_table ('
            '"40001" INTEGER, "40003" INTEGER, "40013" INTEGER, "40020" TEXT, "40021" TEXT, '
            '"40033" INTEGER, "40050" INTEGER, "40090" TEXT, "40093" TEXT, "40011" INTEGER, '
            '"40012" INTEGER, "40800" BLOB, "40850" INTEGER, "40100" INTEGER)'
        )
        rows = []
        for item in manifest["messages"]:
            stamp = int(datetime.fromisoformat(item["sent_at"]).timestamp())
            rows.append((
                int(item["rowid"]), int(item["seq"]), 1,
                item["sender_uid"], manifest["group"], int(item["sender_uin"]),
                stamp, "", "", item["outer_type_40011"], 0,
                bytes.fromhex(item["body_40800_hex"]), None, item["at_flag_40100"],
            ))
        con.executemany(
            'INSERT INTO group_msg_table (rowid, "40001", "40003", "40013", "40020", "40021", '
            '"40033", "40050", "40090", "40093", "40011", "40012", "40800", "40850", "40100") '
            'VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            [(r[0], r[0], *r[1:]) for r in rows],  # rowid == manifest rowid
        )
        con.commit()
        con.close()
        cls.GROUP_INFO = root / "synthetic_group_info_l2.db"
        con = sqlite3.connect(cls.GROUP_INFO)
        con.execute('CREATE TABLE group_list ("60001" TEXT, "60007" TEXT)')
        con.execute("INSERT INTO group_list VALUES (?, ?)", (manifest["group"], "合成 L2 群"))
        con.execute(
            'CREATE TABLE group_member3 ("60001" TEXT, "1000" TEXT, "1002" INTEGER, "64003" TEXT, "20002" TEXT)'
        )
        for index, uid in enumerate(sorted({m["sender_uid"] for m in manifest["messages"]})):
            con.execute(
                "INSERT INTO group_member3 VALUES (?,?,?,?,?)",
                (manifest["group"], uid, 10000 + index, "", "合成成员"),
            )
        con.commit()
        con.close()

    @classmethod
    def tearDownClass(cls):
        cls._tmp.cleanup()

    def test_three_synthetic_messages_text_quote_mention(self):
        with open_source(config(), source_qq_nt=str(self.DB), group_info=str(self.GROUP_INFO)) as source:
            chats = source.list_chats()
            self.assertEqual(len(chats), 1)
            messages = source.messages(chats[0], SINCE, UNTIL)
            self.assertEqual(len(messages), 3)
            by_rowid = {m.extra["source_ref"].rsplit(":", 1)[-1]: m for m in messages}
            self.assertEqual(set(by_rowid), {"990001", "990002", "990003"})
            text = by_rowid["990001"]
            self.assertEqual(text.type, "text")
            self.assertTrue(text.text.startswith("周五发版"))
            quoted = by_rowid["990002"]
            self.assertEqual(quoted.type, "quote")
            self.assertEqual(quoted.extra["quote"]["seq"], 100)
            self.assertEqual(quoted.extra["quote"]["sender_uin"], 10001)  # varint, not uid string
            self.assertTrue(quoted.extra["quote"]["text"].startswith("周五发版"))
            self.assertNotIn("47413", str(quoted.extra))
            self.assertNotIn("45300", str(quoted.extra))
            mentioned = by_rowid["990003"]
            self.assertEqual(mentioned.type, "text")
            self.assertEqual(
                mentioned.extra["mentions"][0]["uid"], "u_0123456789abcdef0123",
            )
            self.assertEqual(mentioned.extra["confidence"], "observed")
            self.assertEqual(mentioned.extra["source_kind"], "ntqq_db")
            self.assertNotEqual(mentioned.extra["sent_at"], mentioned.extra["captured_at"])

    def test_observed_never_supports_heard_and_coverage_unknown(self):
        with open_source(config(), source_qq_nt=str(self.DB), group_info=str(self.GROUP_INFO)) as source:
            chats = source.list_chats()
            row = source.messages(chats[0], SINCE, UNTIL)[0]
            observed = to_coverage_message(row)
            self.assertEqual(observed.confidence, "observed")
            with self.assertRaises(AssertionError):
                assert_honest([Section(title="亲耳听到", claimed="heard", messages=[observed])])
            self.assertIsNone(assert_honest([
                Section(title="实测", claimed="observed", messages=[observed]),
            ]))
            self.assertEqual(coverage("qq-group:999000111", SINCE.date(), 1, 10, "ntqq_db"), "unknown")


class L2EdgeCaseTests(unittest.TestCase):
    @staticmethod
    def _empty_text_body() -> bytes:
        # type=1 但没有 45101：不能抛 KeyError。
        return vb(40800, vi(45001, 1) + vi(45002, 1))

    def test_missing_body_is_warning_not_keyerror(self):
        kind, text, extra = parse_qq_body(self._empty_text_body())
        self.assertEqual(kind, "text")
        self.assertEqual(text, "")
        self.assertIn("body_missing", extra["warnings"])

    def test_no_sender_row_is_system_and_not_profiled(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = Path(tmp) / "synthetic_no_sender.db"
            con = sqlite3.connect(db)
            con.execute(
                'CREATE TABLE group_msg_table ('
                '"40001" INTEGER, "40003" INTEGER, "40020" TEXT, "40021" TEXT, '
                '"40033" INTEGER, "40050" INTEGER, "40800" BLOB, "40011" INTEGER)'
            )
            stamp = int(SINCE.timestamp())
            con.executemany(
                'INSERT INTO group_msg_table VALUES (?,?,?,?,?,?,?,?)',
                [
                    (1, 10, "u-a", "777", 10001, stamp, vb(40800, vi(45002, 1) + vb(45101, "有人说的")), 2),
                    (2, 11, "", "777", 0, stamp + 1, vb(40800, vi(45002, 1) + vb(45101, "系统通知")), 5),
                ],
            )
            con.commit()
            con.close()
            with open_source(config(), source_qq_nt=str(db)) as source:
                chat = source.list_chats()[0]
                messages = source.messages(chat, SINCE, UNTIL)
                self.assertEqual(len(messages), 2)
                system = messages[1]
                self.assertEqual(system.type, "system")
                self.assertEqual(system.sender_id, "")
                self.assertEqual(system.sender_name, "系统消息")
                self.assertTrue(system.extra["sender_unknown"])
                self.assertTrue(system.extra["exclude_from_profiles"])
                window = compute_window(
                    "daily", tz=TZ, tz_name="Asia/Shanghai", date_text="2026-11-26",
                    now=datetime(2026, 11, 27, 8, tzinfo=TZ),
                )
                brief = build_private_brief(
                    config(), chats=[chat], messages=messages, window=window,
                    generated_at=datetime(2026, 11, 27, 8, tzinfo=TZ),
                )
                self.assertEqual([p.speaker.id for p in brief.profiles], ["u-a"])


if __name__ == "__main__":
    unittest.main()
