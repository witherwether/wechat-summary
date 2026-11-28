"""QQ 用户导出 / 脱敏 JSONL 中立格式适配器。

这里读取的是用户主动提供的记录，不是 QQ 数据库，也不是官方 Bot 的全群监听。
每行一个对象：record=chat / member / message。完整格式见 docs/qq-support.md。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from ..errors import WSError
from ..intelligence.evidence import apply_canonical_fields
from ..models import MESSAGE_TYPES, Chat, Member, Message
from ..parsing import URL_RE
from .base import Source
from .json_source import _parse_time


class QqJsonlSource(Source):
    type_name = "qq_jsonl"
    platform = "qq"

    def __init__(self, path: str, *, tz, me=None):
        super().__init__(tz=tz, me=me)
        self.path = Path(path).expanduser()
        if not self.path.is_file():
            raise WSError("source_not_found", f"QQ JSONL 数据源不存在：{self.path}")
        self._chats: dict[str, Chat] = {}
        self._members: dict[str, dict[str, Member]] = {}
        self._raw_messages: list[tuple[int, dict[str, Any]]] = []
        self._parsed: dict[str, list[Message]] = {}
        self._message_ids: set[str] = set()
        self._load()

    def _load(self) -> None:
        try:
            lines = self.path.read_text(encoding="utf-8-sig").splitlines()
        except OSError as exc:
            raise WSError("database_unreadable", f"无法读取 QQ JSONL：{exc}") from exc
        for line_no, raw in enumerate(lines, 1):
            if not raw.strip():
                continue
            try:
                item = json.loads(raw)
            except ValueError as exc:
                raise WSError("schema_unrecognized", f"QQ JSONL 第 {line_no} 行不是合法 JSON：{exc}") from exc
            if not isinstance(item, dict):
                raise WSError("schema_unrecognized", f"QQ JSONL 第 {line_no} 行必须是对象")
            record = item.get("record")
            if record == "chat":
                chat_id = str(item.get("id") or "").strip()
                if not chat_id:
                    raise WSError("schema_unrecognized", f"QQ JSONL 第 {line_no} 行 chat 缺少 id")
                kind = str(item.get("kind") or "group").lower()
                if kind not in ("group", "private"):
                    raise WSError("schema_unrecognized", f"QQ JSONL 第 {line_no} 行 kind 只能是 group/private")
                self._chats[chat_id] = Chat(
                    id=chat_id,
                    name=str(item.get("name") or chat_id),
                    remark=str(item.get("remark") or ""),
                    member_count=item.get("member_count"),
                    platform="qq",
                    kind=kind,
                )
                self._members.setdefault(chat_id, {})
            elif record == "member":
                chat_id = str(item.get("chat_id") or "").strip()
                username = str(item.get("username") or item.get("id") or "").strip()
                if not chat_id or not username:
                    raise WSError("schema_unrecognized", f"QQ JSONL 第 {line_no} 行 member 缺少 chat_id/username")
                self._members.setdefault(chat_id, {})[username] = Member(
                    username=username,
                    nick_name=str(item.get("nick_name") or ""),
                    remark=str(item.get("remark") or ""),
                    alias=str(item.get("alias") or ""),
                    group_nick=str(item.get("group_nick") or ""),
                )
            elif record == "message":
                self._raw_messages.append((line_no, item))
            else:
                raise WSError("schema_unrecognized", f"QQ JSONL 第 {line_no} 行 record 必须是 chat/member/message")

        # 允许只导出消息；缺少的会话元数据用脱敏 ID 补齐。
        for _line_no, item in self._raw_messages:
            chat_id = str(item.get("chat_id") or "").strip()
            if not chat_id:
                raise WSError("schema_unrecognized", "QQ message 记录缺少 chat_id")
            if chat_id not in self._chats:
                self._chats[chat_id] = Chat(
                    id=chat_id,
                    name=str(item.get("chat_name") or chat_id),
                    platform="qq",
                    kind=str(item.get("chat_kind") or "group"),
                )
                self._members.setdefault(chat_id, {})

    def _parse_all(self, chat: Chat) -> list[Message]:
        if chat.id in self._parsed:
            return self._parsed[chat.id]
        result: list[Message] = []
        seen: set[str] = set()
        members = self._members.get(chat.id, {})
        for line_no, item in self._raw_messages:
            if str(item.get("chat_id") or "") != chat.id:
                continue
            extra = dict(item.get("extra") or {})
            raw_ts = item.get("timestamp")
            if raw_ts is None or str(raw_ts).strip() == "":
                # 无平台时钟的 OCR 行：timestamp=null 是契约的一部分。只有在
                # extra.sent_time_unknown 显式为真时才接受，绝不静默把空时间当现在。
                if extra.get("sent_time_unknown") is not True:
                    raise WSError(
                        "schema_unrecognized",
                        f"QQ JSONL 第 {line_no} 行 timestamp 为空且未标 sent_time_unknown",
                    )
                stamp = str(extra.get("captured_at") or "").strip()
                try:
                    ts = datetime.fromisoformat(stamp) if stamp else datetime.now(self.tz)
                except ValueError:
                    ts = datetime.now(self.tz)
                extra.update({
                    "sent_at": None,
                    "sent_time_unknown": True,
                    "timestamp_is_capture_not_sent": True,
                })
            else:
                try:
                    ts = _parse_time(raw_ts, self.tz)
                except (TypeError, ValueError) as exc:
                    raise WSError("schema_unrecognized", f"QQ JSONL 第 {line_no} 行 timestamp 无效") from exc
            sender_id = str(item.get("sender_id") or "").strip()
            if not sender_id:
                raise WSError("schema_unrecognized", f"QQ JSONL 第 {line_no} 行 message 缺少 sender_id")
            member = members.get(sender_id)
            sender_name = str(item.get("sender_name") or (member.display() if member else sender_id))
            mtype = str(item.get("message_type") or "text")
            if mtype not in MESSAGE_TYPES:
                mtype = "unknown"
            text = str(item.get("text") or "")
            # 导出方可显式声明 collection_method（如 live_at）；缺省才是 user_export。
            # 绝不把声明覆盖成 user_export，否则 live_at 会被误记为导出、掩盖来源。
            declared_kind = str(extra.get("source_kind") or "").strip().lower()
            declared_confidence = str(extra.get("confidence") or "").strip().lower()
            # JSONL 只是容器：显式 source_kind/confidence 必须透传，不能把 ntqq_db
            # 的 observed 行降级成 user_export/reported。未声明才走 fail-closed 默认。
            evidence_quality = declared_confidence if declared_confidence in (
                "heard", "observed", "reported", "reconstructed",
            ) else "reported"
            extra.update({
                "platform": "qq",
                "collection_method": str(extra.get("collection_method") or "user_export").strip().lower(),
                "source_kind": declared_kind or "user_export",
                "evidence_quality": evidence_quality,
                "chat_kind": chat.kind,
            })
            if declared_confidence in ("heard", "observed", "reported", "reconstructed"):
                extra["confidence"] = declared_confidence
            else:
                extra.pop("confidence", None)  # 缺/非法值仍由 evidence.py fail-closed 到 reported
            if mtype in ("text", "quote") and "urls" not in extra:
                urls = URL_RE.findall(text)
                if urls:
                    extra["urls"] = urls
            msg_id = str(item.get("id") or "").strip()
            if not msg_id:
                clock = extra.get("sent_at") or ts.isoformat(timespec="seconds")
                seed = f"{chat.id}|{line_no}|{clock}|{sender_id}|{text}"
                msg_id = "q" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:10]
            if msg_id in seen or msg_id in self._message_ids:
                raise WSError("schema_unrecognized", f"QQ 导出中消息 ID 重复（会污染跨会话证据索引）：{msg_id}")
            seen.add(msg_id)
            self._message_ids.add(msg_id)
            message = Message(
                msg_id=msg_id,
                chat_id=chat.id,
                chat_name=chat.name,
                sender_id=sender_id,
                sender_name=sender_name,
                timestamp=ts,
                type=mtype,
                text=text,
                extra=extra,
                server_id=str(item["server_id"]) if item.get("server_id") is not None else None,
                is_self=self.is_me(sender_id, sender_name),
            )
            # canonical 证据字段写进 extra；collection_method/evidence_quality 等旧键保留。
            apply_canonical_fields(
                message,
                source_ref=f"qq_jsonl:{self.path.name}#{line_no}",
                owner_ids=self.me.get("ids") or (),
                owner_names=self.me.get("names") or (),
            )
            result.append(message)
        result.sort(key=lambda m: (m.timestamp, m.msg_id))
        self._parsed[chat.id] = result
        return result

    def list_chats(self, include_private: bool = False) -> list[Chat]:
        chats = []
        for chat in self._chats.values():
            if chat.kind == "private" and not include_private:
                continue
            msgs = self._parse_all(chat)
            chat.last_time = msgs[-1].timestamp if msgs else None
            if chat.member_count is None and self._members.get(chat.id):
                chat.member_count = len(self._members[chat.id])
            chats.append(chat)
        return chats

    def members(self, chat_id: str) -> dict[str, Member]:
        return self._members.get(chat_id, {})

    def messages(self, chat: Chat, since: datetime, until: datetime) -> list[Message]:
        return [m for m in self._parse_all(chat) if since <= m.timestamp < until]

    def latest_time(self) -> datetime | None:
        values = [m.timestamp for chat in self._chats.values() for m in self._parse_all(chat)]
        return max(values, default=None)

    def doctor(self) -> dict[str, Any]:
        messages = [m for chat in self._chats.values() for m in self._parse_all(chat)]
        times = [m.timestamp for m in messages]
        return {
            "ok": True,
            "type": self.type_name,
            "platform": "qq",
            "collection_method": "user_export",
            "root": str(self.path),
            "groups": sum(c.kind == "group" for c in self._chats.values()),
            "private_chats": sum(c.kind == "private" for c in self._chats.values()),
            "messages": len(messages),
            "earliest": min(times).isoformat(timespec="seconds") if times else None,
            "latest": max(times).isoformat(timespec="seconds") if times else None,
            "warnings": [
                "这是用户导出/脱敏数据，不代表程序读取了 QQ 数据库或听见了全部群消息",
                "证据质量为 reported；导出完整性与字段真实性需由导出方保证",
            ],
        }
