"""OCR→relay 文本契约的合成测试：全是手写文本行，不抓屏、不读真实聊天库。"""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wechat_summary.config import DEFAULTS, deep_merge  # noqa: E402
from wechat_summary.intelligence.coverage import Section, assert_honest, messages_on_day  # noqa: E402
from wechat_summary.intelligence.evidence import build_coverage_report, to_coverage_message  # noqa: E402
from wechat_summary.relay import build_relay, write_relay  # noqa: E402
from wechat_summary.sources import open_source  # noqa: E402

TZ = timezone(timedelta(hours=8))
CAPTURED = "2026-11-28T02:00:00+08:00"


def config(**over):
    base = deep_merge(DEFAULTS, {"me": {"ids": ["u-owner"], "names": ["fortuna"]}})
    return deep_merge(base, dict(over))


def ocr(text: str, **over):
    values = dict(tz=TZ, source_ref="ocr.txt", ocr_mode=True, captured_at=CAPTURED,
                  owner_names=["fortuna"])
    values.update(over)
    return build_relay(text, **values)


def messages_of(result):
    return [r for r in result.records if r.get("record") == "message"]


class OcrContractTests(unittest.TestCase):
    def test_blank_time_is_undated_and_never_borrows_capture_clock(self):
        result = ocr("甲群 | 阿梨 |  | 时间读不出来的正文 | id=o1 uid=u-a\n")
        self.assertEqual(result.accepted, 1)
        self.assertEqual(result.rejected, [])
        extra = messages_of(result)[0]["extra"]
        self.assertIsNone(extra["sent_at"])
        self.assertTrue(extra["sent_time_unknown"])
        self.assertEqual(extra["captured_at"], CAPTURED)
        self.assertTrue(extra["timestamp_is_capture_not_sent"])
        record = next(r for r in result.records if r.get("record") == "message")
        self.assertIsNone(record["timestamp"])
        payload = result.to_dict()
        self.assertEqual(payload["counts"]["sent_time_unknown_lines"], 1)
        self.assertEqual([g["reason"] for g in payload["gaps"]], ["missing_time"])
        self.assertTrue(all(
            g["reason_parent"] == "sent_time_unknown" for g in payload["gaps"]
        ))

    def test_undated_row_survives_qq_jsonl_with_sent_time_unknown(self):
        text = "甲群 | 阿梨 |  | OCR 没读到时间 | id=o1 uid=u-a\n"
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "ocr.jsonl"
            write_relay(ocr(text), out)
            raw = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
            undated = next(r for r in raw if r.get("record") == "message")
            self.assertIsNone(undated["timestamp"])
            self.assertIsNone(undated["extra"]["sent_at"])
            with open_source(config(), source_qq_jsonl=str(out)) as source:
                chats = source.list_chats()
                messages = source.messages(
                    chats[0], datetime(2026, 11, 27, tzinfo=TZ), datetime(2026, 11, 29, tzinfo=TZ),
                )
                self.assertEqual(len(messages), 1)
                self.assertIsNone(messages[0].extra["sent_at"])
                self.assertTrue(messages[0].extra["sent_time_unknown"])
                self.assertEqual(messages[0].extra["captured_at"], CAPTURED)
                cov = to_coverage_message(messages[0])
                self.assertIsNone(cov.sent_at)
                self.assertEqual(messages_on_day([cov], date(2026, 11, 28)), [])
                report, _ = build_coverage_report(
                    messages, day=date(2026, 11, 28),
                    window_from="2026-11-27", window_until="2026-11-29",
                )
                self.assertTrue(any(g["reason"] == "sent_time_unknown" for g in report.gaps))
                with self.assertRaises(AssertionError):
                    assert_honest([Section("听到的内容", "heard", [cov])])

    def test_missing_sender_is_rejected_not_guessed(self):
        result = ocr(
            "甲群 |  | 2026-11-27 13:20:00 | 有正文没发言人 | id=o1\n"
            "甲群 | 阿梨 | 2026-11-27 13:21:00 | 正常行 | id=o2 uid=u-a\n"
        )
        self.assertEqual(result.accepted, 1)
        self.assertEqual([r["line_no"] for r in result.rejected], [1])
        self.assertIn("缺发言人", result.rejected[0]["reason"])

    def test_missing_group_uses_explicit_chat_or_is_rejected(self):
        text = " | 阿梨 | 2026-11-27 13:20:00 | 群名没读到 | id=o1 uid=u-a\n"
        self.assertEqual([r["line_no"] for r in ocr(text).rejected], [1])
        result = ocr(text, default_chat="甲群")
        self.assertEqual(result.accepted, 1)
        self.assertEqual(messages_of(result)[0]["chat_name"], "甲群")

    def test_unparsable_time_is_rejected_instead_of_being_treated_as_missing(self):
        result = ocr("甲群 | 阿梨 | 昨天下午 | 时间不像时间 | id=o1 uid=u-a\n")
        self.assertEqual(result.accepted, 0)
        self.assertIn("时间无法解析", result.rejected[0]["reason"])
        # 非 OCR 模式仍保持旧契约：空时间不在这里悄悄变成未知。
        plain = build_relay(
            "甲群 | 阿梨 |  | 老路径空时间\n", tz=TZ, captured_at=CAPTURED, ocr_mode=False,
        )
        self.assertEqual(plain.accepted, 0)
        self.assertIn("时间无法解析", plain.rejected[0]["reason"])

    def test_same_name_different_senders_stay_separate(self):
        result = ocr(
            "甲群 | 阿梨 | 2026-11-27 13:20:00 | 甲说的 | id=o1 uid=u-alice-1\n"
            "甲群 | 阿梨 |  | 乙说的 | id=o2 uid=u-alice-2\n"
        )
        senders = {m["sender_id"] for m in messages_of(result)}
        self.assertEqual(len(senders), 2)
        self.assertEqual(result.groups[0]["member_count"], 2)

    def test_cross_group_same_platform_id_is_not_a_duplicate(self):
        result = ocr(
            "甲群 | 阿梨 | 2026-11-27 13:20:00 | 群一 | id=o-same uid=u-a\n"
            "乙群 | 阿梨 |  | 群二 | id=o-same uid=u-a\n"
        )
        self.assertEqual(len(result.groups), 2)
        self.assertEqual(result.duplicates, [])
        self.assertEqual(result.dropped, [])
        rows = messages_of(result)
        self.assertEqual(len({m["msg_id"] for m in rows}), 2)

    def test_duplicate_lines_use_the_existing_dedupe_key(self):
        dated = "甲群 | 阿梨 | 2026-11-27 13:20:00 | 同一句 | id=o1 uid=u-a\n"
        undated = "甲群 | 阿梨 |  | 同一句但没时间 | id=o2 uid=u-a\n"
        result = ocr(dated + dated + undated + undated)
        self.assertEqual(result.accepted, 4)
        self.assertEqual(len(result.dropped), 2)
        self.assertEqual(result.to_dict()["counts"]["written_messages"], 2)
        self.assertEqual(result.to_dict()["counts"]["sent_time_unknown_lines"], 1)
        self.assertEqual(result.to_dict()["dedupe_key"], "(source_kind, group, platform_id)")

    def test_ocr_partial_times_accepted(self):
        # Jack 的合成夹具：12 行截图形态文本，无真实聊天内容。
        fixture = ROOT / "tests" / "fixtures" / "ocr-screenshot-real.txt"
        text = fixture.read_text(encoding="utf-8-sig")
        self.assertEqual(len(text.splitlines()), 12)
        result = ocr(text, source_ref=fixture.name)
        payload = result.to_dict()
        counts = payload["counts"]
        self.assertEqual(counts["accepted_lines"], 12)
        self.assertEqual(counts["written_messages"], 12)
        self.assertEqual(counts["rejected_lines"], 0)
        rows = messages_of(result)
        self.assertTrue(all(r["extra"]["sent_at"] is None for r in rows))
        self.assertTrue(all(r["extra"]["confidence"] == "reported" for r in rows))
        self.assertTrue(all(r["extra"]["timestamp_is_capture_not_sent"] for r in rows))
        self.assertTrue(all(
            next(rec for rec in result.records if rec.get("record") == "message"
                 and rec["msg_id"] == r["msg_id"])["timestamp"] is None
            for r in rows
        ))
        by_line = {int(r["extra"]["source_ref"].rsplit(":", 1)[1]): r["extra"] for r in rows}
        anchors = {n: x["time_anchor"] for n, x in by_line.items() if x.get("time_anchor")}
        # 夹具期望表写「6 行」，但输入里非完整日期的时间栏共 9 行：全部保留原文。
        self.assertEqual(len(anchors), 9)
        self.assertEqual(anchors[1], "09:12")
        self.assertEqual(anchors[5], "昨天 18:20")
        self.assertNotIn(":00", anchors[5])
        self.assertTrue(all(by_line[n]["sent_time_unknown"] for n in (4, 6, 10)))
        self.assertTrue(all("time_anchor" not in by_line[n] for n in (4, 6, 10)))
        self.assertEqual(by_line[7]["addressee"], "me")
        self.assertNotEqual(by_line[7].get("addressee_ocr_degraded"), True)
        gaps = payload["gaps"]
        self.assertLessEqual(len(gaps), 2)
        self.assertGreaterEqual(len(gaps), 1)
        anchor_gap = next(g for g in gaps if g.get("kind") == "anchor_no_date")
        self.assertEqual(anchor_gap["reason"], "anchor_without_date")
        self.assertEqual(anchor_gap["reason_parent"], "sent_time_unknown")
        self.assertEqual(anchor_gap["count"], 9)
        self.assertIn("整批锚点无日期", anchor_gap["reason_text"])
        missing_gap = next(g for g in gaps if g.get("kind") == "missing_time")
        self.assertEqual(missing_gap["reason"], "missing_time")
        self.assertEqual(missing_gap["reason_parent"], "sent_time_unknown")
        self.assertEqual(missing_gap["line_nos"], [4, 6, 10])
        self.assertTrue(any("部分时间，仅作锚点" in w for w in payload["warnings"]))
        self.assertEqual(payload["counts"]["sent_time_unknown_lines"], 12)
        # 夹具的 12 行里其实没有同文不同人（第 4 行「好的」、第 6 行「收到」），
        # 期望表那一栏来自 Jack 的另一份 6 行样本；用两行合成文本单独验这一类。
        companion = ocr(
            "项目群 | 张三 |  | 好的 | uid=u-a\n"
            "项目群 | 李四 |  | 好的 | uid=u-b\n",
            source_ref="companion.txt",
        )
        companion_counts = companion.to_dict()["counts"]
        self.assertEqual(companion_counts["cross_sender_same_text"], 1)
        self.assertEqual(companion_counts["possible_duplicates"], 0)
        self.assertEqual(counts["cross_sender_same_text"], 0)
        self.assertEqual(counts["possible_duplicates"], 0)

    def test_jack_cross_tool_sample_keeps_ocr_line_no(self):
        text = (
            "项目群 | 张三 | 09:12 | 早上那个 PR 谁看 | line_no=1 id=screen:a1b2\n"
            "项目群 | 李四 |  | 我看 | line_no=2 id=screen:c3d4\n"
            "项目群 | 张三 | 09:20 | @fortuna 你确认下排序规则 | line_no=3 id=screen:e5f6 to=@fortuna\n"
        )
        result = ocr(text, source_ref="from_tool.txt")
        self.assertEqual(result.accepted, 3)
        self.assertEqual(result.rejected, [])
        rows = {r["extra"]["platform_id"]: r["extra"] for r in messages_of(result)}
        self.assertEqual(set(rows), {"screen:a1b2", "screen:c3d4", "screen:e5f6"})
        self.assertEqual(rows["screen:a1b2"]["ocr_line_no"], "1")
        self.assertEqual(rows["screen:c3d4"]["ocr_line_no"], "2")
        self.assertEqual(rows["screen:e5f6"]["ocr_line_no"], "3")
        self.assertEqual(rows["screen:a1b2"]["time_anchor"], "09:12")
        self.assertEqual(rows["screen:e5f6"]["time_anchor"], "09:20")
        self.assertIsNone(rows["screen:a1b2"]["sent_at"])
        self.assertEqual(rows["screen:e5f6"]["addressee"], "me")
        self.assertEqual(rows["screen:c3d4"]["source_ref"], "from_tool.txt:2")

    def test_cross_screenshot_ids_are_kept_as_possible_duplicates(self):
        text = (
            "项目群 | 张三 | 09:12 | 同一句话 | line_no=1 id=screen:aaa\n"
            "项目群 | 张三 | 09:12 | 同一句话 | line_no=1 id=screen:bbb\n"
        )
        result = ocr(text)
        self.assertEqual(result.to_dict()["counts"]["written_messages"], 2)
        self.assertEqual(result.dropped, [])
        self.assertEqual(result.to_dict()["counts"]["possible_duplicates"], 1)
        self.assertEqual(result.duplicates[0]["kind"], "same_sender_same_text")
        self.assertTrue(all(
            r["extra"]["possible_duplicate"] for r in messages_of(result)[1:]
        ))

    def test_partial_time_formats_keep_raw_anchor(self):
        text = (
            "甲群 | 阿梨 | 09:12 | 只有时分页 | uid=u-a\n"
            "甲群 | 阿梨 | 11-27 13:20 | 月日加时分页 | uid=u-a\n"
            "甲群 | 阿梨 | 昨天 18:20 | 相对日加时分页 | uid=u-a\n"
            "甲群 | 阿梨 | 昨天 | 只有相对日 | uid=u-a\n"
        )
        result = ocr(text)
        self.assertEqual(result.accepted, 4)
        self.assertEqual(result.rejected, [])
        by_line = {
            int(r["extra"]["source_ref"].rsplit(":", 1)[1]): r["extra"]["time_anchor"]
            for r in messages_of(result)
        }
        self.assertEqual(
            [by_line[n] for n in (1, 2, 3, 4)],
            ["09:12", "11-27 13:20", "昨天 18:20", "昨天"],
        )
        self.assertTrue(all(r["extra"]["sent_at"] is None for r in messages_of(result)))

    def test_placeholder_time_is_missing_and_garbage_is_rejected(self):
        text = (
            "甲群 | 阿梨 | --:-- | 占位符 | uid=u-a\n"
            "甲群 | 阿梨 |  | 空栏 | uid=u-a\n"
            "甲群 | 阿梨 | 昨天下午随便写 | 真乱码 | uid=u-a\n"
        )
        result = ocr(text)
        self.assertEqual(result.accepted, 2)
        self.assertEqual([r["line_no"] for r in result.rejected], [3])
        self.assertEqual(result.to_dict()["counts"]["sent_time_unknown_lines"], 2)
        gaps = result.to_dict()["gaps"]
        self.assertEqual(len(gaps), 1)
        self.assertEqual(gaps[0]["kind"], "missing_time")
        self.assertEqual(gaps[0]["reason"], "missing_time")
        self.assertEqual(gaps[0]["reason_parent"], "sent_time_unknown")
        self.assertEqual(gaps[0]["line_nos"], [1, 2])

    def test_cross_sender_same_text_is_counted_separately(self):
        text = (
            "甲群 | 张三 |  | 好的 | uid=u-a\n"
            "甲群 | 李四 |  | 好的 | uid=u-b\n"
        )
        result = ocr(text)
        self.assertEqual(result.to_dict()["counts"]["written_messages"], 2)
        counts = result.to_dict()["counts"]
        self.assertEqual(counts["possible_duplicates"], 0)
        self.assertEqual(counts["cross_sender_same_text"], 1)
        self.assertEqual(len(result.duplicates), 1)
        self.assertEqual(result.duplicates[0]["kind"], "cross_sender_same_text")
        self.assertTrue(any(
            r["extra"].get("cross_sender_same_text") for r in messages_of(result)
        ))
        self.assertEqual(len(result.dropped), 0)

    def test_same_text_different_line_numbers_are_two_messages(self):
        # Jack 的回归：空时间、无 id=、同一人连发两条字面相同的短消息。
        text = (
            "甲群 | 阿梨 |  | 好的 | uid=u-a\n"
            "甲群 | 阿梨 |  | 好的 | uid=u-a\n"
            "甲群 | 阿梨 |  | 收到 | uid=u-a\n"
        )
        result = ocr(text)
        self.assertEqual(result.accepted, 3)
        self.assertEqual(result.rejected, [])
        rows = messages_of(result)
        self.assertEqual(len(rows), 3)
        self.assertEqual(len({r["extra"]["platform_id"] for r in rows}), 3)
        self.assertEqual(len({r["msg_id"] for r in rows}), 3)
        self.assertEqual(result.dropped, [])
        self.assertEqual(result.to_dict()["counts"]["sent_time_unknown_lines"], 3)

    def test_same_line_pasted_twice_still_dedupes_by_original_key(self):
        # 同一截图行重复粘贴：截图序号相同 → 派生键相同 → 按原键合并。
        line = "甲群 | 阿梨 |  | 好的 | uid=u-a screenshot_seq=shot-7\n"
        result = ocr(line + line)
        self.assertEqual(result.accepted, 2)
        self.assertEqual(len(result.dropped), 1)
        self.assertEqual(result.to_dict()["counts"]["written_messages"], 1)
        self.assertEqual(result.to_dict()["dedupe_key"], "(source_kind, group, platform_id)")

    def test_screenshot_seq_also_joins_the_derived_key(self):
        line = "甲群 | 阿梨 |  | 好的 | uid=u-a"
        first = ocr(line + "\n", captured_at=CAPTURED)
        second = ocr(line + " | screenshot_seq=shot-2\n", captured_at=CAPTURED)
        third = ocr(line + " | screenshot_seq=shot-3\n", captured_at=CAPTURED)
        id_first = messages_of(first)[0]["extra"]["platform_id"]
        id_second = messages_of(second)[0]["extra"]["platform_id"]
        id_third = messages_of(third)[0]["extra"]["platform_id"]
        self.assertEqual(len({id_first, id_second, id_third}), 3)
        self.assertEqual(messages_of(second)[0]["extra"]["screenshot_seq"], "shot-2")

    def test_ocr_at_errors_degrade_instead_of_guessing_an_addressee(self):
        result = ocr(
            "甲群 | 阿梨 | 2026-11-27 13:20:00 | @fortuna 正常点名 | id=o1 uid=u-a\n"
            "甲群 | 阿梨 | 2026-11-27 13:21:00 | @for tuna 认错了 | id=o2 uid=u-a\n"
            "甲群 | 阿梨 | 2026-11-27 13:22:00 | @bob 是别人 | id=o3 uid=u-a\n"
            "甲群 | 阿梨 | 2026-11-27 13:23:00 | 艾特整个丢了 | id=o4 uid=u-a\n"
            "甲群 | 阿梨 |  | 正文清楚的显式标记 | id=o5 uid=u-a | to=@fortuna\n"
        )
        rows = messages_of(result)
        self.assertEqual([r["extra"]["addressee"] for r in rows],
                         ["me", "none", "none", "none", "me"])
        self.assertFalse(rows[0]["extra"].get("addressee_ocr_degraded", False))
        self.assertTrue(rows[1]["extra"]["addressee_ocr_degraded"])
        self.assertTrue(rows[2]["extra"]["addressee_ocr_degraded"])
        self.assertFalse(rows[3]["extra"].get("addressee_ocr_degraded", False))
        self.assertTrue(rows[4]["extra"]["addressee_explicit"])

    def test_cli_from_ocr_writes_dedicated_jsonl(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "ocr-cli.jsonl"
            text = "甲群 | 阿梨 |  | @fortuna 截图里的时间看不清 | id=o1 uid=u-a\n"
            cli = subprocess.run(
                [sys.executable, str(ROOT / "wechat_summary.py"), "relay", "--from-ocr",
                 "--out", str(out), "--now", CAPTURED, "--owner-name", "fortuna", "--json"],
                input=text, capture_output=True, text=True,
                encoding="utf-8", errors="replace", check=False,
            )
            self.assertEqual(cli.returncode, 0, cli.stderr)
            payload = json.loads(cli.stdout)
            self.assertEqual(payload["counts"]["sent_time_unknown_lines"], 1)
            rows = [json.loads(line) for line in out.read_text(encoding="utf-8").splitlines()]
            row = next(r for r in rows if r.get("record") == "message")
            self.assertIsNone(row["timestamp"])
            self.assertIsNone(row["extra"]["sent_at"])
            self.assertEqual(row["extra"]["addressee"], "me")


if __name__ == "__main__":
    unittest.main()
