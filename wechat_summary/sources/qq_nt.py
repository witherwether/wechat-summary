"""NTQQ 已解密明文 SQLite 副本的只读、有限适配器。

支持公开资料记录的 group_msg_table 数字列和 40800 Protobuf 的常见消息段。
不包含取钥、SQLCipher 解密、进程访问、协议端或官方 Bot 能力。字段不符时拒绝解析。
"""
from __future__ import annotations

import hashlib
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from ..errors import WSError
from ..intelligence.evidence import apply_canonical_fields
from ..models import Chat, Member, Message
from ..parsing import URL_RE
from .base import Source

SQLITE_MAGIC = b"SQLite format 3\x00"
REQUIRED_COLUMNS = frozenset({"40001", "40003", "40020", "40021", "40050", "40800"})
OPTIONAL_COLUMNS = ("40013", "40033", "40090", "40093", "40011", "40012", "40850", "40100")


def _connect_ro(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA query_only = ON")
    return con


def _check_plain_sqlite(path: Path) -> None:
    if not path.is_file():
        raise WSError("source_not_found", f"NTQQ 明文副本不存在：{path}")
    try:
        with path.open("rb") as fh:
            magic = fh.read(16)
    except OSError as exc:
        raise WSError("database_unreadable", f"无法读取 NTQQ 副本：{exc}") from exc
    if magic != SQLITE_MAGIC:
        raise WSError(
            "database_unreadable",
            "NTQQ 输入不是明文 SQLite；本适配器不取钥、不解密，请提供有权处理的已解密副本",
            hint="不要把原始 nt_msg.db 当作明文输入；真实解密与版本验证步骤见 docs/qq-support.md。",
        )


# ---------------------------------------------------------------- 最小 Protobuf wire 解码
def _varint(data: bytes, offset: int) -> tuple[int, int]:
    value = 0
    for shift in range(0, 70, 7):
        if offset >= len(data):
            raise ValueError("truncated varint")
        byte = data[offset]
        offset += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, offset
    raise ValueError("varint too long")


def pb_fields(data: bytes) -> Iterator[tuple[int, int, Any]]:
    """产生 (field_number, wire_type, value)；只接受标准 wire type 0/1/2/5。"""
    offset = 0
    count = 0
    while offset < len(data):
        count += 1
        if count > 100_000:
            raise ValueError("too many protobuf fields")
        key, offset = _varint(data, offset)
        number, wire = key >> 3, key & 7
        if not number:
            raise ValueError("invalid protobuf field")
        if wire == 0:
            value, offset = _varint(data, offset)
        elif wire == 1:
            if offset + 8 > len(data):
                raise ValueError("truncated fixed64")
            value, offset = data[offset:offset + 8], offset + 8
        elif wire == 2:
            size, offset = _varint(data, offset)
            if size < 0 or offset + size > len(data):
                raise ValueError("truncated bytes")
            value, offset = data[offset:offset + size], offset + size
        elif wire == 5:
            if offset + 4 > len(data):
                raise ValueError("truncated fixed32")
            value, offset = data[offset:offset + 4], offset + 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire}")
        yield number, wire, value


def _field_map(data: bytes) -> dict[int, list[Any]]:
    result: dict[int, list[Any]] = {}
    for number, _wire, value in pb_fields(data):
        result.setdefault(number, []).append(value)
    return result


def _text(values: list[Any] | None) -> str:
    if not values:
        return ""
    value = values[0]
    if isinstance(value, bytes):
        return value.decode("utf-8", "replace").strip()
    return ""


def _int(values: list[Any] | None) -> int:
    return values[0] if values and isinstance(values[0], int) else 0


