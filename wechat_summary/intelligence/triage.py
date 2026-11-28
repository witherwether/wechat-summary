"""保守、可测试的 NOW/LATER 分流。默认 LATER，只有证据触发才进入 NOW。"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable

from ..models import Message
from .models import Confidence, Evidence, Lane, TriageResult, Urgency

URGENT_RE = re.compile(r"(?<![不无需])(?:紧急|立即|马上|尽快|务必)|\bASAP\b", re.I)
DEADLINE_RE = re.compile(r"截止|最后期限|到期|\bDDL\b|\bdue\b|今天(?:内|之前|下班前)?|今晚|明天(?:内|之前)?|周[一二三四五六日天](?:之前|前)?", re.I)
REQUEST_RE = re.compile(r"请|需要|麻烦|帮我|确认|决定|回复|审批|处理|提交|报名|转账|付款", re.I)
CONFLICT_RE = re.compile(r"投诉|争执|冲突|争议|追责|纠纷", re.I)
OPPORTUNITY_RE = re.compile(r"(?:名额|优惠|报名|机会).*(?:仅剩|最后|截止|到期)|(?:仅剩|最后).*(?:名额|机会)", re.I)
NEGATED_URGENT_RE = re.compile(r"不紧急|无需紧急|不用马上|不必立即|不着急")


@dataclass(frozen=True)
class TriagePolicy:
    owner_ids: frozenset[str] = field(default_factory=frozenset)
    owner_names: frozenset[str] = field(default_factory=frozenset)
    trusted_contact_ids: frozenset[str] = field(default_factory=frozenset)
    private_chat_ids: frozenset[str] = field(default_factory=frozenset)

    @classmethod
    def from_config(cls, config: dict[str, Any], *, private_chat_ids: Iterable[str] = ()) -> "TriagePolicy":
        me = config.get("me") or {}
        intelligence = config.get("intelligence") or {}
        return cls(
            owner_ids=frozenset(str(x) for x in me.get("ids") or [] if x),
            owner_names=frozenset(str(x) for x in me.get("names") or [] if x),
            trusted_contact_ids=frozenset(str(x) for x in intelligence.get("trusted_contact_ids") or [] if x),
            private_chat_ids=frozenset(private_chat_ids),
        )


def _direct_mention(message: Message, policy: TriagePolicy) -> bool:
    if message.extra.get("addressed_to_owner") is True:
        return True
    for mention in message.extra.get("mentions") or []:
        if not isinstance(mention, dict) or mention.get("is_all"):
            continue
        targets = {str(mention.get("uid") or ""), str(mention.get("qq") or ""), str(mention.get("name") or "")}
        if targets & (policy.owner_ids | policy.owner_names):
            return True
    return any(name and f"@{name}" in message.text for name in policy.owner_names)


def _reply_to_owner(message: Message, policy: TriagePolicy) -> bool:
    if message.extra.get("reply_to_owner") is True:
        return True
    quote = message.extra.get("quote") or {}
    if not isinstance(quote, dict):
        return False
    # 47403 varint uin 由 parse_qq_body 镜像到 sender_id；sender_uin 兼容旧/外部输入。
    quote_ids = {
        str(quote.get(key) or "")
        for key in ("sender_id", "sender_uin")
    } - {""}
    quote_names = {str(quote.get("sender_name") or "")} - {""}
    return bool(quote_ids & policy.owner_ids) or bool(quote_names & policy.owner_names)


# 公开别名：离线命令层复用同一套结构证据判定，避免两处规则各自漂移。
is_direct_mention = _direct_mention
is_reply_to_owner = _reply_to_owner


def triage_message(message: Message, policy: TriagePolicy) -> TriageResult:
    evidence = Evidence.from_message(message)
    if message.is_self:
        return TriageResult(evidence, Lane.LATER, Urgency.LOW, ("本人发言，无需提醒本人",), Confidence.HIGH, "留在记录中")
    if message.type in ("system", "revoke", "pat", "emoji", "call", "unknown"):
        return TriageResult(evidence, Lane.LATER, Urgency.LOW, ("非发言或无法解析类型",), Confidence.HIGH, "仅在后续摘要需要时保留")

    reasons: list[str] = []
    structural = False
    immediate = False
    if _direct_mention(message, policy):
        reasons.append("直接 @ 或明确点名负责人")
        structural = True
    if _reply_to_owner(message, policy):
        reasons.append("回复负责人的消息")
        structural = True
    if message.chat_id in policy.private_chat_ids or message.extra.get("chat_kind") == "private":
        reasons.append("私聊直达")
        structural = True
    if message.extra.get("urgent") is True:
        reasons.append("导出元数据明确标记紧急")
        structural = True
        immediate = True

    text = message.text.strip()
    negated = bool(NEGATED_URGENT_RE.search(text))
    if not negated and URGENT_RE.search(text):
        reasons.append("原文含明确紧急请求")
        immediate = structural
    if DEADLINE_RE.search(text) and (REQUEST_RE.search(text) or re.search(r"截止|最后期限|到期|\bDDL\b|\bdue\b", text, re.I)):
        reasons.append("原文含请求或截止期限")
    if OPPORTUNITY_RE.search(text):
        reasons.append("原文含可能过期的机会")
    if CONFLICT_RE.search(text) and any(name and name in text for name in policy.owner_names):
        reasons.append("冲突内容明确涉及负责人")
    if message.sender_id in policy.trusted_contact_ids and REQUEST_RE.search(text) and not negated:
        reasons.append("受信任联系人提出明确请求")

    if not reasons:
        return TriageResult(evidence, Lane.LATER, Urgency.ROUTINE, ("未触发 NOW 证据规则",), Confidence.HIGH, "纳入后续摘要，无需立即打断")

    urgency = Urgency.IMMEDIATE if immediate else Urgency.HIGH
    confidence = Confidence.HIGH if structural else Confidence.MEDIUM
    action = "先打开原消息核对完整语境，再回应 " + evidence.sender_name
    if immediate:
        action = "立即核对原消息并优先回应 " + evidence.sender_name
    return TriageResult(evidence, Lane.NOW, urgency, tuple(dict.fromkeys(reasons)), confidence, action)


def triage_messages(messages: Iterable[Message], policy: TriagePolicy) -> list[TriageResult]:
    return [triage_message(message, policy) for message in messages]
