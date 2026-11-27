"""把粘贴/导出的聊天文本转成 qq_jsonl（离线、reported，不冒充实时全群监听）。

只处理调用方显式给的文本（stdin 或 --file）：不登录、不联网、不读聊天库、不猜身份。
支持两种输入：

1. 极简粘贴行：``群名 | 发言人 | 时间 | 正文 [ | id=xxx uid=yyy @某人]``
2. QQ/微信导出 TXT 的常见时间戳行：
   ``2026-11-27 13:20:00 阿梨(10001): 正文``
   ``[2026-11-27 13:20:00] 阿梨: 正文``
   ``2026-11-27 13:20:00 阿梨`` 后接若干行正文（到下一个时间戳行为止）

不能解析的行连同行号和原因进入 ``rejected``，不静默丢弃。重复粘贴按
``(source_kind, group, platform_id)`` 去重并记入 ``dropped``；同文不同主键
标 ``possible_duplicate`` 并保留。输出永远是 ``source_kind=relay/export``、
``confidence=reported``；没有显式 @ 负责人标记时 addressee=none。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any, Iterable, Sequence

from .errors import WSError
from .intelligence.coverage import merge_messages
from .intelligence.evidence import to_coverage_message
from .models import Message

PIPE_SPLIT = re.compile(r"\s*[|｜]\s*")
TS = r"\[?(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}(?::\d{2})?(?:[.,]\d{1,3})?)\]?"
INLINE_RE = re.compile(rf"^\s*{TS}\s+(.+?)(?:[（(](\d+)[）)])?\s*[:：]\s*(.*)$")
HEADER_RE = re.compile(rf"^\s*{TS}\s+(.+?)(?:[（(](\d+)[）)])?\s*$")
# 粘贴/导出文本不能自己宣称实时或亲听；这类标记按行拒绝，不让来源标记漂移。
BAD_CLAIM_RE = re.compile(
    r"source_kind\s*=\s*(?:live_full|live_at)|confidence\s*=\s*heard|live_full|亲耳听到", re.I,
)


@dataclass
class ParsedLine:
    line_no: int
    group: str
    sender: str
    sender_id: str
    sent_at: str
    text: str
    platform_id: str
    addressee_hint: str = ""

    @property
    def key_source(self) -> str:
        return f"line-{self.line_no}"


@dataclass
class RelayResult:
    records: list[dict[str, Any]] = field(default_factory=list)
    accepted: int = 0
    rejected: list[dict[str, Any]] = field(default_factory=list)
    duplicates: list[dict[str, Any]] = field(default_factory=list)
    dropped: list[dict[str, Any]] = field(default_factory=list)
    groups: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self, *, out: str | None = None, source_kind: str = "relay") -> dict[str, Any]:
        return {
            "ok": True,
            "command": "relay",
            "mode": "offline",
            "out": out,
            "source_kind": source_kind,
            "counts": {
                "accepted_lines": self.accepted,
                "written_messages": sum(1 for r in self.records if r.get("record") == "message"),
                "rejected_lines": len(self.rejected),
                "possible_duplicates": len(self.duplicates),
                "dropped_duplicates": len(self.dropped),
                "groups": len(self.groups),
            },
            "groups": list(self.groups),
            "rejected": list(self.rejected),
            "possible_duplicates": list(self.duplicates),
            "dropped": list(self.dropped),
            "dedupe_key": "(source_kind, group, platform_id)",
            "notes": [
                "只使用显式粘贴/导出的文本；数据标 reported/转述，不代表实时全群监听。",
                "无法解析的行逐行列在 rejected，未静默丢弃；重复粘贴按主键去重并记入 dropped。",
                "addressee 没有显式 @ 负责人标记就是 none，不从正文猜人。",
                "导出/转贴的频率就是覆盖上限：没贴进来的消息一律不在数据里，缺口无法靠本命令补齐。",
            ],
            "not_a_live_feed": True,
        }


def _parse_time(value: str, tz: tzinfo) -> str | None:
    text = str(value or "").strip().strip("[]")
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=tz)
    return parsed.isoformat(timespec="seconds")


def _stable_id(seed: str, prefix: str) -> str:
    return prefix + hashlib.sha1(seed.encode("utf-8")).hexdigest()[:12]


def _meta(extras: Sequence[str]) -> tuple[str | None, str | None, str]:
    text = " ".join(extras)
    msg_id = re.search(r"\bid\s*=\s*(\S+)", text, re.I)
    uid = re.search(r"\buid\s*=\s*(\S+)", text, re.I)
    hint = re.search(r"\bto\s*=\s*(@?\S+)", text, re.I)
    if not hint:
        hint = re.search(r"(@[^\s]+)", text)
    return (
        msg_id.group(1) if msg_id else None,
        uid.group(1) if uid else None,
        hint.group(1).lstrip("@") if hint else "",
    )


def parse_paste(text: str, *, default_chat: str = "", tz: tzinfo) -> tuple[list[ParsedLine], list[dict[str, Any]]]:
    """解析文本；返回 (可导入行, 拒绝行含行号与原因)。"""
    parsed: list[ParsedLine] = []
    rejected: list[dict[str, Any]] = []
    pending: dict[str, Any] | None = None

    def reject(line_no: int, raw: str, reason: str) -> None:
        rejected.append({"line_no": line_no, "reason": reason, "raw": raw[:200]})

    def flush_pending(end_no: int) -> None:
        nonlocal pending
        if pending is None:
            return
        body = "\n".join(pending["parts"]).strip()
        if body:
            parsed.append(_make_line(
                pending["line_no"], pending["group"], pending["sender"],
                pending["sender_id"], pending["stamp"], body, pending["uid"], None, "",
            ))
        else:
            reject(pending["line_no"], "", "时间戳行后没有正文")
        pending = None

    for line_no, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if BAD_CLAIM_RE.search(line):
            flush_pending(line_no)
            reject(line_no, raw, "错误来源标记：粘贴/导出不能声称 live_full/live_at/heard")
            continue
        parts = PIPE_SPLIT.split(line)
        if len(parts) >= 4:
            flush_pending(line_no)
            group, sender, stamp, body = (p.strip() for p in parts[:4])
            msg_id, uid, hint = _meta(parts[4:])
            if not hint:
                found = re.search(r"@([^\s|]+)", body)
                hint = found.group(1) if found else ""
            if not group or not sender or not body:
                reject(line_no, raw, "极简行需要群名|发言人|时间|正文，字段不能为空")
                continue
            sent_at = _parse_time(stamp, tz)
            if sent_at is None:
                reject(line_no, raw, "时间无法解析")
                continue
            parsed.append(_make_line(
                line_no, group, sender, uid, sent_at, body, uid, msg_id, hint,
            ))
            continue
        inline = INLINE_RE.match(line)
        if inline:
            flush_pending(line_no)
            stamp, sender, uid_num, body = inline.groups()
            sent_at = _parse_time(stamp, tz)
            if sent_at is None:
                reject(line_no, raw, "时间无法解析")
                continue
            group = default_chat
            if not group:
                reject(line_no, raw, "TXT 时间戳行缺少群名，请用 --chat 指定")
                continue
            parsed.append(_make_line(
                line_no, group, sender.strip(), uid_num or "", sent_at, (body or "").strip(),
                uid_num or "", None, "",
            ))
            continue
        header = HEADER_RE.match(line)
        if header:
            flush_pending(line_no)
            stamp, sender, uid_num = header.groups()
            sent_at = _parse_time(stamp, tz)
            if sent_at is None:
                reject(line_no, raw, "时间无法解析")
                continue
            group = default_chat
            if not group:
                reject(line_no, raw, "TXT 时间戳行缺少群名，请用 --chat 指定")
                continue
            pending = {
                "line_no": line_no, "group": group, "sender": sender.strip(),
                "sender_id": uid_num or "", "stamp": sent_at, "uid": uid_num or "",
                "parts": [],
            }
            continue
        if pending is not None:
            pending["parts"].append(raw.strip())
            continue
        reject(line_no, raw, "无法识别的行（既不是极简行，也没有时间戳）")
    flush_pending(len(text.splitlines()) + 1)
    return parsed, rejected


def _make_line(
    line_no: int, group: str, sender: str, uid: str, sent_at: str, text: str,
    uid_for_id: str, msg_id: str | None, hint: str,
) -> ParsedLine:
    sender_id = str(uid or uid_for_id or "").strip() or _stable_id(f"{group}|{sender}", "u-")
    platform_id = str(msg_id or "").strip() or _stable_id(
        f"{group}|{sender_id}|{sent_at}|{text[:80]}", "r-",
    )
    return ParsedLine(
        line_no=line_no, group=group, sender=sender, sender_id=sender_id,
        sent_at=sent_at, text=text, platform_id=platform_id, addressee_hint=hint,
    )


def _content_hash(text: str) -> str:
    """与 evidence.content_hash_for 同一口径，便于跨来源碰撞识别。"""
    return hashlib.sha256(f"text\x00{text}".encode("utf-8")).hexdigest()


def build_relay(
    text: str,
    *,
    tz: tzinfo,
    source_kind: str = "relay",
    source_ref: str = "stdin",
    captured_at: str | None = None,
    owner_names: Iterable[str] = (),
    default_chat: str = "",
) -> RelayResult:
    """解析并生成 qq_jsonl 记录；不写文件。"""
    if source_kind not in ("relay", "export"):
        raise ValueError("source_kind must be relay or export")
    parsed, rejected = parse_paste(text, default_chat=default_chat, tz=tz)
    owner = {str(n).strip() for n in owner_names if str(n).strip()}
    # relay 是我们此刻转贴的，知道采集时钟；用户导出文件的采集时钟未知（None）。
    capture = captured_at if source_kind == "relay" else None
    if source_kind == "relay" and capture is None:
        capture = datetime.now(tz).isoformat(timespec="seconds")
    collection_method = "relay" if source_kind == "relay" else "user_export"
    group_ids = {p.group: _stable_id(p.group, "relay-") for p in parsed}

    models: list[Message] = []
    for item in parsed:
        addressee = "me" if item.addressee_hint and item.addressee_hint in owner else "none"
        gid = group_ids[item.group]
        extra: dict[str, Any] = {
            "platform": "qq",
            "collection_method": collection_method,
            "evidence_quality": "reported",
            "chat_kind": "group",
            "source_kind": source_kind,
            "source_ref": f"{source_ref}:{item.line_no}",
            "platform_id": item.platform_id,
            "group": item.group,
            "sent_at": item.sent_at,
            "captured_at": capture,
            "confidence": "reported",
            "addressee": addressee,
            "content_hash": _content_hash(item.text),
            "content_removed": False,
            "possible_duplicate": False,
        }
        if item.addressee_hint:
            extra["addressee_hint"] = item.addressee_hint
        models.append(Message(
            msg_id=f"{gid}-{item.platform_id}",
            chat_id=gid,
            chat_name=item.group,
            sender_id=item.sender_id,
            sender_name=item.sender,
            timestamp=datetime.fromisoformat(item.sent_at),
            type="text",
            text=item.text,
            extra=extra,
            server_id=item.platform_id,
        ))

    covs = [to_coverage_message(m) for m in models]
    merged = merge_messages(covs)
    flagged = {(c.source_kind, c.group, c.platform_id) for c in merged.duplicates}
    by_key: dict[tuple[str, str, str], Message] = {}
    for cov, model in zip(covs, models):
        by_key.setdefault(cov.key, model)  # 同主键重复粘贴只写首条
    result = RelayResult(accepted=len(parsed), rejected=rejected)
    result.groups = [
        {
            "id": gid, "name": group, "kind": "group",
            "member_count": len({m.sender_id for m in models if m.chat_id == gid}),
        }
        for group, gid in sorted(group_ids.items(), key=lambda kv: kv[1])
    ]
    written: set[str] = set()
    for cov in merged.messages:
        model = by_key[(cov.source_kind, cov.group, cov.platform_id)]
        if model.chat_id not in written:
            written.add(model.chat_id)
            group = next(g for g in result.groups if g["id"] == model.chat_id)
            result.records.append({
                "record": "chat", "id": group["id"], "name": group["name"],
                "kind": "group", "member_count": len({m.sender_id for m in models if m.chat_id == group["id"]}),
            })
        model.extra["possible_duplicate"] = cov.key in flagged
        payload = model.to_dict()
        payload["record"] = "message"
        payload["chat_id"] = model.chat_id
        payload["chat_name"] = model.chat_name
        payload["timestamp"] = model.timestamp.isoformat(timespec="seconds")
        result.records.append(payload)
    result.duplicates = [
        {
            "key": list(c.key), "platform_id": c.platform_id, "source_ref": c.source_ref,
            "note": "同文不同主键：保留并标 possible_duplicate",
        }
        for c in merged.duplicates
    ]
    result.dropped = [
        {"kept": list(kept), "dropped": list(dropped), "note": "同主键重复粘贴：只写首条"}
        for kept, dropped in merged.dropped
    ]
    return result


def write_relay(result: RelayResult, out: str | Path) -> str:
    """写 qq_jsonl；目标已存在时拒绝覆盖。"""
    path = Path(out).expanduser()
    if path.exists():
        raise WSError("output_exists", f"导出文件已存在，拒绝覆盖：{path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(
        json.dumps(record, ensure_ascii=False) + "\n" for record in result.records
    )
    path.write_text(body, encoding="utf-8")
    return str(path)
