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

``--from-ocr`` 是同一入口的严格文本模式（只解析文本行，不做图像识别）：

  ``群名 | 发言人 | 时间 | 正文 [ | id=消息ID uid=成员ID to=@负责人]``

时间栏允许留空（两个竖线相邻），此时 ``sent_at=null`` 并记
``sent_time_unknown`` 缺口；截图/采集时钟永远不写进 ``sent_at``。发言人不能
留空：不猜身份。@ 只认显式 ``to=`` 或与负责人昵称完全一致的 token；OCR
认错的 @ 标 ``addressee_ocr_degraded`` 并把 addressee 降为 none。没有显式
``id=`` 时派生键包含行号（有 ``screenshot_seq=`` 时用它取代粘贴文件行号）；
``line_no=`` 是截图内物理位置，即使 ``id=`` 抢了 platform_id 也存进 ``ocr_line_no``。
跨截图 ``id=screen:<hash>`` 会变，同一消息两次截图以 ``possible_duplicate`` 保留待归并。
所以同一人连发两条字面相同的短消息不会合并；同一行重复粘贴仍按原去重键合并。
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any, Iterable, Sequence

from .errors import WSError
from .intelligence.coverage import gap_for_window, merge_messages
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
OCR_AT_RE = re.compile(r"[@＠]([^\s|]+)")
OCR_AT_TRAIL = "，。！？：；、,.!?:;)）】]”’\""
# QQ 截图常只给 HH:MM；这类锚点不是平台时钟，保留原文但不进 sent_at。
PARTIAL_HM_RE = re.compile(r"^\d{1,2}:\d{2}(?::\d{2})?$")
PARTIAL_MD_HM_RE = re.compile(r"^\d{1,2}-\d{1,2}\s+\d{1,2}:\d{2}(?::\d{2})?$")
PARTIAL_REL_RE = re.compile(r"^(昨天|今天|前天)(?:\s*\d{1,2}:\d{2}(?::\d{2})?)?$")
PLACEHOLDER_TIME_RE = re.compile(r"^[-－—:：\s]+$")


