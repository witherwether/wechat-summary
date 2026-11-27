"""阶段 4 离线命令层：总结今天 / 只看与我相关 / 未完成事项 / 人物回查。

四条命令只读取调用方显式传入的消息集合（合成夹具或用户导出），不联网、
不取钥、不登录账号、不监听实时事件，因此不代表实时接入或全量覆盖。
四个命令共用同一输出骨架：NOW/LATER 双通道、证据消息 ID、发言人、
来源/采集方式、置信度、不确定项，以及 delivered/read/completed 三态分离。
"""
from __future__ import annotations

from datetime import datetime
from typing import Any, Iterable

from ..models import Chat, Message
from ..window import Window
from .conversation import ConversationAnalyzer
from .evidence import (
    assert_sections_honest, build_coverage_report, section_claims_from_config, sections_for_output,
)
from .memory import MemoryStore
from .models import Confidence, Evidence, Lane, TriageResult
from .triage import (
    REQUEST_RE, TriagePolicy, is_direct_mention, is_reply_to_owner, triage_messages,
)
from .triage_state import ProcessStatus, TriageLedger

COMMAND_LABELS = {
    "summarize_today": "总结今天",
    "only_related_to_me": "只看与我相关",
    "list_open_items": "列出未完成事项",
    "person_recall": "这个人之前怎么说",
}

# 非文本消息在本离线命令层里不解析语义，必须显式列为缺口。
GAP_TYPES = frozenset({"voice", "image", "file", "video"})

OFFLINE_NOTE = (
    "离线快照：只使用调用方显式传入的只读消息集合；不联网、不取钥、不登录、不监听，"
    "不代表实时接入或任意群全量覆盖。"
)
TRUTH_NOTE = (
    "NOW/LATER 是规则辅助分流，不是语义事实核查；置信度表示触发依据强弱，不表示原话内容真实。"
)
STATE_NOTE = (
    "三态分离：delivered（已提醒/已交付）不等于 read（已读），更不等于 completed（已完成）；"
    "紧急项即使已提醒也会保留在未完成清单，直到有 completed 证据。"
)


