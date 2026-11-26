"""采集层之上的情报领域模型；事实、推断和证据归属分开保存。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any

from ..models import Chat, Message


class Lane(str, Enum):
    NOW = "NOW"
    LATER = "LATER"


class Urgency(str, Enum):
    IMMEDIATE = "immediate"
    HIGH = "high"
    ROUTINE = "routine"
    LOW = "low"


class Confidence(str, Enum):
    HIGH = "high"       # 消息元数据或明确原文直接支持
    MEDIUM = "medium"   # 保守规则匹配，需要人复核语境
    LOW = "low"         # 尚未验证的线索


@dataclass(frozen=True)
class Group:
    id: str
    name: str
    platform: str
    kind: str = "group"
    member_count: int | None = None

    @classmethod
    def from_chat(cls, chat: Chat) -> "Group":
        return cls(chat.id, chat.name, chat.platform, chat.kind, chat.member_count)

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "name": self.name, "platform": self.platform,
            "kind": self.kind, "member_count": self.member_count,
        }


@dataclass(frozen=True)
class Speaker:
    id: str
    display_name: str
    platform: str

    @classmethod
    def from_message(cls, message: Message) -> "Speaker":
        platform = str(message.extra.get("platform") or "")
        if not platform:
            platform = "wechat" if message.chat_id.endswith("@chatroom") or message.chat_id.startswith("wxid_") else "unknown"
        return cls(message.sender_id, message.sender_name, platform)

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "display_name": self.display_name, "platform": self.platform}


@dataclass(frozen=True)
class Evidence:
    message_id: str
    chat_id: str
    chat_name: str
    sender_id: str
    sender_name: str
    timestamp: str
    excerpt: str
    truncated: bool
    collection_method: str
    quality: str

    @classmethod
    def from_message(cls, message: Message, *, limit: int = 500) -> "Evidence":
        return cls(
            message_id=message.msg_id,
            chat_id=message.chat_id,
            chat_name=message.chat_name,
            sender_id=message.sender_id,
            sender_name=message.sender_name,
            timestamp=message.timestamp.isoformat(timespec="seconds"),
            excerpt=message.text[:limit],
            truncated=len(message.text) > limit,
            collection_method=str(message.extra.get("collection_method") or "unknown"),
            quality=str(message.extra.get("evidence_quality") or "observed"),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id, "chat_id": self.chat_id, "chat_name": self.chat_name,
            "sender_id": self.sender_id, "sender_name": self.sender_name, "timestamp": self.timestamp,
            "excerpt": self.excerpt, "truncated": self.truncated,
            "collection_method": self.collection_method, "quality": self.quality,
        }


@dataclass(frozen=True)
class TriageResult:
    evidence: Evidence
    lane: Lane
    urgency: Urgency
    reasons: tuple[str, ...]
    confidence: Confidence
    recommended_action: str

    @property
    def message_id(self) -> str:
        return self.evidence.message_id

    @property
    def chat_id(self) -> str:
        return self.evidence.chat_id

    def to_dict(self) -> dict[str, Any]:
        return {
            "message_id": self.message_id, "lane": self.lane.value, "urgency": self.urgency.value,
            "reasons": list(self.reasons), "confidence": self.confidence.value,
            "recommended_action": self.recommended_action, "evidence": self.evidence.to_dict(),
        }


@dataclass
class PersonProfile:
    """只积累可回查事实；性格、习惯和关系不由规则器凭空推断。"""

    speaker: Speaker
    message_count: int = 0
    group_ids: set[str] = field(default_factory=set)
    first_seen: datetime | None = None
    last_seen: datetime | None = None
    evidence_ids: list[str] = field(default_factory=list)
    personality: list[str] = field(default_factory=list)
    speech_habits: list[str] = field(default_factory=list)
    relationship_to_owner: str = "未推断"
    confidence: Confidence = Confidence.LOW

    def observe(self, message: Message) -> None:
        self.message_count += 1
        self.group_ids.add(message.chat_id)
        self.first_seen = message.timestamp if self.first_seen is None else min(self.first_seen, message.timestamp)
        self.last_seen = message.timestamp if self.last_seen is None else max(self.last_seen, message.timestamp)
        self.evidence_ids.append(message.msg_id)

    def to_dict(self) -> dict[str, Any]:
        return {
            "speaker": self.speaker.to_dict(), "message_count": self.message_count,
            "group_ids": sorted(self.group_ids),
            "first_seen": self.first_seen.isoformat(timespec="seconds") if self.first_seen else None,
            "last_seen": self.last_seen.isoformat(timespec="seconds") if self.last_seen else None,
            "evidence_ids": self.evidence_ids,
            "personality": self.personality, "speech_habits": self.speech_habits,
            "relationship_to_owner": self.relationship_to_owner, "confidence": self.confidence.value,
            "note": "性格、说话习惯和关系需要后续由 Agent 结合证据更新；本规则器不作心理画像。",
        }


@dataclass(frozen=True)
class GroupEvent:
    id: str
    group_id: str
    kind: str
    summary: str
    lane: Lane
    urgency: Urgency
    confidence: Confidence
    evidence: tuple[Evidence, ...]

    @classmethod
    def from_triage(cls, result: TriageResult) -> "GroupEvent":
        reasons = "、".join(result.reasons)
        return cls(
            id=f"event-{result.message_id}",
            group_id=result.chat_id,
            kind="attention_required",
            summary=f"{result.evidence.sender_name} 的消息触发 NOW：{reasons}",
            lane=result.lane,
            urgency=result.urgency,
            confidence=result.confidence,
            evidence=(result.evidence,),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id, "group_id": self.group_id, "kind": self.kind, "summary": self.summary,
            "lane": self.lane.value, "urgency": self.urgency.value, "confidence": self.confidence.value,
            "evidence": [e.to_dict() for e in self.evidence],
        }