@dataclass
class ParsedLine:
    line_no: int
    group: str
    sender: str
    sender_id: str
    sent_at: str | None
    text: str
    platform_id: str
    addressee_hint: str = ""
    addressee_explicit: bool = False
    addressee_degraded: bool = False
    screenshot_seq: str = ""
    ocr_line_no: str = ""
    time_anchor: str = ""

    @property
    def sent_time_unknown(self) -> bool:
        return self.sent_at is None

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
    gaps: list[dict[str, Any]] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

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
                "possible_duplicates": sum(
                    1 for d in self.duplicates if d.get("kind") != "cross_sender_same_text"
                ),
                "cross_sender_same_text": sum(
                    1 for d in self.duplicates if d.get("kind") == "cross_sender_same_text"
                ),
                "dropped_duplicates": len(self.dropped),
                "groups": len(self.groups),
                "sent_time_unknown_lines": sum(
                    int(g.get("count", 0)) or 0
                    for g in self.gaps
                    if g.get("reason") in ("sent_time_unknown", "missing_time", "anchor_without_date")
                    or g.get("reason_parent") == "sent_time_unknown"
                ),
            },
            "groups": list(self.groups),
            "gaps": list(self.gaps),
            "warnings": list(self.warnings),
            "rejected": list(self.rejected),
            "possible_duplicates": list(self.duplicates),
            "dropped": list(self.dropped),
            "dedupe_key": "(source_kind, group, platform_id)",
            "notes": [
                "只使用显式粘贴/导出的文本；数据标 reported/转述，不代表实时全群监听。",
                "无法解析的行逐行列在 rejected，未静默丢弃；重复粘贴按主键去重并记入 dropped。",
                "addressee 没有显式 @ 负责人标记就是 none，不从正文猜人。",
                "时间栏留空只在 --from-ocr 下接受：sent_at=null、记 missing_time/anchor_without_date 缺口（同属 sent_time_unknown 总类）；截图/采集时钟只作归档坐标，绝不冒充 sent_at。",
                "--:-- 与空时间一样按缺失处理；HH:MM / MM-DD HH:MM / 昨天 HH:MM 只作 time_anchor 锚点，不归一化、不进 sent_at。",
                "同文不同发言人与同文同一人分开计数：前者进 cross_sender_same_text，后者才是 possible_duplicates；重复粘贴进 dropped。",
                "OCR 的 @ 只认 to= 或与负责人昵称完全一致的 token；认错的标 addressee_ocr_degraded 并降级为 none。",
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


def _classify_time(value: str, tz: tzinfo) -> tuple[str, str | None, str]:
    """OCR 时间栏分类：返回 (kind, sent_at, time_anchor)。

    full    = 完整日期时间，可作平台时钟；
    partial = HH:MM / MM-DD HH:MM / 昨天 HH:MM 等无日期锚点，原文保留，sent_at=null；
    missing = 空栏或 --:-- 占位，sent_at=null；
    bad     = 真正的乱码，按行拒绝。
    """
    anchor = str(value or "").strip().strip("[]").strip()
    if not anchor or PLACEHOLDER_TIME_RE.fullmatch(anchor):
        return "missing", None, ""
    if (PARTIAL_HM_RE.fullmatch(anchor) or PARTIAL_MD_HM_RE.fullmatch(anchor)
            or PARTIAL_REL_RE.fullmatch(anchor)):
        return "partial", None, anchor
    parsed = _parse_time(anchor, tz)
    if parsed is None:
        return "bad", None, ""
    return "full", parsed, ""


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


def _explicit_to(extras: Sequence[str]) -> str:
    """to= 是人工/上游显式写的负责人标记，OCR 模式下优先于正文里的 @。"""
    match = re.search(r"\bto\s*=\s*(@?\S+)", " ".join(extras), re.I)
    return match.group(1).lstrip("@＠") if match else ""


def _screenshot_seq(extras: Sequence[str]) -> str:
    """OCR 侧可选的截图序号：同一行号跨截图也能区分，参与派生键。"""
    match = re.search(r"\bscreenshot_seq\s*=\s*(\S+)", " ".join(extras), re.I)
    return match.group(1) if match else ""

def _ocr_line_no(extras: Sequence[str]) -> str:
    """截图内物理行号：与派生的 id= 不同用途，即使 id= 抢了 platform_id 也留档。"""
    match = re.search(r"\bline_no\s*=\s*(\S+)", " ".join(extras), re.I)
    return match.group(1) if match else ""


def _ocr_addressee(body: str, owner: set[str]) -> tuple[str, bool]:
    """OCR 正文里的 @ 不可靠：只有与负责人昵称完全一致才算数。

    返回 (hint, degraded)。degraded=True 表示看到了 @ 形状但没能安全解析，
    调用方必须把它记下来，而不是悄悄当作 addressee=none。
    """
    tokens = OCR_AT_RE.findall(body)
    if not tokens:
        return "", False
    for raw in tokens:
        cleaned = raw.strip(OCR_AT_TRAIL)
        if cleaned in owner:
            return cleaned, False
    return "", True


def parse_paste(
    text: str, *, default_chat: str = "", tz: tzinfo,
    ocr_mode: bool = False, owner_names: Iterable[str] = (),
) -> tuple[list[ParsedLine], list[dict[str, Any]]]:
    """解析文本；返回 (可导入行, 拒绝行含行号与原因)。"""
    parsed: list[ParsedLine] = []
    rejected: list[dict[str, Any]] = []
    pending: dict[str, Any] | None = None
    owner = {str(n).strip() for n in owner_names if str(n).strip()}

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
            shot_seq = _screenshot_seq(parts[4:]) if ocr_mode else ""
            ocr_line_no = _ocr_line_no(parts[4:]) if ocr_mode else ""
            time_anchor = ""
            explicit = False
            degraded = False
            if ocr_mode:
                # OCR 只产出文本行：缺群名可用 --chat 补，缺发言人绝不猜，时间栏留空表示未知。
                if not group:
                    group = (default_chat or "").strip()
                    if not group:
                        reject(line_no, raw, "OCR 行缺群名：不猜群名，请用 --chat 指定")
                        continue
                if not sender:
                    reject(line_no, raw, "OCR 行缺发言人：不猜身份，请人工补全或显式给 uid=")
                    continue
                if not body:
                    reject(line_no, raw, "OCR 行正文为空")
                    continue
                explicit_hint = _explicit_to(parts[4:])
                if explicit_hint:
                    hint, explicit, degraded = explicit_hint, True, False
                else:
                    hint, degraded = _ocr_addressee(body, owner)
            else:
                if not hint:
                    found = re.search(r"@([^\s|]+)", body)
                    hint = found.group(1) if found else ""
            if not group or not sender or not body:
                reject(line_no, raw, "极简行需要群名|发言人|时间|正文，字段不能为空")
                continue
            if ocr_mode:
                kind, sent_at, time_anchor = _classify_time(stamp, tz)
                if kind == "bad":
                    reject(line_no, raw, "时间无法解析；OCR 时间缺失请留空，--:-- 也算缺失")
                    continue
            else:
                sent_at = _parse_time(stamp, tz)
                if sent_at is None:
                    reject(line_no, raw, "时间无法解析")
                    continue
            parsed.append(_make_line(
                line_no, group, sender, uid, sent_at, body, uid, msg_id, hint,
                addressee_explicit=explicit, addressee_degraded=degraded,
                screenshot_seq=shot_seq, ocr_mode=ocr_mode, time_anchor=time_anchor,
                ocr_line_no=ocr_line_no,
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
    line_no: int, group: str, sender: str, uid: str, sent_at: str | None, text: str,
    uid_for_id: str, msg_id: str | None, hint: str,
    *, addressee_explicit: bool = False, addressee_degraded: bool = False,
    screenshot_seq: str = "", ocr_mode: bool = False, time_anchor: str = "",
    ocr_line_no: str = "",
) -> ParsedLine:
    sender_id = str(uid or uid_for_id or "").strip() or _stable_id(f"{group}|{sender}", "u-")
    seed = f"{group}|{sender_id}|{sent_at or 'undated'}|{text[:80]}"
    if ocr_mode:
        # OCR 会连发「好的」「收到」这类字面相同的短消息：没有 id= 时行号
        # 必须参与派生，否则会被同主键去重吃掉。截图序号是 OCR 行的稳定身份：
        # 有它就取代粘贴文件里的行号，这样同一行重复粘贴仍能按原键合并。
        seed += f"|shot:{screenshot_seq}" if screenshot_seq else f"|line:{line_no}"
    platform_id = str(msg_id or "").strip() or _stable_id(seed, "r-")
    return ParsedLine(
        line_no=line_no, group=group, sender=sender, sender_id=sender_id,
        sent_at=sent_at, text=text, platform_id=platform_id, addressee_hint=hint,
        addressee_explicit=addressee_explicit, addressee_degraded=addressee_degraded,
        screenshot_seq=screenshot_seq, time_anchor=time_anchor,
        ocr_line_no=ocr_line_no,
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
    ocr_mode: bool = False,
) -> RelayResult:
    """解析并生成 qq_jsonl 记录；不写文件。

    ocr_mode=True 是纯文本 OCR 行的严格模式：时间栏可留空（sent_at=null +
    sent_time_unknown 缺口），发言人不可缺，@ 按保守口径降级。
    """
    if source_kind not in ("relay", "export"):
        raise ValueError("source_kind must be relay or export")
    owner = {str(n).strip() for n in owner_names if str(n).strip()}
    parsed, rejected = parse_paste(
        text, default_chat=default_chat, tz=tz, ocr_mode=ocr_mode, owner_names=owner,
    )
    # relay 是我们此刻转贴的，知道采集时钟；用户导出文件的采集时钟未知（None）。
    capture = captured_at if source_kind == "relay" else None
    if source_kind == "relay" and capture is None:
        capture = datetime.now(tz).isoformat(timespec="seconds")
    collection_method = "relay" if source_kind == "relay" else "user_export"
    group_ids = {p.group: _stable_id(p.group, "relay-") for p in parsed}

    models: list[Message] = []
    by_msg_id: dict[str, ParsedLine] = {}
    for item in parsed:
        if ocr_mode and item.addressee_explicit:
            addressee = "me" if item.addressee_hint in owner else "other"
        else:
            addressee = "me" if item.addressee_hint and item.addressee_hint in owner else "none"
        gid = group_ids[item.group]
        # 无平台时钟的行需要一个归档/排序坐标；它只能是采集时钟（relay）或本地
        # 落盘时刻（export），并且被 sent_at=null + sent_time_unknown 明确标记，
        # 绝不进入 sent_at 冒充消息发送时间。
        storage_ts = item.sent_at or capture or datetime.now(tz).isoformat(timespec="seconds")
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
            "sent_time_unknown": item.sent_time_unknown,
            "captured_at": capture,
            "confidence": "reported",
            "addressee": addressee,
            "content_hash": _content_hash(item.text),
            "content_removed": False,
            "possible_duplicate": False,
        }
        if item.addressee_hint:
            extra["addressee_hint"] = item.addressee_hint
        if ocr_mode and item.addressee_explicit:
            extra["addressee_explicit"] = True
        if ocr_mode and item.addressee_degraded:
            extra["addressee_ocr_degraded"] = True
        if ocr_mode and item.screenshot_seq:
            extra["screenshot_seq"] = item.screenshot_seq
        if ocr_mode and item.ocr_line_no:
            # id= 决定 platform_id；line_no= 是截图内物理位置，用途不同，单独留档。
            extra["ocr_line_no"] = item.ocr_line_no
        if item.time_anchor:
            # 原文锚点只作审计证据：不归一化、不进 sent_at。
            extra["time_anchor"] = item.time_anchor
            extra["time_anchor_note"] = "部分时间，仅作锚点"
        if item.sent_time_unknown:
            extra["timestamp_is_capture_not_sent"] = True
        msg_id = f"{gid}-{item.platform_id}"
        by_msg_id[msg_id] = item
        models.append(Message(
            msg_id=msg_id,
            chat_id=gid,
            chat_name=item.group,
            sender_id=item.sender_id,
            sender_name=item.sender,
            timestamp=datetime.fromisoformat(storage_ts),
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
    # 同文不同主键：按首个同文行的发言人拆成两类，别和重复粘贴混在一起。
    first_sender_by_hash: dict[str, str] = {}
    for model in models:
        first_sender_by_hash.setdefault(model.extra["content_hash"], model.sender_id)
    dup_kind: dict[tuple[str, str, str], str] = {}
    for cov in merged.duplicates:
        sender = by_key[cov.key].sender_id
        dup_kind[cov.key] = (
            "cross_sender_same_text" if first_sender_by_hash.get(cov.hash) != sender
            else "same_sender_same_text"
        )
    result = RelayResult(accepted=len(parsed), rejected=rejected)
    result.groups = [
        {
            "id": gid, "name": group, "kind": "group",
            "member_count": len({m.sender_id for m in models if m.chat_id == gid}),
        }
        for group, gid in sorted(group_ids.items(), key=lambda kv: kv[1])
    ]
    written: set[str] = set()
    written_items: list[ParsedLine] = []
    for cov in merged.messages:
        model = by_key[(cov.source_kind, cov.group, cov.platform_id)]
        written_items.append(by_msg_id[model.msg_id])
        if model.chat_id not in written:
            written.add(model.chat_id)
            group = next(g for g in result.groups if g["id"] == model.chat_id)
            result.records.append({
                "record": "chat", "id": group["id"], "name": group["name"],
                "kind": "group", "member_count": len({m.sender_id for m in models if m.chat_id == group["id"]}),
            })
        model.extra["possible_duplicate"] = cov.key in flagged
        if dup_kind.get(cov.key) == "cross_sender_same_text":
            model.extra["cross_sender_same_text"] = True
        payload = model.to_dict()
        payload["record"] = "message"
        payload["chat_id"] = model.chat_id
        payload["chat_name"] = model.chat_name
        item = by_msg_id[model.msg_id]
        if item.sent_time_unknown:
            # timestamp 只对归档排序有意义；写成 null，避免下游把它当发送时间。
            payload["timestamp"] = None
        result.records.append(payload)
    # 只统计真正写入的行：被同主键去重丢掉的重复粘贴不能把缺口数抬高。
    # 缺口按类别聚合：整批无日期锚点一条、缺失时间一条；每行的行号保留在
    # line_nos/items 里做审计，避免 1000 行生成 1000 条同质 gap。
    missing = sorted(
        (item for item in written_items if item.sent_time_unknown and not item.time_anchor),
        key=lambda item: item.line_no,
    )
    if missing:
        shown_missing = ", ".join(str(item.line_no) for item in missing[:20])
        gap = asdict(gap_for_window("*", source_kind, None, None, "missing_time"))
        gap["reason_parent"] = "sent_time_unknown"  # 总类/兼容值，canonical 语义不变
        gap.update({
            "kind": "missing_time", "count": len(missing),
            "line_nos": [item.line_no for item in missing],
            "groups": sorted({item.group for item in missing}),
            "items": [
                {"line_no": item.line_no, "group": item.group, "reason": "时间栏留空或 --:--"}
                for item in missing
            ],
            "reason_text": (
                f"整批 {len(missing)} 行缺时间（行号 {shown_missing}），无法放到某一天；"
                "逐行明细见 items"
            ),
        })
        result.gaps.append(gap)
    anchors = sorted(
        (item for item in written_items if item.time_anchor),
        key=lambda item: item.line_no,
    )
    if anchors:
        line_nos = [item.line_no for item in anchors]
        shown = ", ".join(str(n) for n in line_nos[:20]) + ("…" if len(line_nos) > 20 else "")
        gap = asdict(gap_for_window("*", source_kind, None, None, "anchor_without_date"))
        gap["reason_parent"] = "sent_time_unknown"  # 总类/兼容值，canonical 语义不变
        gap.update({
            "kind": "anchor_no_date", "count": len(anchors), "line_nos": line_nos,
            "groups": sorted({item.group for item in anchors}),
            "reason_text": (
                f"整批锚点无日期：{len(anchors)} 行只有部分时间（行号 {shown}），"
                "time_anchor 保留原文，不能当平台时钟"
            ),
        })
        result.gaps.append(gap)
        result.warnings.append(
            f"部分时间，仅作锚点：{len(anchors)} 行（行号 {shown}）；"
            "原文存 time_anchor，sent_at=null"
        )
    result.duplicates = [
        {
            "key": list(c.key), "platform_id": c.platform_id, "source_ref": c.source_ref,
            "kind": dup_kind.get(c.key, "same_sender_same_text"),
            "note": (
                "同文不同发言人：单列 cross_sender_same_text"
                if dup_kind.get(c.key) == "cross_sender_same_text"
                else "同文同人不同主键：保留并标 possible_duplicate"
            ),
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
