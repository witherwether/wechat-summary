"""coverage.py / assert_honest 的集成测试：全部合成数据，不读真实聊天库、不联网。"""
from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from test_qq_sources import varint, vb, vi  # noqa: E402

from wechat_summary.config import DEFAULTS, deep_merge  # noqa: E402
from wechat_summary.intelligence.coverage import (  # noqa: E402
    ALLOWED_CLAIM, CONFIDENCE_ORDER, Message as CoverageMessage, Section, assert_honest,
    coverage, merge_messages, messages_on_day, worst_confidence,
)
from wechat_summary.intelligence.evidence import (  # noqa: E402
    apply_canonical_fields, build_coverage_report, claim_from_title,
    sections_for_output, source_kind_for_method, to_coverage_message,
)
from wechat_summary.sources import open_source  # noqa: E402
from wechat_summary.window import compute_window  # noqa: E402

TZ = timezone(timedelta(hours=8))
DAY = datetime(2026, 11, 26, tzinfo=TZ)
FIXTURE = ROOT / "examples" / "qq-neutral.jsonl"
OFFICIAL_FIXTURE = ROOT / "examples" / "qq-official-events.jsonl"
SINCE = datetime(2026, 11, 25, tzinfo=TZ)
UNTIL = datetime(2026, 11, 27, tzinfo=TZ)


def config(**over):
    base = deep_merge(DEFAULTS, {"me": {"ids": ["qq-owner", "openid-owner"], "names": ["fortuna"]}})
    return deep_merge(base, over)


def window():
    return compute_window(
        "daily", tz=TZ, tz_name="Asia/Shanghai", date_text="2026-11-26",
        now=datetime(2026, 11, 27, 8, tzinfo=TZ),
    )


def nt_text_body(text: str) -> bytes:
    return vb(40800, vi(45002, 1) + vb(45101, text))


def build_nt_fixture(root: Path) -> Path:
    db = root / "synthetic_nt_msg.db"
    con = sqlite3.connect(db)
    con.execute(
        'CREATE TABLE group_msg_table ('
        '"40001" INTEGER, "40003" INTEGER, "40020" TEXT, "40021" TEXT, '
        '"40033" INTEGER, "40050" INTEGER, "40100" INTEGER, "40800" BLOB)'
    )
    stamp = int(DAY.timestamp())
    con.execute(
        'INSERT INTO group_msg_table VALUES (?,?,?,?,?,?,?,?)',
        (1, 201, "u-alice", "123456", 10002, stamp + 60, 0, nt_text_body("同一句话跨来源")),
    )
    con.commit()
    con.close()
    return db


