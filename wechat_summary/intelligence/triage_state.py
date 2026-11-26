"""分流状态机：所有收到消息进入处理账本；状态分离 delivered/read/completed。"""
from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any


class ProcessStatus(str, Enum):
    RECEIVED = "received"
    CLASSIFIED = "classified"
    DELIVERED = "delivered"
    READ = "read"
    COMPLETED = "completed"
    RETAINED = "retained"


class Lane(str, Enum):
    NOW = "NOW"
    LATER = "LATER"
    PENDING_CONFIRMATION = "pending_confirmation"


@dataclass
class LedgerEntry:
    message_id: str
    chat_id: str
    sender_id: str
    text: str
    lane: str = Lane.LATER.value
    status: str = ProcessStatus.RECEIVED.value
    reason: str = ""
    why_it_matters: str = ""
    deadline: str | None = None
    delivered_at: str | None = None
    read_at: str | None = None
    completed_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}


class TriageLedger:
    def __init__(self):
        self.entries: dict[str, LedgerEntry] = {}

    def receive(self, message_id: str, chat_id: str, sender_id: str, text: str) -> LedgerEntry:
        e = LedgerEntry(message_id=message_id, chat_id=chat_id, sender_id=sender_id, text=text)
        self.entries[message_id] = e
        return e

    def classify(self, message_id: str, lane: str, reason: str = "", why: str = "",
                deadline: str | None = None) -> bool:
        e = self.entries.get(message_id)
        if not e:
            return False
        e.lane = lane
        e.reason = reason
        e.why_it_matters = why
        e.deadline = deadline
        e.status = ProcessStatus.CLASSIFIED.value
        return True

    def mark_delivered(self, message_id: str, at: str) -> bool:
        e = self.entries.get(message_id)
        if not e:
            return False
        e.status = ProcessStatus.DELIVERED.value
        e.delivered_at = at
        return True

    def mark_read(self, message_id: str, at: str) -> bool:
        e = self.entries.get(message_id)
        if not e:
            return False
        e.status = ProcessStatus.READ.value
        e.read_at = at
        return True

    def mark_completed(self, message_id: str, at: str) -> bool:
        e = self.entries.get(message_id)
        if not e:
            return False
        e.status = ProcessStatus.COMPLETED.value
        e.completed_at = at
        return True

    def retain(self, message_id: str) -> bool:
        e = self.entries.get(message_id)
        if not e:
            return False
        if e.status == ProcessStatus.RECEIVED.value:
            e.status = ProcessStatus.RETAINED.value
        return True

    def pending_now(self) -> list[LedgerEntry]:
        return [e for e in self.entries.values()
                if e.lane == Lane.NOW.value and e.status != ProcessStatus.COMPLETED.value]

    def recheck_deadlines(self, now_iso: str) -> list[LedgerEntry]:
        # return NOW entries with deadline <= now not completed
        out = []
        for e in self.entries.values():
            if e.lane == Lane.NOW.value and e.deadline and e.status != ProcessStatus.COMPLETED.value:
                if e.deadline <= now_iso:
                    out.append(e)
        return out

    def escalate(self, message_id: str) -> bool:
        e = self.entries.get(message_id)
        if not e:
            return False
        e.lane = Lane.NOW.value
        if not e.reason:
            e.reason = "escalated"
        return True

    def all_retained_or_classified(self) -> bool:
        return all(e.status != ProcessStatus.RECEIVED.value for e in self.entries.values())