class OfflineCommandEngine:
    """在记忆/分流/对话层之上提供四个离线命令。

    ``ledger``、``memory`` 可由调用方注入以模拟真实状态；未注入时按消息构建
    保守默认（全部 received/classified，没有任何 delivered/read/completed 证据）。
    """

    def __init__(
        self,
        config: dict[str, Any],
        *,
        chats: Iterable[Chat] = (),
        messages: Iterable[Message] = (),
        window: Window,
        generated_at: datetime | None = None,
        warnings: Iterable[str] = (),
        ledger: TriageLedger | None = None,
        memory: MemoryStore | None = None,
        topics: Iterable[Any] | None = None,
        source_gaps: Iterable[Any] = (),
    ):
        self.config = dict(config or {})
        self.chats = list(chats or [])
        self.messages = sorted(list(messages or []), key=lambda m: (m.timestamp, m.msg_id))
        self.window = window
        self.generated_at = generated_at or datetime.now(self.window.since.tzinfo)
        self.warnings = list(warnings or [])

        private_ids = {c.id for c in self.chats if c.kind == "private"}
        self.policy = TriagePolicy.from_config(self.config, private_chat_ids=private_ids)
        self.results = triage_messages(self.messages, self.policy)
        self._result_by_id = {r.message_id: r for r in self.results}
        self._message_by_id = {m.msg_id: m for m in self.messages}

        self.ledger = ledger if ledger is not None else self._build_default_ledger()
        self.memory = memory
        self._offline_cfg = self.config.get("offline_commands") or {}

        self.evidence = {m.msg_id: Evidence.from_message(m).to_dict() for m in self.messages}
        self._platforms = {m.msg_id: str((m.extra or {}).get("platform") or "") for m in self.messages}
        self.coverage_report, self._merged = build_coverage_report(
            self.messages,
            day=window.since.date(),
            window_from=window.since.isoformat(timespec="seconds"),
            window_until=window.until.isoformat(timespec="seconds"),
            source_gaps=source_gaps,
        )
        # 语音/图片/文件没有可核对的文本语义：仍进账本，但不伪装成已理解的 NOW/LATER 条目。
        self.gap_ids = {m.msg_id for m in self.messages if m.type in GAP_TYPES}
        self._display_results = [r for r in self.results if r.message_id not in self.gap_ids]
        self.topics = list(topics) if topics is not None else ConversationAnalyzer().analyze(self.messages)

    # ------------------------------------------------------------ 内部工具
    def _build_default_ledger(self) -> TriageLedger:
        ledger = TriageLedger()
        for result in self.results:
            message = self._message_by_id[result.message_id]
            deadline = str((message.extra or {}).get("deadline") or "") or None
            ledger.receive(result.message_id, result.chat_id, result.evidence.sender_id, result.evidence.excerpt)
            ledger.classify(
                result.message_id, result.lane.value, "；".join(result.reasons),
                result.recommended_action, deadline,
            )
        return ledger

    def _states(self) -> dict[str, list[str]]:
        states: dict[str, list[str]] = {"delivered": [], "read": [], "completed": [], "pending": []}
        for entry in self.ledger.entries.values():
            if entry.delivered_at:
                states["delivered"].append(entry.message_id)
            if entry.read_at:
                states["read"].append(entry.message_id)
            if entry.completed_at:
                states["completed"].append(entry.message_id)
            if entry.status in (
                ProcessStatus.RECEIVED.value, ProcessStatus.CLASSIFIED.value, ProcessStatus.RETAINED.value,
            ):
                states["pending"].append(entry.message_id)
        return {key: sorted(value) for key, value in states.items()}

    def _item(self, result: TriageResult, *, related: bool | None = None) -> dict[str, Any]:
        ev = result.evidence
        entry = self.ledger.entries.get(result.message_id)
        uncertain = (
            result.confidence in (Confidence.MEDIUM, Confidence.LOW)
            or ev.quality != "observed"
            or ev.truncated
        )
        return {
            "kind": "message",
            "message_id": result.message_id,
            "evidence_id": result.message_id,
            "group_id": ev.chat_id,
            "group": ev.chat_name,
            "speaker": {
                "id": ev.sender_id,
                "display_name": ev.sender_name,
                "platform": self._platforms.get(result.message_id, ""),
            },
            "source": ev.collection_method,
            "quality": ev.quality,
            "confidence": result.confidence.value,
            "lane": result.lane.value,
            "status": entry.status if entry else "pending",
            "reminded": bool(entry and entry.delivered_at),
            "read": bool(entry and entry.read_at),
            "completed": bool(entry and entry.completed_at),
            "reasons": list(result.reasons),
            "timestamp": ev.timestamp,
            "text": ev.excerpt,
            "truncated": ev.truncated,
            "related_to_me": related,
            "uncertain": uncertain,
        }

    def _orphan_item(self, entry: Any) -> dict[str, Any]:
        """账本里存在、但窗口内没有对应消息的条目：仍保留证据归属并标低置信度。"""
        ev = self.evidence.get(entry.message_id) or {}
        message = self._message_by_id.get(entry.message_id)
        source = ev.get("collection_method")
        if not source and message is not None:
            source = str((message.extra or {}).get("collection_method") or "unknown")
        return {
            "kind": "message",
            "message_id": entry.message_id,
            "evidence_id": entry.message_id,
            "group_id": entry.chat_id,
            "group": ev.get("chat_name") or entry.chat_id,
            "speaker": {
                "id": entry.sender_id,
                "display_name": ev.get("sender_name") or entry.sender_id,
                "platform": "",
            },
            "source": source or "unknown",
            "quality": ev.get("quality") or "unknown",
            "confidence": "low",
            "lane": entry.lane,
            "status": entry.status,
            "reminded": bool(entry.delivered_at),
            "read": bool(entry.read_at),
            "completed": bool(entry.completed_at),
            "reasons": [entry.reason] if entry.reason else [],
            "timestamp": ev.get("timestamp") or "",
            "text": entry.text,
            "truncated": False,
            "related_to_me": None,
            "uncertain": True,
        }

    def _item_for_entry(self, entry: Any) -> dict[str, Any]:
        result = self._result_by_id.get(entry.message_id)
        item = self._item(result) if result else self._orphan_item(entry)
        item["deadline"] = entry.deadline
        item["why_it_matters"] = entry.why_it_matters
        return item

    @staticmethod
    def _uncertain_from(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return [
            {
                "message_id": item.get("message_id") or item.get("topic_id") or "",
                "confidence": item.get("confidence", "low"),
                "why": "；".join(item.get("reasons") or item.get("changes") or []) or "证据不完整或未被证实",
            }
            for item in items
            if item.get("uncertain")
        ]

    def _gaps(self) -> list[dict[str, Any]]:
        gaps = []
        for message in self.messages:
            if message.type in GAP_TYPES:
                gaps.append({
                    "message_id": message.msg_id,
                    "group": message.chat_name,
                    "speaker": message.sender_name,
                    "type": message.type,
                    "source": str((message.extra or {}).get("collection_method") or "unknown"),
                    "reason": "非文本内容未被本离线命令层解析，语义未验证；如含行动项需人工核对原文",
                })
        return gaps

    @staticmethod
    def _group_sections(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
        grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
        for item in items:
            grouped.setdefault((str(item.get("group_id", "")), str(item.get("group", ""))), []).append(item)
        return [
            {"group_id": key[0], "group": key[1], "items": value}
            for key, value in grouped.items()
        ]

    def _build(
        self,
        command: str,
        *,
        now_items: list[dict[str, Any]],
        later_items: list[dict[str, Any]],
        open_items: list[dict[str, Any]] | None = None,
        closed_items: list[dict[str, Any]] | None = None,
        notes: Iterable[str] = (),
        **extra: Any,
    ) -> dict[str, Any]:
        now_items, later_items = list(now_items), list(later_items)
        open_items, closed_items = list(open_items or []), list(closed_items or [])
        all_items = now_items + later_items + open_items + closed_items
        by_id = {m.msg_id: m for m in self.messages}
        claims = section_claims_from_config(self.config)
        sections = sections_for_output(
            [
                ("NOW｜需要现在核对", [by_id[i["message_id"]] for i in now_items
                                   if i.get("message_id") in by_id]),
                ("LATER｜留待后续摘要", [by_id[i["message_id"]] for i in later_items
                                     if i.get("message_id") in by_id]),
            ],
            declared_claims=claims,
        )
        assert_sections_honest(sections)  # 出稿前门禁：标题承诺不得高于段内最弱消息
        payload: dict[str, Any] = {
            "schema_version": 1,
            "command": command,
            "command_label": COMMAND_LABELS[command],
            "mode": "offline",
            "privacy": "private",
            "generated_at": self.generated_at.isoformat(timespec="seconds"),
            "window": self.window.to_dict(),
            "groups": [c.to_dict() for c in self.chats],
            "counts": {
                "NOW": len(now_items), "LATER": len(later_items),
                "open": len(open_items), "closed": len(closed_items),
                "gaps": len(self._gaps()),
            },
            "NOW": now_items,
            "LATER": later_items,
            "grouped": [
                {"lane": Lane.NOW.value, "groups": self._group_sections(now_items)},
                {"lane": Lane.LATER.value, "groups": self._group_sections(later_items)},
            ],
            "open_items": open_items,
            "closed_items": closed_items,
            "states": self._states(),
            "evidence": dict(self.evidence),
            "uncertain": self._uncertain_from(all_items),
            "gaps": self._gaps(),
            "coverage": self.coverage_report.to_dict(),
            "warnings": list(self.warnings),
            "notes": list(dict.fromkeys([OFFLINE_NOTE, TRUTH_NOTE, STATE_NOTE, *notes])),
            "truth_note": TRUTH_NOTE,
            "not_a_live_feed": True,
        }
        payload.update(extra)
        return payload

    def _related_to_owner(self, message: Message) -> bool:
        if message.is_self:
            return False
        return bool(
            is_direct_mention(message, self.policy)
            or is_reply_to_owner(message, self.policy)
            or message.chat_id in self.policy.private_chat_ids
            or (message.extra or {}).get("chat_kind") == "private"
            or (
                message.sender_id in self.policy.trusted_contact_ids
                and REQUEST_RE.search(message.text)
            )
        )

    def _open_from_ledger(self) -> list[dict[str, Any]]:
        items = []
        for entry in self.ledger.entries.values():
            if entry.message_id in self.gap_ids:
                continue
            if entry.lane != Lane.NOW.value or entry.status == ProcessStatus.COMPLETED.value:
                continue
            item = self._item_for_entry(entry)
            item["reminded_not_done"] = bool(entry.delivered_at)
            items.append(item)
        return sorted(items, key=lambda it: (it.get("timestamp") or "", it["message_id"]))

    def _closed_from_ledger(self) -> list[dict[str, Any]]:
        items = []
        for entry in self.ledger.entries.values():
            if entry.status != ProcessStatus.COMPLETED.value:
                continue
            item = self._item_for_entry(entry)
            item["reminded_not_done"] = False
            items.append(item)
        return sorted(items, key=lambda it: (it.get("timestamp") or "", it["message_id"]))

    def _topic_items(self) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        open_topics: list[dict[str, Any]] = []
        closed_topics: list[dict[str, Any]] = []
        for topic in self.topics:
            evs = [self.evidence[eid] for eid in topic.evidence_ids if eid in self.evidence]
            item: dict[str, Any] = {
                "kind": "topic",
                "topic_id": topic.topic_id,
                "title": topic.title,
                "status": topic.status,
                "evidence_ids": list(topic.evidence_ids),
                "speakers": sorted({e["sender_name"] for e in evs}),
                "sources": sorted({e["collection_method"] for e in evs}),
                "confidence": "low" if topic.uncertain_links else "medium",
                "lane": Lane.LATER.value if topic.status in ("cancelled", "resolved") else Lane.NOW.value,
                "changes": list(topic.changes),
                "history": list(topic.history),
                "uncertain": bool(topic.uncertain_links),
                "reasons": list(topic.changes),
            }
            if topic.status in ("cancelled", "resolved"):
                closed_topics.append(item)
            elif topic.status == "delayed" or topic.changes:
                open_topics.append(item)
        return open_topics, closed_topics

    # ------------------------------------------------------------ 四条命令
    def summarize_today(self) -> dict[str, Any]:
        """总结今天：NOW 优先、LATER 留档，非文本内容列入 gaps。"""
        now_items = [self._item(r) for r in self._display_results if r.lane == Lane.NOW]
        later_items = [self._item(r) for r in self._display_results if r.lane == Lane.LATER]
        return self._build(
            "summarize_today", now_items=now_items, later_items=later_items,
            notes=["NOW 需优先核对；LATER 在 JSON 中完整保留；语音/图片/文件只列缺口，不作语义推断。"],
        )

    def only_related_to_me(self) -> dict[str, Any]:
        """只看与我相关：只收有结构证据指向负责人的消息，普通群聊不算。"""
        hits = [
            (m, self._result_by_id[m.msg_id]) for m in self.messages
            if m.msg_id not in self.gap_ids and self._related_to_owner(m)
        ]
        now_items = [self._item(r, related=True) for _m, r in hits if r.lane == Lane.NOW]
        later_items = [self._item(r, related=True) for _m, r in hits if r.lane != Lane.NOW]
        return self._build(
            "only_related_to_me", now_items=now_items, later_items=later_items,
            notes=[
                "关联证据仅限：直接 @、回复你、私聊、受信任联系人明确请求；普通群聊不作为“与我相关”。",
                f"本窗口 {len(self.messages)} 条消息中，{len(hits)} 条有指向负责人的结构证据；其余不展示。",
            ],
        )

    def list_open_items(self) -> dict[str, Any]:
        """列出未完成事项：NOW 未 completed 的账本项 + 未关闭/延期话题。

        已 delivered（已提醒）但未 completed 的项仍留在清单里；取消/延期按
        对话层证据更新，取消项连同证据进入 closed_items。
        """
        now_items = [self._item(r) for r in self._display_results if r.lane == Lane.NOW]
        later_items = [self._item(r) for r in self._display_results if r.lane == Lane.LATER]
        open_items = self._open_from_ledger()
        topic_open, topic_closed = self._topic_items()
        open_items.extend(topic_open)
        closed_items = self._closed_from_ledger() + topic_closed
        return self._build(
            "list_open_items", now_items=now_items, later_items=later_items,
            open_items=open_items, closed_items=closed_items,
            notes=[
                "NOW/LATER 是完整分流流；open_items 是其中未 completed 的可执行子集。",
                "取消（取消/作废/撤回）与延期（延期/推迟）按对话层证据更新：取消进 closed_items，延期仍为未完成并保留原文。",
                "语音/图片/文件未解析语义，可能藏有行动项，见 gaps。",
            ],
        )

    def person_recall(self, query: str) -> dict[str, Any]:
        """这个人之前怎么说：只回查证据，候选兴趣不固化为事实，跨群同人须用户确认。"""
        q = str(query or "").strip()
        if not q:
            raise ValueError("人物回查需要姓名或发言人的 ID")
        ql = q.lower()
        matched = [
            m for m in self.messages
            if ql in {m.sender_id.lower(), m.sender_name.lower()}
        ]
        if not matched:
            matched = [
                m for m in self.messages
                if ql in m.sender_id.lower() or ql in m.sender_name.lower()
            ]
        matched_ids = {m.msg_id for m in matched}
        subject_ids = sorted({m.sender_id for m in matched})
        results = [self._result_by_id[m.msg_id] for m in matched if m.msg_id not in self.gap_ids]
        now_items = [
            self._item(r, related=self._related_to_owner(self._message_by_id[r.message_id]))
            for r in results if r.lane == Lane.NOW
        ]
        later_items = [
            self._item(r, related=self._related_to_owner(self._message_by_id[r.message_id]))
            for r in results if r.lane != Lane.NOW
        ]
        open_items = [it for it in self._open_from_ledger() if it["message_id"] in matched_ids]

        claims: list[dict[str, Any]] = []
        if self.memory is not None:
            for subject_id in subject_ids:
                person = self.memory.query_person(subject_id)
                if person is None:
                    continue
                claims.extend(c.to_dict() for c in person.query(active_only=True))
        claims.sort(key=lambda c: (-float(c.get("confidence", 0)), c.get("claim_id", "")))

        contacts = []
        for contact in (self._offline_cfg.get("important_contacts") or []):
            if not isinstance(contact, dict):
                continue
            text = f"{contact.get('name', '')} {contact.get('id', '')}".lower()
            if ql in text:
                contacts.append({
                    "id": str(contact.get("id") or ""),
                    "name": str(contact.get("name") or ""),
                    "note": str(contact.get("note") or ""),
                    "verified_by_evidence": str(contact.get("id") or "") in subject_ids,
                    "status": "declared_by_user",
                })

        candidates = []
        for name in (self._offline_cfg.get("interest_candidates") or []):
            candidate = str(name).strip()
            if not candidate:
                continue
            evidence_ids = sorted(m.msg_id for m in matched if candidate in m.text)
            candidates.append({
                "name": candidate,
                "status": "candidate",
                "auto_promoted": False,
                "evidence_ids": evidence_ids,
                "confidence": "low" if evidence_ids else "none",
                "note": "候选兴趣；未自动固化为画像事实，需 fortuna 确认后才可提升",
            })

        chat_pairs = sorted({(m.chat_id, m.chat_name) for m in matched})
        links: list[dict[str, Any]] = []
        if len(chat_pairs) > 1:
            for link in (self._offline_cfg.get("person_links") or []):
                if not isinstance(link, dict) or link.get("confirmed_by_user") is not True:
                    continue
                ids = {str(x) for x in (link.get("subject_ids") or [])}
                if ids & set(subject_ids):
                    links.append({
                        "status": "confirmed_by_user", "merged": True,
                        "subject_ids": sorted(ids),
                        "chats": [{"id": cid, "name": cname} for cid, cname in chat_pairs],
                        "evidence_ids": sorted(matched_ids),
                    })
            if not links:
                links.append({
                    "status": "unconfirmed", "merged": False,
                    "subject_ids": subject_ids,
                    "chats": [{"id": cid, "name": cname} for cid, cname in chat_pairs],
                    "note": "跨群同一人未由用户确认，保持独立身份，未合并画像；需 fortuna 明确确认关联",
                })

        return self._build(
            "person_recall", now_items=now_items, later_items=later_items, open_items=open_items,
            notes=[
                "画像结论只取记忆层的证据型条目；候选兴趣只是线索，不自动写入事实。",
                "跨群同一人只有在用户确认后才合并；未确认时保持独立身份并列入 links。",
                f"“{q}”匹配到 {len(matched)} 条消息、{len(subject_ids)} 个发言人 ID、{len(chat_pairs)} 个会话。",
            ],
            query=q,
            subject_ids=subject_ids,
            facts=claims,
            candidates=candidates,
            links=links,
            contacts=contacts,
        )


__all__ = ["COMMAND_LABELS", "OfflineCommandEngine"]