def parse_qq_body(body: Any) -> tuple[str, str, dict[str, Any]]:
    """解析常见 40800 消息段；畸形载荷降级为 unknown，不猜正文。"""
    if not isinstance(body, (bytes, bytearray, memoryview)) or not body:
        return "unknown", "[无正文]", {}
    raw = bytes(body)
    if len(raw) > 64 * 1024 * 1024:
        return "unknown", "[正文过大，未解析]", {"parse_warning": "body_too_large"}
    extra: dict[str, Any] = {}
    parts: list[str] = []
    kinds: list[str] = []
    mentions: list[dict[str, Any]] = []
    quote: dict[str, Any] = {}
    warnings: list[str] = []
    try:
        top = pb_fields(raw)
        for number, wire, segment in top:
            if number != 40800 or wire != 2:
                continue
            # L2 wire format (measured on 9.9.37): 40800 wraps 45001 marker, 45002 type,
            # 45101 body, 45102/45105 mentions, 45402 filename, 47402/47403/47423 quote.
            fields = _field_map(segment)
            content_type = _int(fields.get(45002))
            text = _text(fields.get(45101))
            if content_type == 1 and not text:
                # A missing body is a data defect, not a reason to abort the batch.
                warnings.append("body_missing")
            if _int(fields.get(45102)) == 2:
                for raw_uid in fields.get(45105) or []:
                    uid = _text([raw_uid])
                    if uid:
                        mentions.append({
                            "uid": uid, "qq": 0, "is_all": False, "name": uid.lstrip("@"),
                        })
            nested = next((v for v in fields.get(47423) or [] if isinstance(v, (bytes, bytearray))), None)
            if nested is not None or content_type == 7:
                nested_fields = _field_map(bytes(nested)) if nested is not None else {}
                # 47403 is a varint uin, NOT a uid string; do not pretend otherwise.
                # Mirror a non-zero uin into sender_id so triage/evidence can compare it
                # with configured owner ids as structural evidence (quote-of-owner).
                sender_uin = _int(fields.get(47403))
                quote = {
                    "seq": _int(fields.get(47402)),
                    "sender_uin": sender_uin,
                    "text": _text(nested_fields.get(45101)),
                    "type": _int(nested_fields.get(45002)),
                }
                if sender_uin:
                    quote["sender_id"] = str(sender_uin)
                if not text:
                    kinds.append("quote")
                    continue
            if content_type in (2, 3, 4, 5, 6):
                filename = _text(fields.get(45402))
                if filename:
                    text = filename
            kind = {
                1: "text", 2: "image", 3: "file", 4: "voice", 5: "video",
                6: "emoji", 7: "quote", 8: "system", 10: "link", 16: "forward",
            }.get(content_type, "text" if text else "unknown")
            if kind == "file" and re.search(r"\.(mp4|mov|mkv|avi|wmv|flv|m4v)$", text, re.I):
                kind = "video"
            if text:
                parts.append(text)
            kinds.append(kind)
    except (ValueError, TypeError) as exc:
        return "unknown", "[无法解析的 QQ 消息]", {"parse_warning": str(exc)[:120]}

    if warnings:
        extra["warnings"] = list(dict.fromkeys(warnings))
        extra["parse_warning"] = "body_missing" if "body_missing" in warnings else warnings[0]
    if quote:
        extra["quote"] = quote
    if mentions:
        extra["mentions"] = mentions
    unique_kinds = list(dict.fromkeys(kinds))
    if unique_kinds:
        extra["contains_types"] = unique_kinds
    if quote and parts:
        mtype = "quote"
    elif "text" in kinds:
        mtype = "text"
    else:
        priority = ("link", "forward", "file", "video", "image", "voice", "emoji", "system", "quote")
        mtype = next((k for k in priority if k in kinds), "unknown")
    text = " | ".join(parts).strip()
    placeholders = {
        "image": "[图片]", "voice": "[语音]", "video": "[视频]", "emoji": "[表情]",
        "file": "[文件]", "forward": "[合并转发]", "link": "[链接]", "quote": "[引用回复]",
        "system": "[系统消息]", "unknown": "[未识别 QQ 消息]",
    }
    if not text and "body_missing" not in warnings:
        text = placeholders[mtype]
    elif mtype in ("image", "voice", "video", "emoji", "file", "forward", "link"):
        text = placeholders[mtype] + " " + text
    if mtype == "link":
        urls = URL_RE.findall(text)
        if urls:
            extra["url"] = urls[0]
    if mtype in ("text", "quote"):
        urls = URL_RE.findall(text)
        if urls:
            extra["urls"] = urls
    return mtype, text, extra


