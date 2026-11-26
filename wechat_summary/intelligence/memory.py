"""证据型成员画像与记忆层：可查询、可纠正、可停用、可删除。"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Iterable

from ..models import Message


@dataclass
class MemoryClaim:
    claim_id: str
    subject_id: str
    category: str  # explicit_statement / observed_habit / low_confidence_tendency / group_role / commitment / interaction_preference
    text: str
    evidence_ids: list[str] = field(default_factory=list)
    observed_at: str = ""
    confidence: float = 0.5
    expires_at: str | None = None
    active: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "claim_id": self.claim_id, "subject_id": self.subject_id,
            "category": self.category, "text": self.text,
            "evidence_ids": list(self.evidence_ids), "observed_at": self.observed_at,
            "confidence": self.confidence, "expires_at": self.expires_at, "active": self.active,
        }


class PersonMemory:
    def __init__(self, subject_id: str, display_name: str = ""):
        self.subject_id = subject_id
        self.display_name = display_name
        self.claims: list[MemoryClaim] = []
        self._counter = 0

    def _next_id(self) -> str:
        self._counter += 1
        return f"{self.subject_id}-c{self._counter}"

    def add_claim(self, category: str, text: str, evidence_ids: Iterable[str],
                  observed_at: str = "", confidence: float = 0.5,
                  expires_at: str | None = None) -> MemoryClaim:
        claim = MemoryClaim(
            claim_id=self._next_id(), subject_id=self.subject_id, category=category,
            text=text, evidence_ids=list(evidence_ids), observed_at=observed_at,
            confidence=confidence, expires_at=expires_at,
        )
        self.claims.append(claim)
        return claim

    def update_claim(self, claim_id: str, **fields: Any) -> bool:
        for c in self.claims:
            if c.claim_id == claim_id:
                for k, v in fields.items():
                    if hasattr(c, k):
                        setattr(c, k, v)
                return True
        return False

    def deactivate(self, claim_id: str) -> bool:
        return self.update_claim(claim_id, active=False)

    def delete_claim(self, claim_id: str) -> bool:
        before = len(self.claims)
        self.claims = [c for c in self.claims if c.claim_id != claim_id]
        return len(self.claims) < before

    def query(self, category: str | None = None, active_only: bool = True) -> list[MemoryClaim]:
        out = self.claims
        if active_only:
            out = [c for c in out if c.active]
        if category:
            out = [c for c in out if c.category == category]
        return list(out)

    def stop_profile(self) -> None:
        for c in self.claims:
            c.active = False

    def delete_all(self) -> None:
        self.claims.clear()

    def to_dict(self) -> dict[str, Any]:
        return {"subject_id": self.subject_id, "display_name": self.display_name,
                "claims": [c.to_dict() for c in self.claims]}


class MemoryStore:
    def __init__(self):
        self.people: dict[str, PersonMemory] = {}

    def get_or_create(self, subject_id: str, display_name: str = "") -> PersonMemory:
        if subject_id not in self.people:
            self.people[subject_id] = PersonMemory(subject_id, display_name)
        elif display_name and not self.people[subject_id].display_name:
            self.people[subject_id].display_name = display_name
        return self.people[subject_id]

    def query_person(self, subject_id: str) -> PersonMemory | None:
        return self.people.get(subject_id)

    def correct(self, subject_id: str, claim_id: str, **fields: Any) -> bool:
        pm = self.people.get(subject_id)
        if not pm:
            return False
        return pm.update_claim(claim_id, **fields)

    def stop_profile(self, subject_id: str) -> bool:
        pm = self.people.get(subject_id)
        if not pm:
            return False
        pm.stop_profile()
        return True

    def delete_memory(self, subject_id: str, claim_id: str | None = None) -> bool:
        pm = self.people.get(subject_id)
        if not pm:
            return False
        if claim_id is None:
            pm.delete_all()
            return True
        return pm.delete_claim(claim_id)

    def to_dict(self) -> dict[str, Any]:
        return {"people": {k: v.to_dict() for k, v in self.people.items()}}
