"""QQ 官方 Bot 群消息事件的离线接入层（只读导出，不联网）。

本模块读取**别人已经导出的**官方网关事件 JSON / JSONL，把事件映射成统一的
Chat / Member / Message，并保留覆盖审计：去重键、采集游标、缺口和来源健康状态。

边界：
- 不建立 WebSocket、不读凭据、不访问 QQ 客户端或数据库；不产生事件。
- 只接受官方文档列出的事件名；社区事件名不会伪装成官方能力。
- 官方全量模式需要群主在 QQ 客户端开启「接收所有消息」并订阅相应 intent。
  本层不核实权限，也不把导出数据说成实时覆盖。
- 群 OpenID / 成员 OpenID 不是 QQ 号码；同名成员不合并，跨平台同人需用户确认。

事件导出格式见 docs/qq-support.md，示例见 examples/qq-official-events.jsonl。
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

from ..errors import WSError
from ..intelligence.evidence import apply_canonical_fields
from ..models import MESSAGE_TYPES, Chat, Member, Message
from ..parsing import URL_RE
from .base import Source
from .json_source import _parse_time

PLATFORM = "qq"
COLLECTION_METHOD = "official_gateway_event_export"
FULL_EVENT = "GROUP_MESSAGE_CREATE"
AT_EVENT = "GROUP_AT_MESSAGE_CREATE"
# Only names actually listed in the official event documentation are accepted.
SUPPORTED_EVENTS = frozenset({FULL_EVENT, AT_EVENT})
HEALTH_STATES = frozenset({"connected", "reconnecting", "offline", "degraded"})
OFFICIAL_EVENT_DOCS = "https://bot.q.qq.com/wiki/develop/api-v2/autogen/event/group_message_create.html"

# 官方 message_type：0=普通文本，3=结构化卡片，101=并行消息，102=聊天记录，103=引用消息。
MESSAGE_TYPE_MAP = {0: "text", 3: "card", 101: "unknown", 102: "forward", 103: "quote"}


@dataclass
class CoverageGap:
    """导出方明确记录的采集缺口；本层不猜测缺口里发生过什么。"""

    chat_id: str
    from_cursor: str | None = None
    to_cursor: str | None = None
    reason: str = ""
    detected_at: datetime | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "chat_id": self.chat_id,
            "from_cursor": self.from_cursor,
            "to_cursor": self.to_cursor,
            "reason": self.reason,
            "detected_at": self.detected_at.isoformat(timespec="seconds") if self.detected_at else None,
        }


@dataclass
class HealthSample:
    state: str
    at: datetime | None = None
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "at": self.at.isoformat(timespec="seconds") if self.at else None,
            "detail": self.detail,
        }


@dataclass
class CoverageAudit:
    """导出层的可审计指标；全部来自导出记录，不代表真实平台上已覆盖。"""

    bot_app_id: str = "unknown"
    accepted_events: int = 0
    duplicate_events: int = 0
    overlapped_events: int = 0
    ignored_events: dict[str, int] = field(default_factory=dict)
    cursors: dict[str, str] = field(default_factory=dict)
    gaps: list[CoverageGap] = field(default_factory=list)
    health_history: list[HealthSample] = field(default_factory=list)
    degraded_events: list[dict[str, Any]] = field(default_factory=list)

    @property
    def health(self) -> HealthSample:
        return self.health_history[-1] if self.health_history else HealthSample("unknown")

    def to_dict(self) -> dict[str, Any]:
        return {
            "bot_app_id": self.bot_app_id,
            "dedupe_key": "qq_official_events|<bot_app_id>|<group_openid>|<message_id>",
            "accepted_events": self.accepted_events,
            "duplicate_events": self.duplicate_events,
            "overlapped_events": self.overlapped_events,
            "ignored_events": dict(self.ignored_events),
            "cursors": dict(self.cursors),
            "gaps": [g.to_dict() for g in self.gaps],
            "health": self.health.to_dict(),
            "health_history": [h.to_dict() for h in self.health_history],
            "degraded_events": list(self.degraded_events),
            "live_collection": False,
            "official_event_docs": OFFICIAL_EVENT_DOCS,
        }


def _cursor_value(value: Any) -> tuple[int, float, str] | None:
    """把导出游标归一为可比较的值：数字优先，其次字符串；None 表示没有游标。"""
    if value is None:
        return None
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        return (1, float(value), "")
    text = str(value).strip()
    if not text:
        return None
    if text.isdigit():
        return (1, float(text), "")
    return (0, 0.0, text)


def _newer(left: Any, right: Any) -> Any:
    """返回两个游标中较新的一个；无游标时取另一方。"""
    a, b = _cursor_value(left), _cursor_value(right)
    if a is None:
        return right
    if b is None:
        return left
    return left if a > b else right


def _stamp(value: Any, tz) -> datetime | None:
    if value in (None, ""):
        return None
    try:
        return _parse_time(value, tz)
    except (TypeError, ValueError):
        return None


class QqOfficialEventSource(Source):
    """官方网关事件的离线导出适配器。绝不连接网络或读取真实聊天库。"""

    type_name = "qq_official_events"
    platform = PLATFORM

    def __init__(self, path: str, *, tz, me=None, bot_app_id: str | None = None):
        super().__init__(tz=tz, me=me)
        self.path = Path(path).expanduser()
        if not self.path.is_file():
            raise WSError("source_not_found", f"QQ 官方事件导出不存在：{self.path}")
        self.bot_app_id = str(bot_app_id or "unknown")
        self.audit = CoverageAudit(bot_app_id=self.bot_app_id)
        self._chats: dict[str, Chat] = {}
        self._members: dict[str, dict[str, Member]] = {}
        self._raw_events: list[tuple[int, dict[str, Any]]] = []
        self._parsed: dict[str, list[Message]] = {}
        self._event_cursors: dict[str, Any] = {}
        self._parse_done = False
        self._load()

    # ------------------------------------------------------------------ 载入导出记录
    def _records(self) -> list[tuple[int, dict[str, Any]]]:
        try:
            text = self.path.read_text(encoding="utf-8-sig")
        except OSError as exc:
            raise WSError("database_unreadable", f"无法读取 QQ 事件导出：{exc}") from exc
        records: list[Any]
        if self.path.suffix.lower() == ".jsonl":
            records = []
            for line_no, line in enumerate(text.splitlines(), 1):
                if not line.strip():
                    continue
                try:
                    records.append(json.loads(line))
                except ValueError as exc:
                    raise WSError("schema_unrecognized", f"QQ 事件导出第 {line_no} 行不是合法 JSON：{exc}") from exc
        else:
            try:
                data = json.loads(text)
            except ValueError as exc:
                raise WSError("schema_unrecognized", f"QQ 事件导出不是合法 JSON：{exc}") from exc
            if isinstance(data, list):
                records = data
            elif isinstance(data, dict) and isinstance(data.get("records"), list):
                records = data["records"]
            elif isinstance(data, dict):
                records = [data]
            else:
                raise WSError("schema_unrecognized", "QQ 事件导出需要 JSON 数组、records 数组或单行对象")
        out: list[tuple[int, dict[str, Any]]] = []
        for index, item in enumerate(records, 1):
            if not isinstance(item, dict):
                raise WSError("schema_unrecognized", f"QQ 事件导出第 {index} 条必须是对象")
            out.append((index, item))
        return out

    def _load(self) -> None:
        for line_no, item in self._records():
            record = str(item.get("record") or "").strip()
            if record == "chat":
                chat_id = str(item.get("id") or "").strip()
                if not chat_id:
                    raise WSError("schema_unrecognized", f"QQ 事件导出第 {line_no} 条 chat 缺少 id")
                kind = str(item.get("kind") or "group").lower()
                if kind not in ("group", "private"):
                    raise WSError("schema_unrecognized", f"QQ 事件导出第 {line_no} 条 kind 只能是 group/private")
                self._chats[chat_id] = Chat(
                    id=chat_id, name=str(item.get("name") or chat_id), remark=str(item.get("remark") or ""),
                    member_count=item.get("member_count"), platform=PLATFORM, kind=kind,
                )
                self._members.setdefault(chat_id, {})
            elif record == "member":
                chat_id = str(item.get("chat_id") or "").strip()
                username = str(item.get("username") or item.get("id") or "").strip()
                if not chat_id or not username:
                    raise WSError("schema_unrecognized", f"QQ 事件导出第 {line_no} 条 member 缺少 chat_id/username")
                self._members.setdefault(chat_id, {})[username] = Member(
                    username=username,
                    nick_name=str(item.get("nick_name") or ""),
                    remark=str(item.get("remark") or ""),
                    alias=str(item.get("alias") or ""),
                    group_nick=str(item.get("group_nick") or ""),
                )
            elif record == "cursor":
                chat_id = str(item.get("chat_id") or "").strip()
                if not chat_id or item.get("cursor") is None:
                    raise WSError("schema_unrecognized", f"QQ 事件导出第 {line_no} 条 cursor 缺少 chat_id/cursor")
                key = str(chat_id)
                self.audit.cursors[key] = _newer(self.audit.cursors.get(key), item["cursor"])
            elif record == "health":
                state = str(item.get("state") or "").strip().lower()
                if state not in HEALTH_STATES:
                    state = "degraded"
                self.audit.health_history.append(HealthSample(
                    state=state, at=_stamp(item.get("at"), self.tz),
                    detail=str(item.get("detail") or ""),
                ))
            elif record == "gap":
                chat_id = str(item.get("chat_id") or "").strip()
                if not chat_id:
                    raise WSError("schema_unrecognized", f"QQ 事件导出第 {line_no} 条 gap 缺少 chat_id")
                self.audit.gaps.append(CoverageGap(
                    chat_id=chat_id,
                    from_cursor=None if item.get("from_cursor") is None else str(item["from_cursor"]),
                    to_cursor=None if item.get("to_cursor") is None else str(item["to_cursor"]),
                    reason=str(item.get("reason") or "未说明"),
                    detected_at=_stamp(item.get("detected_at"), self.tz),
                ))
            elif record == "event":
                self._raw_events.append((line_no, item))
            else:
                raise WSError("schema_unrecognized", f"QQ 事件导出第 {line_no} 条 record 必须是 chat/member/cursor/health/gap/event")

    # ------------------------------------------------------------------ 事件 → 统一模型
    def _ensure_parsed(self) -> None:
        if self._parse_done:
            return
        self._parse_done = True
        seen: set[str] = set()
        for line_no, item in self._raw_events:
            event_type = str(item.get("event_type") or item.get("event") or "").strip().upper()
            if event_type not in SUPPORTED_EVENTS:
                self._audit_ignore(f"unsupported_event:{event_type or 'missing'}", item)
                continue
            payload = item.get("data")
            if not isinstance(payload, dict):
                payload = item.get("event")
            if not isinstance(payload, dict):
                payload = item  # 支持事件字段直接写在顶层
            group_id = str(payload.get("group_openid") or item.get("group_openid") or "").strip()
            if not group_id:
                self._audit_ignore("missing_group_openid", item)
                continue
            captured = _stamp(item.get("captured_at"), self.tz)
            timestamp = _stamp(payload.get("timestamp"), self.tz) or captured
            if timestamp is None:
                self._audit_ignore("missing_timestamp", item)
                continue
            degraded: list[str] = []
            if not payload.get("timestamp") and captured is not None:
                degraded.append("timestamp_from_capture")
            chat = self._chats.get(group_id)
            if chat is None:
                chat = Chat(id=group_id, name=f"QQ群 {group_id}", platform=PLATFORM, kind="group")
                self._chats[group_id] = chat
                self._members.setdefault(group_id, {})
            author = payload.get("author") if isinstance(payload.get("author"), dict) else {}
            member_openid = str(author.get("member_openid") or "").strip()
            author_id = str(author.get("id") or "").strip()
            display = str(author.get("member_nickname") or author.get("username") or "").strip()
            raw_id = str(payload.get("id") or "").strip()
            if not raw_id:
                degraded.append("missing_message_id")
            if not member_openid and not author_id:
                degraded.append("missing_sender_id")
            seed = "|".join([
                group_id, str(item.get("cursor") or ""), timestamp.isoformat(),
                member_openid or author_id or display, raw_id, str(payload.get("content") or ""),
            ])
            sender_id = member_openid or author_id or "unknown:" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:10]
            msg_id = raw_id or "qoe-" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
            app_id = str(item.get("bot_app_id") or self.bot_app_id or "unknown")
            dedupe_key = "|".join([self.type_name, app_id, group_id, msg_id])
            if dedupe_key in seen:
                self.audit.duplicate_events += 1
                continue
            cursor = item.get("cursor", payload.get("cursor"))
            # 重叠判定只看已经读入的事件游标；导出末尾的 checkpoint 不能提前影响判定。
            current = self._event_cursors.get(group_id)
            if cursor is not None and current is not None:
                left, right = _cursor_value(cursor), _cursor_value(current)
                if left is not None and right is not None and left < right:
                    self.audit.overlapped_events += 1
            if cursor is not None:
                self._event_cursors[group_id] = _newer(current, cursor)

            mtype_raw = payload.get("message_type")
            try:
                mtype_num = int(mtype_raw) if mtype_raw is not None else None
            except (TypeError, ValueError):
                mtype_num = None
            attachments_raw = payload.get("attachments")
            attachments = [a for a in attachments_raw if isinstance(a, dict)] if isinstance(attachments_raw, list) else []
            mtype = MESSAGE_TYPE_MAP.get(mtype_num, "")
            if mtype_num is None:
                degraded.append("missing_message_type")
            elif mtype_num not in MESSAGE_TYPE_MAP:
                degraded.append("unknown_message_type")
            if not mtype:
                mtype = self._type_from_attachments(attachments) or "unknown"
            if "content" not in payload:
                degraded.append("missing_content")
            text = str(payload.get("content") or "")
            if mtype in ("text", "quote") and "urls" not in payload and "urls" not in item:
                urls = URL_RE.findall(text)
                if urls:
                    payload_urls = urls
                else:
                    payload_urls = None
            else:
                payload_urls = None

            extra: dict[str, Any] = {
                "platform": PLATFORM,
                "account": app_id,
                "event_type": event_type,
                "collection_method": COLLECTION_METHOD,
                "evidence_quality": "reported",
                "capture_mode": "offline_export",
                "dedupe_key": dedupe_key,
                "raw_message_id": raw_id or None,
                "cursor": str(cursor) if cursor is not None else None,
                "group_openid": group_id,
                "sender_openid": author_id or None,
                "sender_role": str(author.get("member_role") or "") or None,
                "attachments": [
                    {
                        "name": str(a.get("filename") or a.get("name") or "附件"),
                        "mime": str(a.get("content_type") or a.get("mime") or "") or None,
                        "size": a.get("size"),
                    }
                    for a in attachments
                ],
                "degraded": bool(degraded),
                "degradation_reasons": degraded,
            }
            if payload_urls:
                extra["urls"] = payload_urls
            mentions = payload.get("mentions")
            normalized: list[dict[str, Any]] = []
            if isinstance(mentions, list):
                for mention in mentions:
                    if isinstance(mention, dict):
                        normalized.append({
                            "uid": str(mention.get("member_openid") or mention.get("id") or ""),
                            "name": str(mention.get("username") or ""),
                            "is_all": bool(mention.get("is_all")),
                        })
            if "<@all>" in text:
                normalized.append({"uid": "", "name": "all", "is_all": True})
            if normalized:
                extra["mentions"] = normalized
            if event_type == AT_EVENT:
                extra["addressed_to_bot"] = True
            if mtype == "quote":
                scene = payload.get("message_scene") if isinstance(payload.get("message_scene"), dict) else {}
                ext = scene.get("ext") if isinstance(scene.get("ext"), list) else []
                ref = next((str(x).split("=", 1)[1] for x in ext if str(x).startswith("ref_msg_idx=")), "")
                quote_text = ""
                elements = payload.get("msg_elements") if isinstance(payload.get("msg_elements"), list) else []
                for element in elements:
                    if isinstance(element, dict) and str(element.get("type") or "") in ("1", "text"):
                        quote_text = str(element.get("content") or element.get("text") or "")
                        break
                extra["quote"] = {"seq": ref, "sender_id": "", "sender_name": "", "text": quote_text}
            if item.get("captured_at") is not None:
                extra["captured_at"] = str(item["captured_at"])
            if degraded:
                self.audit.degraded_events.append({
                    "dedupe_key": dedupe_key, "event_type": event_type, "reasons": degraded,
                })

            seen.add(dedupe_key)
            self.audit.accepted_events += 1
            message = Message(
                msg_id=dedupe_key, chat_id=group_id, chat_name=chat.name,
                sender_id=sender_id, sender_name=display or sender_id,
                timestamp=timestamp, type=mtype if mtype in MESSAGE_TYPES else "unknown",
                text=text, extra=extra,
                server_id=raw_id or None,
                is_self=self.is_me(member_openid, display)
                or (not member_openid and self.is_me(author_id, display)),
            )
            # canonical 字段：事件导出仍是 export（reported），绝不声称 live_full。
            apply_canonical_fields(
                message,
                source_ref=f"qq_official_events:{self.path.name}#{line_no}",
                owner_ids=self.me.get("ids") or (),
                owner_names=self.me.get("names") or (),
            )
            self._parsed.setdefault(group_id, []).append(message)

        for chat in self._chats.values():
            msgs = self._parsed.setdefault(chat.id, [])
            msgs.sort(key=lambda m: (m.timestamp, m.msg_id))
            chat.last_time = msgs[-1].timestamp if msgs else None
            if chat.id in self._event_cursors:
                key = chat.id
                self.audit.cursors[key] = _newer(self.audit.cursors.get(key), self._event_cursors[key])

    @staticmethod
    def _type_from_attachments(attachments: list[dict[str, Any]]) -> str:
        for attachment in attachments:
            mime = str(attachment.get("content_type") or attachment.get("mime") or "").lower()
            if mime.startswith("image/"):
                return "image"
            if mime.startswith("voice/") or mime.startswith("audio/"):
                return "voice"
            if mime.startswith("video/"):
                return "video"
            if attachment.get("filename") or attachment.get("name"):
                return "file"
        return ""

    def _audit_ignore(self, reason: str, item: dict[str, Any]) -> None:
        self.audit.ignored_events[reason] = self.audit.ignored_events.get(reason, 0) + 1

    # ------------------------------------------------------------------ Source 接口
    def list_chats(self, include_private: bool = False) -> list[Chat]:
        self._ensure_parsed()
        result = []
        for chat in self._chats.values():
            if chat.kind == "private" and not include_private:
                continue
            if chat.member_count is None and self._members.get(chat.id):
                chat.member_count = len(self._members[chat.id])
            result.append(chat)
        return result

    def members(self, chat_id: str) -> dict[str, Member]:
        return self._members.get(chat_id, {})

    def messages(self, chat: Chat, since: datetime, until: datetime) -> list[Message]:
        self._ensure_parsed()
        return [m for m in self._parsed.get(chat.id, []) if since <= m.timestamp < until]

    def latest_time(self) -> datetime | None:
        self._ensure_parsed()
        times = [m.timestamp for msgs in self._parsed.values() for m in msgs]
        return max(times, default=None)

    def coverage(self) -> CoverageAudit:
        """导出层的覆盖审计；供离线核对和 doctor 使用。"""
        self._ensure_parsed()
        return self.audit

    def doctor(self) -> dict[str, Any]:
        self._ensure_parsed()
        messages = [m for msgs in self._parsed.values() for m in msgs]
        times = [m.timestamp for m in messages]
        health = self.audit.health
        warnings = [
            "这是官方网关事件的离线导出，不代表程序已连接 QQ、已开启全量消息或已实时覆盖",
            "GROUP_MESSAGE_CREATE 需群主在 QQ 客户端开启「接收所有消息」并订阅 GROUP_AND_C2C_EVENT；本层只读取导出结果，不核实权限",
            f"群 OpenID / 成员 OpenID 不是 QQ 号码；来源健康状态：{health.state}",
        ]
        if self.audit.gaps:
            warnings.append(f"导出记录了 {len(self.audit.gaps)} 段采集缺口，缺口内的消息不得视为已覆盖")
        if self.audit.degraded_events:
            warnings.append(f"{len(self.audit.degraded_events)} 条事件字段缺失后降级处理；不得当成完整证据")
        if self.audit.ignored_events:
            warnings.append(f"{sum(self.audit.ignored_events.values())} 条导出事件未被接受，见 coverage.ignored_events")
        if any(m.extra.get("event_type") == AT_EVENT for m in messages):
            warnings.append("导出中包含 GROUP_AT_MESSAGE_CREATE：这类事件只覆盖 @ 机器人的消息，不能证明全量模式")
        return {
            "ok": True,
            "type": self.type_name,
            "platform": PLATFORM,
            "collection_method": COLLECTION_METHOD,
            "live_collection": False,
            "official_event_docs": OFFICIAL_EVENT_DOCS,
            "root": str(self.path),
            "groups": sum(c.kind == "group" for c in self._chats.values()),
            "private_chats": sum(c.kind == "private" for c in self._chats.values()),
            "messages": len(messages),
            "earliest": min(times).isoformat(timespec="seconds") if times else None,
            "latest": max(times).isoformat(timespec="seconds") if times else None,
            "health": health.to_dict(),
            "coverage": self.audit.to_dict(),
            "warnings": warnings,
        }


__all__ = [
    "QqOfficialEventSource", "CoverageAudit", "CoverageGap", "HealthSample",
    "FULL_EVENT", "AT_EVENT", "SUPPORTED_EVENTS", "PLATFORM", "COLLECTION_METHOD",
]