class QqNtSource(Source):
    """只支持群消息主表；真实版本必须先在脱敏合成样本上复核字段。"""

    type_name = "qq_nt"
    platform = "qq"

    def __init__(
        self, path: str, *, tz, me=None, group_info_path: str | None = None,
        stats_only: bool = False, allow_real: bool = False,
    ):
        super().__init__(tz=tz, me=me)
        self.path = Path(path).expanduser()
        self._group_info_path_arg = Path(group_info_path).expanduser() if group_info_path else None
        # 未获 fortuna 单独授权时只接受合成夹具；真实库路径必须显式开启。
        if not allow_real and (
            "synthetic" not in self.path.name.lower()
            or (self._group_info_path_arg and "synthetic" not in self._group_info_path_arg.name.lower())
        ):
            raise WSError(
                "real_db_not_authorized",
                "只接受合成夹具；真实 NTQQ 库需 fortuna 单独授权并显式传 --allow-real-nt-db",
                hint="先用合成 fixture 验证结构与计数；不要在生产库上试探字段含义。",
            )
        self.stats_only = bool(stats_only)
        self._read_at = datetime.now(tz).isoformat(timespec="seconds")
        _check_plain_sqlite(self.path)
        self._con = _connect_ro(self.path)
        self._group_info_path = self._group_info_path_arg
        self._group_info: sqlite3.Connection | None = None
        if self._group_info_path:
            _check_plain_sqlite(self._group_info_path)
            self._group_info = _connect_ro(self._group_info_path)
        self._columns = self._table_columns(self._con, "group_msg_table")
        missing = REQUIRED_COLUMNS - self._columns
        if missing:
            self.close()
            raise WSError(
                "schema_unrecognized",
                "NTQQ group_msg_table 字段与已验证结构不符，已停止解析",
                hint="不要猜列含义；先为新 QQ 版本建立脱敏 fixture 并更新字段映射。",
                details={"missing_columns": sorted(missing)},
            )
        self._select_columns = [c for c in OPTIONAL_COLUMNS if c in self._columns]
        self._chats_cache: list[Chat] | None = None
        self._members_cache: dict[str, dict[str, Member]] = {}
        self._group_names: dict[str, str] | None = None
        # 无时间戳行不属于任何时间窗；显式 opt-in 时每群最多放出一次。
        self._undated_emitted: set[str] = set()

    def close(self) -> None:
        for con in (self._con, self._group_info):
            if con is not None:
                con.close()
        self._group_info = None

    @staticmethod
    def _table_columns(con: sqlite3.Connection, table: str) -> set[str]:
        try:
            return {str(row[1]) for row in con.execute(f'PRAGMA table_info("{table}")')}
        except sqlite3.Error as exc:
            raise WSError("database_unreadable", f"无法检查 NTQQ 表结构：{exc}") from exc

    @staticmethod
    def _group_code(value: Any) -> str:
        return str(value or "").strip()

    @staticmethod
    def _chat_id(group_code: str) -> str:
        return f"qq-group:{group_code}"

    def _load_group_names(self) -> dict[str, str]:
        if self._group_names is not None:
            return self._group_names
        names: dict[str, str] = {}
        if self._group_info:
            for table in ("group_list", "group_detail_info_ver1"):
                cols = self._table_columns(self._group_info, table)
                if {"60001", "60007"} <= cols:
                    for row in self._group_info.execute(f'SELECT "60001", "60007" FROM "{table}"'):
                        code, name = self._group_code(row[0]), str(row[1] or "").strip()
                        if code and name:
                            names[code] = name
        self._group_names = names
        return names

    def list_chats(self, include_private: bool = False) -> list[Chat]:
        if self._chats_cache is not None:
            return list(self._chats_cache)
        names = self._load_group_names()
        chats: list[Chat] = []
        sql = 'SELECT "40021", MAX("40050") FROM group_msg_table GROUP BY "40021"'
        for row in self._con.execute(sql):
            code = self._group_code(row[0])
            if not code:
                continue
            ts = int(row[1] or 0)
            chats.append(Chat(
                id=self._chat_id(code),
                name=names.get(code) or f"QQ群 {code}",
                member_count=self._member_count(code),
                last_time=datetime.fromtimestamp(ts, timezone.utc).astimezone(self.tz) if ts else None,
                platform="qq",
                kind="group",
            ))
        chats.sort(key=lambda c: c.id)
        self._chats_cache = chats
        return list(chats)

    def _member_count(self, code: str) -> int | None:
        if not self._group_info:
            return None
        cols = self._table_columns(self._group_info, "group_member3")
        if "60001" not in cols:
            return None
        row = self._group_info.execute('SELECT COUNT(*) FROM group_member3 WHERE "60001" = ?', (code,)).fetchone()
        return int(row[0]) if row else None

    @staticmethod
    def _where_chat(chat: Chat) -> str:
        return chat.id.removeprefix("qq-group:")

    def members(self, chat_id: str) -> dict[str, Member]:
        if chat_id in self._members_cache:
            return self._members_cache[chat_id]
        code = self._where_chat(Chat(chat_id, ""))
        optional = [c for c in ("40033", "40090", "40093") if c in self._columns]
        columns = ", ".join(f'"{c}"' for c in ("40020", *optional))
        result: dict[str, Member] = {}
        sql = f'SELECT {columns} FROM group_msg_table WHERE "40021" = ? ORDER BY "40050", "40001"'
        for row in self._con.execute(sql, (code,)):
            values = dict(row)
            uid = str(values.get("40020") or "").strip()
            qq = str(values.get("40033") or "").strip()
            sender = uid or qq
            if not sender:
                continue
            card = str(values.get("40090") or "").strip()
            nick = str(values.get("40093") or "").strip()
            result[sender] = Member(sender, nick_name=nick, alias=qq, group_nick=card)
        self._members_cache[chat_id] = result
        return result

    def _row_select(self) -> str:
        # rowid 是 source_ref；不是消息正文，也不是平台消息 ID。
        columns = ["40001", "40003", "40020", "40021", "40050", "40800", *self._select_columns]
        # Alias rowid explicitly: quoted "rowid" can collide with a numeric column name in dict(row).
        return "rowid AS nt_rowid, " + ", ".join(f'"{c}"' for c in columns)

    def _dated_rows(self, chat: Chat, since: datetime, until: datetime) -> list[sqlite3.Row]:
        # 无时间戳行（40050 NULL/0）不属于任何 [since, until) 窗口，绝不在窗口查询里返回。
        sql = (
            f'SELECT {self._row_select()} FROM group_msg_table WHERE "40021" = ? '
            'AND "40050" > 0 AND "40050" >= ? AND "40050" < ? '
            'ORDER BY "40050", "40003", "40001", rowid'
        )
        return list(self._con.execute(
            sql, (self._where_chat(chat), int(since.timestamp()), int(until.timestamp())),
        ))

    def _undated_rows(self, chat: Chat) -> list[sqlite3.Row]:
        sql = (
            f'SELECT {self._row_select()} FROM group_msg_table WHERE "40021" = ? '
            'AND ("40050" IS NULL OR "40050" = 0) ORDER BY rowid'
        )
        return list(self._con.execute(sql, (self._where_chat(chat),)))

    def messages(
        self, chat: Chat, since: datetime, until: datetime, *, include_undated: bool = False,
    ) -> list[Message]:
        """窗口内带平台时钟的消息；无时间戳行不会随窗口数重复出现。

        默认不返回无时间戳行。确需把它们并入一次全量导出时，用
        include_undated=True（每个群每个实例最多放出一次）或独立调用
        undated_messages(chat)；不要在每个窗口都 opt-in。
        """
        rows = self._dated_rows(chat, since, until)
        if include_undated and chat.id not in self._undated_emitted:
            rows.extend(self._undated_rows(chat))
            self._undated_emitted.add(chat.id)
        return self._convert_rows(chat, rows)

    def undated_messages(self, chat: Chat) -> list[Message]:
        """无时间戳行单独成桶：一次取全，sent_at 保持 None，不冒充 captured_at。"""
        self._undated_emitted.add(chat.id)
        return self._convert_rows(chat, self._undated_rows(chat))

    def _convert_rows(self, chat: Chat, rows: list[sqlite3.Row]) -> list[Message]:
        members = self.members(chat.id)
        result: list[Message] = []
        for row in rows:
            values = dict(row)
            uid = str(values.get("40020") or "").strip()
            qq = str(values.get("40033") or "").strip()
            # 实测有约 1.5% 的行没有发送者；绝不继承上一条，也不挂到 "unknown" 人身上。
            sender_unknown = not (uid or qq)
            sender_id = "" if sender_unknown else (uid or qq)
            member = members.get(sender_id)
            card = str(values.get("40090") or "").strip()
            nick = str(values.get("40093") or "").strip()
            sender_name = (
                "系统消息" if sender_unknown
                else card or nick or (member.display() if member else "") or qq or uid or "未知成员"
            )
            mtype, text, extra = parse_qq_body(values.get("40800"))
            raw_ts = values.get("40050")
            # 没有数据库时间就是 None，绝不用读取时间 captured_at 冒充平台时间。
            sent_at = (
                datetime.fromtimestamp(int(raw_ts), timezone.utc).astimezone(self.tz).isoformat(timespec="seconds")
                if raw_ts not in (None, 0) else None
            )
            ts = datetime.fromisoformat(sent_at) if sent_at else datetime.fromtimestamp(0, timezone.utc)
            if self.stats_only:
                # 仅统计：保留类型/成员/时间/缺口，正文和引用文本一律不输出。
                text = ""
                extra.pop("urls", None)
                extra.pop("url", None)
                quote = extra.get("quote")
                if isinstance(quote, dict):
                    quote.pop("text", None)
                extra["text_redacted"] = True
            if raw_ts in (None, 0):
                # 结构化标注：来源没有平台时钟；与 stats().gaps 的真实行数一致。
                extra["sent_time_unknown"] = True
            extra.update({
                "platform": "qq",
                "collection_method": "ntqq_plaintext_copy",
                "evidence_quality": "observed",
                "confidence": "observed",
                "captured_at": self._read_at,
                "sent_at": sent_at,
                "chat_kind": "group",
                "qq_seq": values.get("40003"),
                "qq_msg_type": values.get("40011"),
                "qq_subtype": values.get("40012"),
                "at_flag": values.get("40100"),
            })
            if sender_unknown:
                # 宁可显示系统消息，也不要污染人物画像或 coverage 计数。
                mtype = "system"
                extra["sender_unknown"] = True
                extra["exclude_from_profiles"] = True
            outer_reply = values.get("40850")
            if outer_reply:
                extra.setdefault("quote", {})["seq"] = outer_reply
            raw_id = str(values.get("40001") or "")
            seed = f"{chat.id}|{raw_id}|{values.get('40003')}|{values.get('40050')}"
            msg_id = "n" + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]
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
                raw_type=values.get("40011"),
                server_id=raw_id or None,
                is_self=self.is_me(sender_id, sender_name),
            )
            # ntqq_plaintext_copy → ntqq_db；离线副本没有逐条采集时间，captured_at 留空。
            apply_canonical_fields(
                message,
                source_ref=f"qq_nt:{self.path.name}:rowid:{values.get('nt_rowid')}",
                owner_ids=self.me.get("ids") or (),
                owner_names=self.me.get("names") or (),
            )
            # canonical_fields 从模型时间戳写 sent_at；无数据库时间时必须改回 None。
            extra["sent_at"] = sent_at
            result.append(message)
        # 若引用目标也在本时间窗内，补齐可验证的被回复人。
        by_seq = {str(m.extra.get("qq_seq")): m for m in result if m.extra.get("qq_seq") is not None}
        for message in result:
            quote = message.extra.get("quote")
            if quote and not quote.get("sender_id") and quote.get("seq") is not None:
                target = by_seq.get(str(quote["seq"]))
                if target:
                    quote["sender_id"] = target.sender_id
                    quote["sender_name"] = target.sender_name
                    quote.setdefault("text", target.text[:200])
        return result

    def latest_time(self) -> datetime | None:
        row = self._con.execute('SELECT MAX("40050") FROM group_msg_table').fetchone()
        return datetime.fromtimestamp(int(row[0]), timezone.utc).astimezone(self.tz) if row and row[0] else None

    def earliest_time(self) -> datetime | None:
        row = self._con.execute('SELECT MIN("40050") FROM group_msg_table WHERE "40050" > 0').fetchone()
        return datetime.fromtimestamp(int(row[0]), timezone.utc).astimezone(self.tz) if row and row[0] else None

    def stats(self) -> dict[str, Any]:
        """仅统计：表结构、表数、消息数、时间范围和缺口；绝不返回正文。"""
        tables = [
            str(row[0]) for row in self._con.execute(
                "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
            ) if not str(row[0]).startswith("sqlite_")
        ]
        counts: dict[str, int] = {}
        schema: dict[str, list[dict[str, Any]]] = {}
        for table in tables:
            counts[table] = int(self._con.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
            schema[table] = [
                {"name": str(row[1]), "type": str(row[2])}
                for row in self._con.execute(f'PRAGMA table_info("{table}")')
            ]
        total = counts.get("group_msg_table", 0)
        undated = int(self._con.execute(
            'SELECT COUNT(*) FROM group_msg_table WHERE "40050" IS NULL OR "40050" = 0'
        ).fetchone()[0])
        latest, earliest = self.latest_time(), self.earliest_time()
        gaps: list[dict[str, Any]] = []
        if undated:
            gaps.append({"reason": "sent_time_unknown", "count": undated})
        gaps.append({"reason": "not_full_source", "count": total})
        return {
            "source_kind": "ntqq_db",
            "confidence": "observed",
            "stats_only": self.stats_only,
            "text_exported": False,
            "tables": tables,
            "table_counts": counts,
            "table_schema": schema,
            "messages": total,
            "undated_messages": undated,
            "earliest": earliest.isoformat(timespec="seconds") if earliest else None,
            "latest": latest.isoformat(timespec="seconds") if latest else None,
            "gaps": gaps,
        }

    def doctor(self) -> dict[str, Any]:
        latest, earliest = self.latest_time(), self.earliest_time()
        count = self._con.execute("SELECT COUNT(*) FROM group_msg_table").fetchone()[0]
        return {
            "ok": True,
            "type": self.type_name,
            "platform": "qq",
            "collection_method": "ntqq_plaintext_copy",
            "root": str(self.path),
            "group_info": str(self._group_info_path) if self._group_info_path else None,
            "groups": len(self.list_chats()),
            "messages": count,
            "earliest": earliest.isoformat(timespec="seconds") if earliest else None,
            "latest": latest.isoformat(timespec="seconds") if latest else None,
            "validated_columns": sorted(REQUIRED_COLUMNS),
            "stats": self.stats(),
            "warnings": [
                "仅读取已解密的明文副本；本仓库不取钥、不解密、不访问 QQ 进程",
                "当前仅验证 group_msg_table 常见文本/媒体/引用段；私聊和全部富媒体尚未覆盖",
                "字段按公开 9.9.27/9.9.36 资料实现；其他版本必须先做合成 fixture 复核",
                "离线副本可能落后或缺少未同步消息；WAL 快照应由用户选择的可信工具处理",
                "本地库原始行是 observed，不是亲耳听到；导出/转贴是 reported，只有 live_full 才可能算 heard",
                "正文是否入库/导出需 fortuna 单独授权；stats 模式不返回任何正文",
            ],
        }
