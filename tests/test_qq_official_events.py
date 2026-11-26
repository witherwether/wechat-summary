"""QQ 官方群消息事件的离线导出层：全部使用合成事件，不联网、不登录、不读真实聊天库。"""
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
from wechat_summary.intelligence import Lane, TriagePolicy, triage_messages  # noqa: E402
from wechat_summary.sources import open_source  # noqa: E402
from wechat_summary.sources.qq_official_events import (  # noqa: E402
    AT_EVENT, FULL_EVENT, SUPPORTED_EVENTS, QqOfficialEventSource,
)

TZ = timezone(timedelta(hours=8))
SINCE = datetime(2026, 11, 25, tzinfo=TZ)
UNTIL = datetime(2026, 11, 27, tzinfo=TZ)
FIXTURE = ROOT / "examples" / "qq-official-events.jsonl"


def config(**over):
    base = deep_merge(DEFAULTS, {"me": {"ids": ["openid-owner", "fortuna"], "names": ["fortuna"]}})
    return deep_merge(base, over)


class OfficialEventExportTests(unittest.TestCase):
    def test_mapping_dedupe_cursor_gap_and_health(self):
        with open_source(config(), source_qq_official_events=str(FIXTURE)) as source:
            self.assertIsInstance(source, QqOfficialEventSource)
            chats = source.list_chats()
            self.assertEqual([c.id for c in chats], ["openid-group-alpha", "openid-group-beta"])
            self.assertTrue(all(c.platform == "qq" and c.kind == "group" for c in chats))
            messages = [m for c in chats for m in source.messages(c, SINCE, UNTIL)]
            self.assertEqual(len(messages), 5)
            by_raw = {}
            for message in messages:
                by_raw.setdefault(message.extra["raw_message_id"], []).append(message)
            # 跨群同消息 ID：去重键含群，不能被合并成一条。
            self.assertEqual(len(by_raw["evt-1001"]), 2)
            self.assertNotEqual(by_raw["evt-1001"][0].msg_id, by_raw["evt-1001"][1].msg_id)
            # 同名不同人：sender_id 按 OpenID 分开，绝不按显示名合并。
            same_name = [m for m in messages if m.sender_name == "阿梨" and m.chat_id == "openid-group-alpha"]
            self.assertEqual(len({m.sender_id for m in same_name}), 2)
            self.assertIn("m-alpha-alice", {m.sender_id for m in same_name})
            self.assertIn("m-alpha-bob", {m.sender_id for m in same_name})
            self.assertTrue(all(m.extra["collection_method"] == "official_gateway_event_export" for m in messages))
            self.assertTrue(all(m.extra["capture_mode"] == "offline_export" for m in messages))
            self.assertTrue(all(m.extra["evidence_quality"] == "reported" for m in messages))

            audit = source.coverage()
            self.assertEqual(audit.accepted_events, 5)
            self.assertEqual(audit.duplicate_events, 1)
            self.assertEqual(audit.overlapped_events, 1)
            self.assertEqual(audit.ignored_events.get("unsupported_event:GROUP_MESSAGE_CREATE_V2"), 1)
            self.assertEqual(audit.cursors["openid-group-alpha"], 120)
            self.assertEqual(audit.health.state, "connected")
            self.assertEqual([h.state for h in audit.health_history],
                             ["connected", "offline", "reconnecting", "connected"])
            self.assertEqual(len(audit.gaps), 1)
            self.assertEqual(audit.gaps[0].chat_id, "openid-group-alpha")
            self.assertEqual(audit.gaps[0].to_cursor, "119")
            self.assertIn("断线", audit.gaps[0].reason)
            self.assertFalse(audit.to_dict()["live_collection"])
            self.assertIn("GROUP_MESSAGE_CREATE", str(SUPPORTED_EVENTS))
            self.assertNotIn("GROUP_MESSAGE_CREATE_V2", SUPPORTED_EVENTS)

            report = source.doctor()
            self.assertEqual(report["type"], "qq_official_events")
            self.assertFalse(report["live_collection"])
            self.assertEqual(report["health"]["state"], "connected")
            self.assertTrue(any("不代表程序已连接 QQ" in w for w in report["warnings"]))
            self.assertTrue(any("缺口" in w for w in report["warnings"]))
            self.assertTrue(any(AT_EVENT in w for w in report["warnings"]))

    def test_missing_fields_degrade_without_inventing_facts(self):
        with open_source(config(), source_qq_official_events=str(FIXTURE)) as source:
            chats = {c.id: c for c in source.list_chats()}
            messages = source.messages(chats["openid-group-beta"], SINCE, UNTIL)
            degraded = next(m for m in messages if m.extra.get("degraded"))
            reasons = set(degraded.extra["degradation_reasons"])
            self.assertIn("missing_message_id", reasons)
            self.assertIn("missing_sender_id", reasons)
            self.assertIn("missing_message_type", reasons)
            self.assertIn("missing_content", reasons)
            self.assertIn("timestamp_from_capture", reasons)
            self.assertTrue(degraded.sender_id.startswith("unknown:"))
            self.assertEqual(degraded.text, "")
            self.assertEqual(degraded.type, "file")  # 从附件名推断，正文未被编造
            self.assertEqual(degraded.extra["attachments"][0]["name"], "合成方案.pdf")
            self.assertEqual(degraded.timestamp.isoformat(), "2026-11-26T01:08:00+08:00")
            self.assertIn("missing_content",
                          [r for d in source.coverage().degraded_events
                           for r in d["reasons"] if d["dedupe_key"] == degraded.msg_id])

    def test_triage_uses_official_mentions_and_keeps_evidence(self):
        cfg = config()
        with open_source(cfg, source_qq_official_events=str(FIXTURE)) as source:
            chats = source.list_chats()
            messages = [m for c in chats for m in source.messages(c, SINCE, UNTIL)]
            results = triage_messages(messages, TriagePolicy.from_config(cfg))
            addressed = next(r for r in results if r.evidence.message_id.endswith("evt-1001")
                             and r.evidence.chat_id == "openid-group-alpha")
            self.assertEqual(addressed.lane, Lane.NOW)
            self.assertEqual(addressed.evidence.quality, "reported")
            self.assertEqual(addressed.evidence.collection_method, "official_gateway_event_export")
            self.assertNotIn("evt-9999", [r.evidence.message_id for r in results])

    def test_flat_json_export_without_cursors_still_readable(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "flat.json"
            path.write_text(json.dumps([{
                "record": "event", "event_type": FULL_EVENT,
                "id": "flat-1", "group_openid": "openid-flat", "timestamp": "2026-11-26T02:00:00+08:00",
                "message_type": 0, "author": {"member_openid": "m-flat", "username": "合成用户"},
                "content": "一条扁平化导出事件",
            }], ensure_ascii=False), encoding="utf-8")
            with open_source(config(), source_qq_official_events=str(path)) as source:
                chats = source.list_chats()
                messages = source.messages(chats[0], SINCE, UNTIL)
                self.assertEqual(len(messages), 1)
                self.assertEqual(messages[0].text, "一条扁平化导出事件")
                self.assertEqual(messages[0].extra["event_type"], FULL_EVENT)
                self.assertEqual(source.coverage().health.state, "unknown")
                self.assertEqual(source.coverage().cursors, {})

    def test_config_kind_and_cli_doctor_brief(self):
        with tempfile.TemporaryDirectory() as tmp:
            config_path = Path(tmp) / "config.json"
            config_path.write_text(json.dumps({
                "timezone": "Asia/Shanghai",
                "me": {"ids": ["openid-owner", "fortuna"], "names": ["fortuna"]},
                "source": {"type": "qq_official_events", "path": str(FIXTURE), "qq_bot_app_id": "synthetic-app"},
            }, ensure_ascii=False), encoding="utf-8")
            code = main(["doctor", "--config", str(config_path), "--json"])
            self.assertEqual(code, 0)
            out = Path(tmp) / "brief"
            code = main([
                "brief", "--config", str(config_path), "--source-qq-official-events", str(FIXTURE),
                "--chats", "合成项目群 A,合成项目群 B", "--period", "daily", "--date", "2026-11-26",
                "--now", "2026-11-27T08:00:00+08:00", "--out", str(out), "--json",
            ])
            self.assertEqual(code, 0)
            payload = json.loads((out / "brief.json").read_text(encoding="utf-8"))
            self.assertEqual(payload["privacy"], "private")
            self.assertTrue(all(item["evidence"]["collection_method"] == "official_gateway_event_export"
                                for item in payload["NOW"] + payload["LATER"]))
            self.assertTrue(any("不代表程序已连接 QQ" in w for w in payload.get("warnings") or []))


if __name__ == "__main__":
    unittest.main()