class FieldMappingTests(unittest.TestCase):
    def test_live_at_never_becomes_live_full(self):
        self.assertEqual(source_kind_for_method("live_at"), ("live_at", False))
        self.assertEqual(source_kind_for_method("live_at", declared="live_full"), ("live_at", True))
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "live-at.jsonl"
            path.write_text(json.dumps({
                "record": "message", "id": "la-1", "chat_id": "g-live-at",
                "sender_id": "u-a", "timestamp": "2026-11-26T09:00:00+08:00",
                "message_type": "text", "text": "只收到 @ 的现场旁听",
                "extra": {"collection_method": "live_at", "source_kind": "live_full"},
            }, ensure_ascii=False) + "\n", encoding="utf-8")
            with open_source(config(), source_qq_jsonl=str(path)) as source:
                chats = source.list_chats(include_private=True)
                messages = source.messages(chats[0], SINCE, UNTIL)
                self.assertEqual(messages[0].extra["source_kind"], "live_at")
                self.assertTrue(messages[0].extra["source_kind_conflict"])
                report, _ = build_coverage_report(messages, day=DAY.date(), sent_counts={"g-live-at": 99})
                item = report.groups["g-live-at"]
                self.assertEqual(item["source_kind"], "live_at")
                self.assertEqual(item["coverage"], "unknown")
                self.assertEqual(item["sent"], None)
        self.assertEqual(coverage("g", DAY.date(), heard=1, sent=10, source_kind="live_at"), "unknown")

    def test_missing_confidence_defaults_to_reported_in_all_three_adapters(self):
        with open_source(config(), source_qq_jsonl=str(FIXTURE)) as source:
            chats = source.list_chats(include_private=True)
            msgs = [m for c in chats for m in source.messages(c, SINCE, UNTIL)]
            self.assertTrue(msgs)
            self.assertTrue(all(m.extra["confidence"] == "reported" for m in msgs))
            self.assertTrue(all(m.extra["confidence_source"] == "default_fail_closed" for m in msgs))
            self.assertTrue(all(m.extra["collection_method"] == "user_export" for m in msgs))
            self.assertTrue(all(m.extra["source_kind"] == "export" for m in msgs))
            self.assertTrue(all(m.extra["evidence_quality"] == "reported" for m in msgs))
        with open_source(config(), source_qq_official_events=str(OFFICIAL_FIXTURE)) as source:
            chats = source.list_chats()
            msgs = [m for c in chats for m in source.messages(c, SINCE, UNTIL)]
            self.assertTrue(msgs)
            self.assertTrue(all(m.extra["confidence"] == "reported" for m in msgs))
            self.assertTrue(all(m.extra["source_kind"] == "export" for m in msgs))
            self.assertTrue(all(m.extra["event_type"] for m in msgs))  # 旧键保留
        with tempfile.TemporaryDirectory() as tmp:
            db = build_nt_fixture(Path(tmp))
            with open_source(config(), source_qq_nt=str(db)) as source:
                chats = source.list_chats()
                msgs = source.messages(chats[0], SINCE, UNTIL)
                self.assertEqual(len(msgs), 1)
                # 本地库原始行是 observed（不是 heard，也不是转述）；这是显式语义，不是缺失默认。
                self.assertEqual(msgs[0].extra["confidence"], "observed")
                self.assertEqual(msgs[0].extra["source_kind"], "ntqq_db")
                self.assertEqual(msgs[0].extra["collection_method"], "ntqq_plaintext_copy")

    def test_jsonl_preserves_explicit_ntqq_db_provenance(self):
        """JSONL 容器不能把 ntqq_db/observed 降级成 user_export/reported。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "provenance.jsonl"
            lines = [
                {
                    "record": "message", "id": "nt-1", "chat_id": "g-prov", "sender_id": "u-a",
                    "timestamp": "2026-11-26T09:00:00+08:00", "text": "本地库原始行",
                    "extra": {"source_kind": "ntqq_db", "confidence": "observed",
                              "collection_method": "user_export",
                              "captured_at": "2026-11-26T09:05:00+08:00"},
                },
                {
                    "record": "message", "id": "ex-1", "chat_id": "g-prov", "sender_id": "u-b",
                    "timestamp": "2026-11-26T09:01:00+08:00", "text": "普通导出行",
                    "extra": {"captured_at": "2026-11-26T09:06:00+08:00"},
                },
            ]
            payload = "\n".join(json.dumps(x, ensure_ascii=False) for x in lines) + "\n"
            path.write_text(payload, encoding="utf-8")
            with open_source(config(), source_qq_jsonl=str(path)) as source:
                chats = source.list_chats(include_private=True)
                messages = source.messages(chats[0], SINCE, UNTIL)
                by_id = {m.msg_id: m for m in messages}
                self.assertEqual(by_id["nt-1"].extra["source_kind"], "ntqq_db")
                self.assertEqual(by_id["nt-1"].extra["confidence"], "observed")
                self.assertEqual(by_id["nt-1"].extra["evidence_quality"], "observed")
                self.assertEqual(by_id["ex-1"].extra["source_kind"], "export")
                self.assertEqual(by_id["ex-1"].extra["confidence"], "reported")
                self.assertEqual(by_id["ex-1"].extra["confidence_source"], "default_fail_closed")
                report, _ = build_coverage_report(messages, day=DAY.date(), sent_counts={"g-prov": 10})
                self.assertEqual(report.groups["g-prov"]["coverage"], "unknown")
                observed = to_coverage_message(by_id["nt-1"])
                self.assertEqual(observed.confidence, "observed")
                with self.assertRaises(AssertionError):
                    assert_honest([Section(title="亲耳听到", claimed="heard", messages=[observed])])
                self.assertIsNone(assert_honest([
                    Section(title="实测", claimed="observed", messages=[observed]),
                ]))

    def test_explicit_bad_confidence_is_never_promoted(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "bad-conf.jsonl"
            path.write_text(json.dumps({
                "record": "message", "id": "bc-1", "chat_id": "g-bad", "sender_id": "u-a",
                "timestamp": "2026-11-26T09:00:00+08:00", "text": "自称 heard 的导出",
                "extra": {"confidence": "heard_live"},
            }, ensure_ascii=False) + "\n", encoding="utf-8")
            with open_source(config(), source_qq_jsonl=str(path)) as source:
                messages = source.messages(source.list_chats(True)[0], SINCE, UNTIL)
                self.assertEqual(messages[0].extra["confidence"], "reported")

    def test_addressee_mapping_keeps_old_keys(self):
        with open_source(config(), source_qq_jsonl=str(FIXTURE)) as source:
            chats = {c.id: c for c in source.list_chats(include_private=True)}
            msgs = source.messages(chats["qg-demo"], SINCE, UNTIL)
            self.assertEqual(msgs[0].extra["addressee"], "me")
            self.assertTrue(msgs[0].extra["addressed_to_owner"])
            self.assertEqual(msgs[1].extra["addressee"], "none")
        with open_source(config(), source_qq_official_events=str(OFFICIAL_FIXTURE)) as source:
            chats = {c.id: c for c in source.list_chats()}
            msgs = source.messages(chats["openid-group-alpha"], SINCE, UNTIL)
            at_event = [m for m in msgs if m.extra.get("event_type") == "GROUP_AT_MESSAGE_CREATE"]
            self.assertEqual(len(at_event), 1)
            self.assertEqual(at_event[0].extra["addressee"], "me")
            self.assertTrue(at_event[0].extra["addressed_to_bot"])


class DedupeAndCoverageTests(unittest.TestCase):
    def _message(self, **over):
        values = dict(
            msg_id="m1", chat_id="g-1", chat_name="合成群", sender_id="u-a", sender_name="阿梨",
            timestamp=DAY + timedelta(minutes=1), type="text", text="同一句话跨来源",
            extra={"collection_method": "user_export"},
        )
        values.update(over)
        from wechat_summary.models import Message
        return Message(**values)

    def test_cross_source_same_hash_is_flagged_and_kept(self):
        export = self._message(msg_id="export-1")
        relay = self._message(msg_id="relay-1", extra={"collection_method": "relay"})
        apply_canonical_fields(export, source_ref="export.jsonl#1")
        apply_canonical_fields(relay, source_ref="relay.txt#2")
        self.assertEqual(export.extra["source_kind"], "export")
        self.assertEqual(relay.extra["source_kind"], "relay")
        self.assertEqual(export.extra["content_hash"], relay.extra["content_hash"])
        report, merged = build_coverage_report([export, relay], day=DAY.date())
        self.assertEqual(len(merged.messages), 2)
        self.assertEqual(len(merged.duplicates), 1)
        self.assertEqual(len(report.duplicates), 1)
        self.assertEqual(report.dropped, [])
        # 后来的同文消息被标记；首条保留原样，两侧的审计记录都在。
        self.assertFalse(export.extra["possible_duplicate"])
        self.assertTrue(relay.extra["possible_duplicate"])

    def test_same_primary_key_records_the_drop(self):
        first = self._message(msg_id="dup-1")
        second = self._message(msg_id="dup-1")
        apply_canonical_fields(first, source_ref="a#1")
        apply_canonical_fields(second, source_ref="a#2")
        report, merged = build_coverage_report([first, second], day=DAY.date())
        self.assertEqual(len(merged.messages), 1)
        self.assertEqual(len(report.dropped), 1)
        self.assertEqual(report.dropped[0]["kept"][2], "dup-1")

    def test_export_coverage_is_unknown_and_gaps_are_rows(self):
        export = self._message()
        apply_canonical_fields(export, source_ref="export.jsonl#1")
        report, _ = build_coverage_report([export], day=DAY.date(), sent_counts={"g-1": 100})
        item = report.groups["g-1"]
        self.assertEqual(item["coverage"], "unknown")
        self.assertIsNone(item["sent"])
        self.assertEqual(item["worst_confidence"], "reported")
        self.assertIn("not_full_source", [g["reason"] for g in report.gaps])
        self.assertIn("capture_time_unknown", [g["reason"] for g in report.gaps])
        self.assertTrue(all(g["reason"] in {
            "no_source_during_window", "export_interval_unknown", "db_lag",
            "capture_time_unknown", "sent_time_unknown",
            "permission_denied", "attachment_unreadable", "not_full_source",
        } for g in report.gaps))
        self.assertEqual(coverage("g", DAY.date(), heard=1, sent=10, source_kind="export"), "unknown")
        self.assertEqual(coverage("g", DAY.date(), heard=8, sent=10, source_kind="live_full"), 0.8)

    def test_worst_confidence_aggregates_by_min(self):
        msgs = [
            CoverageMessage("g", "1", "export", "r", "2026-11-26T09:00:00+08:00", "2026-11-26T09:01:00+08:00", "heard", "none"),
            CoverageMessage("g", "2", "export", "r", "2026-11-26T09:01:00+08:00", "2026-11-26T09:02:00+08:00", "observed", "none"),
            CoverageMessage("g", "3", "export", "r", "2026-11-26T09:02:00+08:00", "2026-11-26T09:03:00+08:00", "reported", "none"),
        ]
        self.assertEqual(worst_confidence(msgs), "reported")
        self.assertEqual(worst_confidence(msgs[:2]), "observed")

    def test_cursor_per_source_and_group_and_external_gap(self):
        with open_source(config(), source_qq_official_events=str(OFFICIAL_FIXTURE)) as source:
            chats = source.list_chats()
            messages = [m for c in chats for m in source.messages(c, SINCE, UNTIL)]
            report, _ = build_coverage_report(
                messages, day=DAY.date(), source_gaps=source.coverage().gaps,
            )
            self.assertIn("export|openid-group-alpha", report.cursors)
            self.assertIn("export|openid-group-beta", report.cursors)
            gap = next(g for g in report.gaps if g["reason"] == "no_source_during_window")
            self.assertEqual(gap["group"], "openid-group-alpha")
            self.assertIn("断线", gap["reason_text"])
            self.assertEqual(gap["to_ts"], "119")


class HonestOutputTests(unittest.TestCase):
    def test_assert_honest_rejects_heard_heading_with_reported(self):
        reported = CoverageMessage(
            "g", "m1", "export", "fixture", "2026-11-26T09:00:00+08:00",
            "2026-11-26T09:01:00+08:00", "reported", "none", text="转述",
        )
        with self.assertRaises(AssertionError):
            assert_honest([Section(title="亲耳听到", claimed="heard", messages=[reported])])
        self.assertIsNone(assert_honest([
            Section(title="LATER｜留待后续摘要", claimed="reported", messages=[reported]),
        ]))
        self.assertEqual(claim_from_title("亲耳听到：合成群"), "heard")
        self.assertEqual(claim_from_title("NOW｜需要现在核对"), "reported")

    def test_brief_output_has_coverage_and_gaps(self):
        with open_source(config(), source_qq_jsonl=str(FIXTURE)) as source:
            chats = source.list_chats(include_private=True)
            messages = [m for c in chats for m in source.messages(c, SINCE, UNTIL)]
            from wechat_summary.intelligence import build_private_brief
            brief = build_private_brief(
                config(), chats=chats, messages=messages, window=window(),
                generated_at=datetime(2026, 11, 27, 8, tzinfo=TZ),
                source_gaps=[],
            )
            payload = brief.to_dict()
            self.assertEqual(payload["coverage"]["coverage"][0]["coverage"], "unknown")
            self.assertTrue(payload["coverage"]["gaps"])
            self.assertIn("覆盖与缺口", brief.to_markdown())

    def test_ask_output_has_coverage_and_rejects_declared_heard(self):
        from wechat_summary.intelligence.commands import OfflineCommandEngine
        with open_source(config(), source_qq_jsonl=str(FIXTURE)) as source:
            chats = source.list_chats(include_private=True)
            messages = [m for c in chats for m in source.messages(c, SINCE, UNTIL)]
            payload = OfflineCommandEngine(
                config(), chats=chats, messages=messages, window=window(),
                generated_at=datetime(2026, 11, 27, 8, tzinfo=TZ),
            ).summarize_today()
            self.assertEqual(payload["coverage"]["coverage"][0]["coverage"], "unknown")
            self.assertTrue(payload["coverage"]["gaps"])
            strict = deep_merge(config(), {
                "offline_commands": {"honesty": {"section_claims": {"NOW｜需要现在核对": "heard"}}},
            })
            engine = OfflineCommandEngine(
                strict, chats=chats, messages=messages, window=window(),
                generated_at=datetime(2026, 11, 27, 8, tzinfo=TZ),
            )
            with self.assertRaises(AssertionError):
                engine.summarize_today()

    def test_sections_from_title_claim_fail_before_render(self):
        from wechat_summary.models import Message
        message = Message(
            "m1", "g-1", "合成群", "u-a", "阿梨", DAY, "text", "转述内容",
            extra={"collection_method": "user_export"},
        )
        apply_canonical_fields(message, source_ref="fixture#1")
        sections = sections_for_output([("亲耳听到：合成群", [message])])
        self.assertEqual(sections[0].claimed, "heard")
        with self.assertRaises(AssertionError):
            assert_honest(sections)

    def test_cli_brief_and_ci_gate(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "brief"
            cli = subprocess.run(
                [sys.executable, str(ROOT / "wechat_summary.py"), "brief",
                 "--source-qq-jsonl", str(FIXTURE), "--chats", "合成情报群",
                 "--period", "daily", "--date", "2026-11-26",
                 "--now", "2026-11-27T08:00:00+08:00", "--out", str(out), "--json"],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(cli.returncode, 0, cli.stderr)
            payload = json.loads(cli.stdout)
            self.assertEqual(payload["coverage"]["coverage"][0]["coverage"], "unknown")
            self.assertTrue(payload["coverage"]["gaps"])
            result = subprocess.run(
                [sys.executable, str(ROOT / "scripts" / "honesty_gate.py")],
                capture_output=True, text=True, encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("CI gate ok", result.stdout)


class ReviewFixTests(unittest.TestCase):
    """Jack 11 条审查意见的回归用例；全部合成数据。"""

    def _cov(self, **over):
        values = dict(
            group="g-review", platform_id="m1", source_kind="export", source_ref="fixture",
            sent_at="2026-11-26T09:00:00+08:00", captured_at="2026-11-26T09:01:00+08:00",
            confidence="reported", addressee="none", content_hash="hash-a", text="合成文本",
        )
        values.update(over)
        return CoverageMessage(**values)

    def test_empty_strong_section_and_unknown_claim(self):
        with self.assertRaises(AssertionError):
            assert_honest([Section(title="亲耳听到", claimed="heard", messages=[])])
        with self.assertRaises(AssertionError):
            assert_honest([Section(title="实测", claimed="observed", messages=[])])
        self.assertIsNone(assert_honest([]))  # 零段落=零承诺
        with self.assertRaises(ValueError):
            assert_honest([Section(title="?", claimed="unknown", messages=[self._cov()])])

    def test_allowed_claim_table_self_check(self):
        self.assertTrue({"heard", "observed", "reported"} <= set(ALLOWED_CLAIM))
        self.assertTrue(set(ALLOWED_CLAIM) <= set(CONFIDENCE_ORDER))
        for claim, allowed in ALLOWED_CLAIM.items():
            self.assertIn(claim, allowed)

    def test_tombstone_rejected_and_downgraded_by_mapping(self):
        tombstone = self._cov(content_removed=True, confidence="heard")
        with self.assertRaises(AssertionError):
            assert_honest([Section(title="亲耳听到", claimed="heard", messages=[tombstone])])
        model = self._message_for_review(tombstone)
        model.extra["content_removed"] = True
        model.extra["confidence"] = "heard"
        self.assertEqual(to_coverage_message(model).confidence, "reported")
        model2 = self._message_for_review(tombstone)
        apply_canonical_fields(model2, source_ref="fixture#1")
        model2.extra["content_removed"] = True
        model2.extra["confidence"] = "heard"
        self.assertEqual(to_coverage_message(model2).confidence, "reported")

    @staticmethod
    def _message_for_review(cov):
        from wechat_summary.models import Message
        return Message(
            cov.platform_id, cov.group, "合成群", "u-a", "阿梨",
            datetime.fromisoformat(cov.sent_at), "text", "合成文本",
            extra={"collection_method": "user_export", "confidence": cov.confidence},
        )

    def test_message_clock_validation(self):
        with self.assertRaises(ValueError):
            self._cov(sent_at="")
        with self.assertRaises(ValueError):
            self._cov(captured_at="")
        with self.assertRaises(ValueError):
            self._cov(captured_at="unrecorded")
        self.assertIsNone(self._cov(captured_at=None).captured_at)  # unknown is None, allowed

    def test_sent_time_validation_unknown_and_day_filter(self):
        self.assertIsNone(self._cov(sent_at=None).sent_at)
        with self.assertRaises(ValueError):
            self._cov(sent_at="unrecorded")
        dated = self._cov(platform_id="d1", sent_at="2026-11-26T09:00:00+08:00", content_hash="h-d")
        undated = self._cov(platform_id="d2", sent_at=None, content_hash="h-u")
        self.assertEqual([m.platform_id for m in messages_on_day([undated, dated], DAY.date())], ["d1"])
        # 强承诺段拒绝无平台时钟；reported 段允许。
        with self.assertRaises(AssertionError):
            assert_honest([Section(title="亲耳听到", claimed="heard", messages=[undated])])
        with self.assertRaises(AssertionError):
            assert_honest([Section(title="实测", claimed="observed", messages=[undated])])
        self.assertIsNone(assert_honest([
            Section(title="LATER｜留待后续摘要", claimed="reported", messages=[undated]),
        ]))

    def test_undated_rows_sort_last_and_get_own_gap(self):
        dated = self._message_for_review(self._cov(
            platform_id="d1", sent_at="2026-11-26T09:00:00+08:00", content_hash="h-d",
        ))
        undated = self._message_for_review(self._cov(
            platform_id="d2", sent_at="2026-11-26T09:00:00+08:00", content_hash="h-u",
        ))
        apply_canonical_fields(dated, source_ref="fixture#1")
        apply_canonical_fields(undated, source_ref="fixture#2")
        undated.extra.pop("sent_at", None)  # 来源没给平台时钟，不能 borrow captured_at
        report, merged = build_coverage_report([undated, dated], day=DAY.date())
        self.assertEqual([m.platform_id for m in merged.messages], ["d1", "d2"])
        self.assertIn("sent_time_unknown", [g["reason"] for g in report.gaps])
        self.assertEqual(report.scope["day_messages"], 1)
        self.assertEqual(report.groups["g-review"]["messages"], 1)
        self.assertIsNone(to_coverage_message(undated).sent_at)

    def test_missing_capture_clock_blocks_strong_claims_only(self):
        unknown = self._cov(captured_at=None, confidence="heard")
        with self.assertRaises(AssertionError):
            assert_honest([Section(title="亲耳听到", claimed="heard", messages=[unknown])])
        with self.assertRaises(AssertionError):
            assert_honest([Section(title="实测", claimed="observed", messages=[unknown])])
        self.assertIsNone(assert_honest([
            Section(title="LATER｜留待后续摘要", claimed="reported", messages=[unknown]),
        ]))

    def test_coverage_zero_and_out_of_range(self):
        self.assertEqual(coverage("g", DAY.date(), 0, 0, "live_full"), "n/a")
        self.assertEqual(coverage("g", DAY.date(), 0, 0, "export"), "unknown")
        with self.assertRaises(ValueError):
            coverage("g", DAY.date(), 11, 10, "live_full")
        with self.assertRaises(TypeError):
            coverage("g", "2026-11-26", 1, 10, "live_full")

    def test_worst_confidence_tail_and_empty(self):
        pair = [self._cov(confidence="reported"), self._cov(confidence="reconstructed")]
        self.assertEqual(worst_confidence(pair), "reconstructed")
        with self.assertRaises(ValueError):
            worst_confidence([])

    def test_same_key_and_three_way_hash(self):
        same = merge_messages([self._cov(platform_id="p1"), self._cov(platform_id="p1")])
        self.assertEqual(len(same.dropped), 1)
        three = merge_messages([
            self._cov(platform_id="a"), self._cov(platform_id="b"), self._cov(platform_id="c"),
        ])
        self.assertEqual(len(three.duplicates), 2)
        self.assertTrue(all(m.possible_duplicate for m in three.duplicates))

    def test_evidence_filters_by_day_before_coverage(self):
        today = self._message_for_review(self._cov(confidence="heard"))
        tomorrow = self._message_for_review(
            self._cov(platform_id="m2", sent_at="2026-11-27T09:00:00+08:00", confidence="heard")
        )
        apply_canonical_fields(today, source_ref="fixture#1")
        apply_canonical_fields(tomorrow, source_ref="fixture#2")
        covs = [to_coverage_message(today), to_coverage_message(tomorrow)]
        self.assertEqual(len(messages_on_day(covs, DAY.date())), 1)
        report, _ = build_coverage_report([today, tomorrow], day=DAY.date())
        item = report.groups["g-review"]
        # 同一作用域：每群 messages/heard/worst_confidence/缺口全部按 day 统计。
        self.assertEqual(item["messages"], 1)
        self.assertEqual(item["heard"], 1)
        self.assertEqual(item["worst_confidence"], "heard")
        self.assertEqual(item["capture_time_known"], False)
        self.assertNotIn("day_messages", item)
        self.assertEqual(report.scope["window_messages"], 2)
        self.assertEqual(report.scope["day_messages"], 1)
        self.assertEqual(report.scope["from_ts"], "2026-11-26T00:00:00+08:00")
        self.assertEqual(report.scope["to_ts"], "2026-11-27T00:00:00+08:00")
        self.assertTrue(all(g["from_ts"] == "2026-11-26T00:00:00+08:00" for g in report.gaps))

    def test_possible_duplicate_not_counted_as_heard(self):
        first = self._message_for_review(self._cov(platform_id="m1", confidence="heard"))
        # 同文、不同主键：merge_messages 会把后一条标 possible_duplicate。
        second = self._message_for_review(self._cov(platform_id="m2", confidence="heard"))
        second.extra["collection_method"] = "relay"
        apply_canonical_fields(first, source_ref="fixture#1")
        apply_canonical_fields(second, source_ref="fixture#2")
        report, merged = build_coverage_report([first, second], day=DAY.date())
        self.assertEqual(len(merged.duplicates), 1)
        self.assertEqual(report.groups["g-review"]["messages"], 2)
        self.assertEqual(report.groups["g-review"]["heard"], 1)
        self.assertEqual(report.groups["g-review"]["possible_duplicates"], 1)
        self.assertEqual(len(report.duplicates), 1)
        self.assertTrue(second.extra["possible_duplicate"])
        self.assertFalse(first.extra["possible_duplicate"])


if __name__ == "__main__":
    unittest.main()
