"""多话题对话理解：引用图优先，时间+语义兜底；话题结构化。"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..models import Message


@dataclass
class Topic:
    topic_id: str
    title: str
    participants: list[str] = field(default_factory=list)
    views: list[dict[str, Any]] = field(default_factory=list)
    changes: list[str] = field(default_factory=list)
    conclusion: str = ""
    open_questions: list[str] = field(default_factory=list)
    evidence_ids: list[str] = field(default_factory=list)
    status: str = "open"  # open / resolved / cancelled / delayed
    uncertain_links: list[str] = field(default_factory=list)
    history: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "topic_id": self.topic_id, "title": self.title,
            "participants": list(self.participants), "views": list(self.views),
            "changes": list(self.changes), "conclusion": self.conclusion,
            "open_questions": list(self.open_questions), "evidence_ids": list(self.evidence_ids),
            "status": self.status, "uncertain_links": list(self.uncertain_links),
            "history": list(self.history),
        }


class ConversationAnalyzer:
    def __init__(self):
        self.topics: list[Topic] = []
        self._counter = 0
        self._open_topic_ids: list[str] = []

    def _new_topic(self, title: str, evidence_id: str) -> Topic:
        self._counter += 1
        t = Topic(topic_id=f"t{self._counter}", title=title, evidence_ids=[evidence_id])
        self.topics.append(t)
        self._open_topic_ids.append(t.topic_id)
        return t

    def analyze(self, messages: list[Message], carry_open: bool = True) -> list[Topic]:
        # reply/quote graph first
        by_id = {m.msg_id: m for m in messages}
        # group by quote target
        quote_groups: dict[str, list[Message]] = {}
        unlinked: list[Message] = []
        for m in messages:
            q = (m.extra or {}).get("quote") or {}
            qid = q.get("message_id") or q.get("id")
            if qid and qid in by_id:
                quote_groups.setdefault(str(qid), []).append(m)
            else:
                unlinked.append(m)
        # build topics from quote chains
        for root_id, replies in quote_groups.items():
            root = by_id[root_id]
            t = self._new_topic(root.text[:40] or root_id, root.msg_id)
            t.participants = list({root.sender_name} | {r.sender_name for r in replies})
            t.evidence_ids = [root.msg_id] + [r.msg_id for r in replies]
            for r in replies:
                t.views.append({"speaker": r.sender_name, "text": r.text})
        # time+semantic for unlinked: each message own topic unless keyword overlap
        for m in unlinked:
            # try attach to an open topic by keyword overlap
            attached = False
            for t in self.topics:
                if m.msg_id in t.evidence_ids:
                    # 引用链的根消息已在该话题内，不得重复计入证据。
                    attached = True
                    break
                # @提及是跨话题的公共前缀，不能当作话题关键词；否则会把
                # 不同话题的消息错误串在一起，进而错误地触发取消/延期。
                keywords = [
                    w for w in t.title.split()
                    if len(w) > 2 and not w.startswith("@")
                ]
                if t.status == "open" and any(w in m.text for w in keywords):
                    t.participants = list(set(t.participants) | {m.sender_name})
                    t.views.append({"speaker": m.sender_name, "text": m.text})
                    t.evidence_ids.append(m.msg_id)
                    t.uncertain_links.append("time_or_semantic_attachment")
                    attached = True
                    break
            if not attached:
                t = self._new_topic(m.text[:40] or m.msg_id, m.msg_id)
                t.participants = [m.sender_name]
                t.views.append({"speaker": m.sender_name, "text": m.text})
        # carry open topics
        if carry_open:
            for tid in self._open_topic_ids:
                pass
        # retraction/delay/cancellation handling
        for m in messages:
            low = m.text.lower()
            if any(k in low for k in ("取消", "cancel", "作废", "撤回")):
                for t in self.topics:
                    if m.msg_id in t.evidence_ids:
                        t.status = "cancelled"
                        t.changes.append(f"cancelled by {m.sender_name}: {m.text[:60]}")
                        t.history.append(m.msg_id)
            if any(k in low for k in ("延期", "delay", "推迟")):
                for t in self.topics:
                    if m.msg_id in t.evidence_ids:
                        t.status = "delayed"
                        t.changes.append(f"delayed by {m.sender_name}: {m.text[:60]}")
                        t.history.append(m.msg_id)
        # mark uncertain links for time-only attachments
        for t in self.topics:
            if not t.uncertain_links and not any(
                e in [x for g in quote_groups.values() for x in [y.msg_id for y in g]]
                for e in t.evidence_ids
            ):
                if len(t.evidence_ids) > 1:
                    t.uncertain_links.append("time_or_semantic_attachment")
        return list(self.topics)

    def carry_open_topics(self) -> list[str]:
        return [t.topic_id for t in self.topics if t.status in ("open", "delayed")]
