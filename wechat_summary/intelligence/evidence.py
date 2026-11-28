"""证据规范化桥接层：把适配器的 extra 映射到 coverage.py 的 canonical 字段。

设计原则（与 2026-11-27 总线约定一致）：

- ``source_kind`` 只由集合方式推导，导出方的自称不能把自己升级成 ``live_full``。
  ``live_at`` 永远是 ``live_at``；``user_export`` / ``official_gateway_event_export``
  是 ``export``；``relay`` 是 ``relay``；``ntqq_db`` / ``ntqq_plaintext_copy`` 是
  ``ntqq_db``。未知方式一律落到 ``relay``（fail-closed，不给分母）。
- ``confidence`` 只有显式合法值才被接受；缺失或非法一律 ``reported``，绝不默认
  ``heard``。旧的 ``evidence_quality`` 键原样保留，但不冒充置信度。
- ``addressee`` 由显式值或 addressed_to_owner / addressed_to_bot / reply_to_owner /
  mentions / 引用发送者（47403）结构证据推导，取 ``me`` / ``other`` / ``none``；@all 不是点名。
  正文里出现名字不算结构证据，不能把 addressee 升成 ``me``。
- 去重主键 ``(source_kind, group, platform_id)``；content_hash 撞到别的主键只标
  ``possible_duplicate`` 并保留，不静默丢弃。游标按 ``source_kind × group``。
- 覆盖率分母只能来自 ``live_full`` 且调用方显式给出 sent；否则 ``"unknown"``，
  绝不按已收条数估算。缺口一律写成 Gap 行。

本模块不联网、不取钥、不读真实聊天库；只处理调用方传入的标准化 Message。
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Iterable, Mapping, Sequence

from ..models import Message
from .coverage import (
    ADDRESSEES, CONFIDENCE_ORDER, FULL_SOURCES, SOURCE_KINDS,
    Addressee, Confidence, Cursor, Edge, Gap, MergeResult, Message as CoverageMessage,
    SourceKind, assert_honest, coverage, gap_for_window, merge_messages, messages_on_day,
    worst_confidence,
)

CANONICAL_FIELDS = (
    "source_kind", "source_ref", "platform_id", "group", "sent_at", "captured_at",
    "confidence", "addressee", "content_hash", "content_removed", "possible_duplicate",
)

# 集合方式 → source_kind。这里没有 live_full 的离线入口；唯一能产生 live_full 的
# 是调用方显式传入 collection_method=live_full，并自行承担举证责任。
METHOD_TO_SOURCE_KIND: dict[str, SourceKind] = {
    "user_export": "export",
    "export": "export",
    "official_gateway_event_export": "export",
    "relay": "relay",
    "ntqq_db": "ntqq_db",
    "ntqq_plaintext_copy": "ntqq_db",
    "live_at": "live_at",
    "live_full": "live_full",
}
UNKNOWN_METHOD_SOURCE_KIND: SourceKind = "relay"

# 导出记录的自由文本缺口原因 → coverage.Gap 的受限枚举。默认落到 not_full_source，
# 绝不把原因猜成更乐观的一类。
GAP_REASON_MAP: tuple[tuple[tuple[str, ...], str], ...] = (
    (("断线", "掉线", "离线", "offline", "disconnect"), "no_source_during_window"),
    (("导出", "间隔", "interval", "export"), "export_interval_unknown"),
    (("滞后", "延迟", "lag", "delay"), "db_lag"),
    (("权限", "permission", "denied"), "permission_denied"),
    (("附件", "语音", "媒体", "attachment", "media"), "attachment_unreadable"),
)

# 标题里出现这些词就是标题在承诺更高的采集强度；断言会在出稿前拦下。
CLAIM_MARKERS: dict[Confidence, tuple[str, ...]] = {
    "heard": ("亲耳", "听到", "heard", "live_full"),
    "observed": ("只读明文", "实测", "observed"),
}


def normalize_gap_reason(reason: str) -> str:
    text = str(reason or "").strip().lower()
    for needles, mapped in GAP_REASON_MAP:
        if any(needle.lower() in text for needle in needles):
            return mapped
    return "not_full_source"


def claim_from_title(title: str) -> Confidence:
    """标题承诺的强度；没有明确承诺时按 reported 处理。"""
    text = str(title or "").lower()
    if any(marker in text for marker in CLAIM_MARKERS["heard"]):
        return "heard"
    if any(marker in text for marker in CLAIM_MARKERS["observed"]):
        return "observed"
    return "reported"


def _owner_tokens(owner_ids: Iterable[str], owner_names: Iterable[str]) -> frozenset[str]:
    return frozenset(str(x).strip() for x in (*owner_ids, *owner_names) if str(x).strip())


def source_kind_for_method(collection_method: Any, *, declared: Any = None) -> tuple[SourceKind, bool]:
    """返回 (source_kind, conflict)。显式声明的非 full 来源（如 ntqq_db）会被保留，
    因为 JSONL 只是容器；但任何声明都不能把自己升级成 live_full/live_at 等 full 来源。"""
    method = str(collection_method or "").strip().lower()
    derived = METHOD_TO_SOURCE_KIND.get(method, UNKNOWN_METHOD_SOURCE_KIND)
    declared_kind = str(declared or "").strip().lower()
    conflict = bool(declared_kind) and declared_kind not in SOURCE_KINDS
    if declared_kind in SOURCE_KINDS and declared_kind != derived:
        # A JSONL export of an NTQQ DB must keep its provenance; allow an explicit
        # declaration to stand unless it tries to upgrade to a full source.
        if declared_kind in FULL_SOURCES and derived not in FULL_SOURCES:
            conflict = True  # 关键护栏：离线方式不能靠自称 live_full 拿到分母
        else:
            return declared_kind, False
    return derived, conflict


def confidence_for(extra: Mapping[str, Any]) -> tuple[Confidence, str]:
    """显式合法置信度才生效；否则 fail-closed 到 reported。"""
    raw = extra.get("confidence")
    if isinstance(raw, str) and raw.strip().lower() in CONFIDENCE_ORDER:
        return raw.strip().lower(), "explicit"
    return "reported", "default_fail_closed"


def addressee_for(
    extra: Mapping[str, Any],
    *,
    owner_ids: Iterable[str] = (),
    owner_names: Iterable[str] = (),
) -> Addressee:
    raw = str(extra.get("addressee") or "").strip().lower()
    if raw in ADDRESSEES:
        return raw
    if any(extra.get(key) is True for key in ("addressed_to_owner", "addressed_to_bot", "reply_to_owner")):
        return "me"
    tokens = _owner_tokens(owner_ids, owner_names)
    mentions = extra.get("mentions") or []
    if isinstance(mentions, (list, tuple)):
        for mention in mentions:
            if not isinstance(mention, dict) or mention.get("is_all"):
                continue  # @all 不是点名负责人
            values = {
                str(mention.get(key) or "").strip()
                for key in ("uid", "qq", "id", "name", "username")
            }
            if values & tokens:
                return "me"
        if mentions:
            return "other"
    quote = extra.get("quote") or {}
    if isinstance(quote, dict):
        # Structured quote evidence only: 47403 varint uin is mirrored to sender_id,
        # sender_uin is kept for audit. A name in the body is never scanned here.
        quote_tokens = {
            str(quote.get(key) or "").strip()
            for key in ("sender_id", "sender_uin", "sender_name")
        }
        if quote_tokens & tokens:
            return "me"
        if any(quote.get(key) for key in ("sender_id", "sender_uin", "sender_name")):
            return "other"
    return "none"


def content_hash_for(message: Message) -> str:
    """同文同 hash，跨来源碰撞才能被识别为 possible_duplicate。"""
    seed = f"{message.type}\x00{message.text}"
    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def canonical_fields(
    message: Message,
    *,
    source_ref: str | None = None,
    owner_ids: Iterable[str] = (),
    owner_names: Iterable[str] = (),
) -> dict[str, Any]:
    """计算 canonical 字段；不修改输入。旧键一律保留，由调用方 update 到 extra。"""
    extra = dict(message.extra or {})
    source_kind, conflict = source_kind_for_method(
        extra.get("collection_method"), declared=extra.get("source_kind"),
    )
    confidence, confidence_source = confidence_for(extra)
    content_removed = bool(extra.get("content_removed") or message.type == "revoke")
    if content_removed and confidence in ("heard", "observed"):
        # Tombstone double guard: the event survives, its content is not evidence.
        confidence, confidence_source = "reported", "tombstone_downgraded"
    platform_id = str(
        extra.get("platform_id") or extra.get("raw_message_id") or message.server_id or message.msg_id
    )
    captured = extra.get("captured_at")
    # 显式 sent_at（含显式 null）优先：OCR/转贴的行没有平台时钟时，storage 用的
    # timestamp 只能是归档坐标，不能被这里重新包装成 sent_at。没有该键才沿用旧口径。
    if "sent_at" in extra:
        raw_sent = extra.get("sent_at")
        sent_at = str(raw_sent) if raw_sent not in (None, "") else None
    else:
        sent_at = message.timestamp.isoformat(timespec="seconds")
    fields: dict[str, Any] = {
        "source_kind": source_kind,
        "source_ref": str(source_ref or extra.get("source_ref") or message.extra.get("collection_method") or "unknown"),
        "platform_id": platform_id,
        "group": str(extra.get("group") or message.chat_id),
        "sent_at": sent_at,
        "captured_at": str(captured) if captured not in (None, "") else None,
        "confidence": confidence,
        "addressee": addressee_for(extra, owner_ids=owner_ids, owner_names=owner_names),
        "content_hash": content_hash_for(message),
        "content_removed": content_removed,
        "possible_duplicate": bool(extra.get("possible_duplicate", False)),
        # 审计用诊断字段，不属于 canonical 十项，但让冲突可见而不是被吞掉。
        "source_kind_conflict": conflict,
        "confidence_source": confidence_source,
    }
    return fields


def apply_canonical_fields(
    message: Message,
    *,
    source_ref: str | None = None,
    owner_ids: Iterable[str] = (),
    owner_names: Iterable[str] = (),
) -> Message:
    """就地写入 canonical 字段；旧键（collection_method/evidence_quality 等）保留。"""
    fields = canonical_fields(
        message, source_ref=source_ref, owner_ids=owner_ids, owner_names=owner_names,
    )
    message.extra.update(fields)
    return message


def to_coverage_message(message: Message) -> CoverageMessage:
    """标准化 Message → coverage.Message（纯函数式转换）。"""
    extra = dict(message.extra or {})
    if "source_kind" not in extra:
        extra.update(canonical_fields(message))
    content_removed = bool(extra.get("content_removed"))
    confidence = extra.get("confidence") or "reported"
    if content_removed and confidence in ("heard", "observed"):
        confidence = "reported"
    return CoverageMessage(
        group=str(extra.get("group") or message.chat_id),
        platform_id=str(extra.get("platform_id") or message.msg_id),
        source_kind=extra.get("source_kind") or "relay",
        source_ref=str(extra.get("source_ref") or "unknown"),
        # None = the source never showed a platform clock; never borrow captured_at or
        # the local model timestamp to fabricate one.
        sent_at=str(extra["sent_at"]) if extra.get("sent_at") else None,
        # None = the source never recorded a capture clock; never reuse sent_at as a fake one.
        captured_at=str(extra["captured_at"]) if extra.get("captured_at") else None,
        confidence=confidence,
        addressee=extra.get("addressee") or "none",
        content_hash=str(extra.get("content_hash") or content_hash_for(message)),
        text=message.text,
        content_removed=content_removed,
        possible_duplicate=bool(extra.get("possible_duplicate")),
    )


@dataclass
class CoverageReport:
    """brief / ask 共用的覆盖与证据审计结果；全部是可序列化的事实，不是估算。"""

    groups: dict[str, dict[str, Any]] = field(default_factory=dict)
    gaps: list[dict[str, Any]] = field(default_factory=list)
    scope: dict[str, Any] = field(default_factory=dict)
    cursors: dict[str, str] = field(default_factory=dict)
    duplicates: list[dict[str, Any]] = field(default_factory=list)
    dropped: list[dict[str, Any]] = field(default_factory=list)
    edges: list[dict[str, Any]] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "denominator_policy": "only live_full with an explicit sent count; otherwise unknown",
            "coverage": [dict(v) for v in self.groups.values()],
            "scope": dict(self.scope),
            "gaps": list(self.gaps),
            "cursors": dict(self.cursors),
            "duplicates": list(self.duplicates),
            "dropped": list(self.dropped),
            "edges": list(self.edges),
            "notes": list(dict.fromkeys(self.notes)),
            "not_a_live_feed": True,
        }


def _gap_dict(gap: Gap, *, reason_text: str = "") -> dict[str, Any]:
    return {
        "group": gap.group,
        "source_kind": gap.source_kind,
        "from_ts": gap.from_ts,
        "to_ts": gap.to_ts,
        "reason": gap.reason,
        "reason_text": reason_text or gap.reason,
    }


def _day_bounds(
    day: date,
    messages: Sequence[CoverageMessage],
    window_from: Any,
    window_until: Any,
) -> tuple[str | None, str | None]:
    """缺口边界用当天的真实时区，不能沿用整个窗口的起止，避免跨天混算。"""
    offset = ""
    for message in messages:
        if message.sent_at is None:
            continue
        parsed = datetime.fromisoformat(message.sent_at)
        if parsed.tzinfo is not None:
            delta = parsed.utcoffset() or timedelta(0)
            sign = "+" if delta >= timedelta(0) else "-"
            seconds = abs(int(delta.total_seconds()))
            offset = f"{sign}{seconds // 3600:02d}:{(seconds % 3600) // 60:02d}"
            break
    if not offset:
        return (
            str(window_from) if window_from is not None else None,
            str(window_until) if window_until is not None else None,
        )
    next_day = day + timedelta(days=1)
    return f"{day.isoformat()}T00:00:00{offset}", f"{next_day.isoformat()}T00:00:00{offset}"


def build_coverage_report(
    messages: Sequence[Message],
    *,
    day: date,
    sent_counts: Mapping[str, int] | None = None,
    source_gaps: Sequence[Any] = (),
    window_from: Any = None,
    window_until: Any = None,
) -> tuple[CoverageReport, MergeResult]:
    """生成覆盖率/缺口/游标/去重审计，并把 possible_duplicate 写回原消息 extra。

    ``sent_counts`` 由调用方显式提供（例如 live_full 来源的平台统计）；没有提供
    就传到 coverage() 的 sent=None，结果必然是 unknown。
    """
    sent_counts = dict(sent_counts or {})
    converted = [to_coverage_message(m) for m in messages]
    merged = merge_messages(converted)

    # 依 (source_kind, group, platform_id) 把合并结果写回原消息，保证审计和展示一致。
    for cov in merged.duplicates:
        for model, original in zip(messages, converted):
            if original.key == cov.key and original.content_hash == cov.content_hash:
                model.extra["possible_duplicate"] = True
    report = CoverageReport()

    # 单一作用域：报告和每群统计全部按 day（平台时钟 sent_at）过滤。
    # 窗口总量只放在 scope 里、用自述名字，不进入任何覆盖率 dict。
    day_messages = messages_on_day(merged.messages, day)
    groups: dict[str, list[CoverageMessage]] = {}
    for cov in day_messages:
        groups.setdefault(cov.group, []).append(cov)
    from_ts, to_ts = _day_bounds(day, day_messages, window_from, window_until)
    report.scope = {
        "day": day.isoformat(),
        "basis": "sent_at (platform clock)",
        "from_ts": from_ts,
        "to_ts": to_ts,
        "window_messages": len(merged.messages),
        "day_messages": len(day_messages),
        "window_from": str(window_from) if window_from is not None else None,
        "window_until": str(window_until) if window_until is not None else None,
        "audit_scope": "duplicates/dropped/cursors/edges are window-wide audit lists",
    }
    for group, group_messages in groups.items():
        kinds = sorted({m.source_kind for m in group_messages})
        source_kind = kinds[0] if len(kinds) == 1 else "relay"  # 混合来源不给分母
        sent = sent_counts.get(group)
        # 非 live_full 或混合来源的分母不可用：连原始值也不展示，避免被误读成覆盖率。
        if len(kinds) > 1 or source_kind not in FULL_SOURCES:
            sent = None
        # 重复行不算独立证据：它们只进 possible_duplicates 计数，不抬高分母分子。
        heard = sum(
            1 for m in group_messages
            if m.confidence == "heard" and not m.possible_duplicate
        )
        possible_duplicates = sum(1 for m in group_messages if m.possible_duplicate)
        value = coverage(group, day, heard=heard, sent=sent, source_kind=source_kind)
        report.groups[group] = {
            "group": group,
            "day": day.isoformat(),
            "source_kinds": kinds,
            "source_kind": source_kind,
            "heard": heard,
            "possible_duplicates": possible_duplicates,
            "messages": len(group_messages),
            "sent": sent,
            "coverage": value,
            "worst_confidence": worst_confidence(group_messages),
            "capture_time_known": all(m.captured_at is not None for m in group_messages),
        }
        if source_kind not in FULL_SOURCES or sent is None:
            report.gaps.append(_gap_dict(gap_for_window(
                group, source_kind, from_ts, to_ts, "not_full_source",
            )))
        if not all(m.captured_at is not None for m in group_messages):
            report.gaps.append(_gap_dict(gap_for_window(
                group, source_kind, from_ts, to_ts, "capture_time_unknown",
            )))
        # 没有平台时钟的行不能按天计数，也不能画进媒体缺口的时间轴；缺口在下方按全量行补记。
        media = [
            m for m in group_messages
            if m.sent_at is not None and m.text.startswith(("[图片]", "[语音]", "[视频]", "[文件]"))
        ]
        if media:
            report.gaps.append(_gap_dict(gap_for_window(
                group, source_kind,
                min(m.sent_at for m in media), max(m.sent_at for m in media),
                "attachment_unreadable",
            )))

    # 无平台时钟的行不属于任何一天，因此不在上面的 day 分组里；仍要写成 Gap 行。
    undated: dict[str, tuple[str, int]] = {}
    for cov in merged.messages:
        if cov.sent_at is not None:
            continue
        kind, count = undated.get(cov.group, (cov.source_kind, 0))
        undated[cov.group] = (kind, count + 1)
    for group, (kind, count) in undated.items():
        report.gaps.append(_gap_dict(gap_for_window(
            group, kind, from_ts, to_ts, "sent_time_unknown",
        ), reason_text=f"{count} 行没有平台时钟，无法放到某一天"))

    for gap in source_gaps:
        gap_map = gap.to_dict() if hasattr(gap, "to_dict") else dict(gap)
        group = str(gap_map.get("chat_id") or gap_map.get("group") or "")
        if not group:
            continue
        reason_text = str(gap_map.get("reason") or "")
        kind = "export" if group in groups else "relay"
        report.gaps.append(_gap_dict(gap_for_window(
            group, kind,
            gap_map.get("from_cursor") or gap_map.get("from_ts"),
            gap_map.get("to_cursor") or gap_map.get("to_ts"),
            normalize_gap_reason(reason_text),
        ), reason_text=reason_text))

    for model in messages:
        cursor = (model.extra or {}).get("cursor")
        if cursor is None:
            continue
        cov = to_coverage_message(model)
        key = f"{cov.source_kind}|{cov.group}"
        report.cursors[key] = str(cursor)

    for cov in merged.duplicates:
        report.duplicates.append({
            "key": list(cov.key), "content_hash": cov.content_hash,
            "source_kind": cov.source_kind, "group": cov.group,
            "platform_id": cov.platform_id, "note": "同文不同主键：保留并标记 possible_duplicate，未静默丢弃",
        })
    for kept, dropped in merged.dropped:
        report.dropped.append({"kept": list(kept), "dropped": list(dropped), "note": "同主键重复：保留首条，记录丢弃证据"})

    by_platform: dict[tuple[str, str], list[CoverageMessage]] = {}
    for cov in merged.messages:
        by_platform.setdefault((cov.group, cov.platform_id), []).append(cov)
    for cov in merged.messages:
        quote = {}
        for model in messages:
            if to_coverage_message(model).key == cov.key:
                candidate = (model.extra or {}).get("quote")
                if isinstance(candidate, dict):
                    quote = candidate
                    break
        seq = quote.get("seq")
        if seq is None:
            continue
        parents = by_platform.get((cov.group, str(seq)), [])
        for parent in parents:
            report.edges.append({
                "group": cov.group, "child_id": cov.platform_id,
                "parent_id": parent.platform_id, "kind": "reply",
            })

    report.notes.extend([
        "coverage 的分母只接受 live_full 来源且调用方显式给出的 sent；其他情况一律 unknown，不估算；full 来源显式 sent=0 是 n/a。",
        f"本报告的每群字段（messages/heard/possible_duplicates/worst_confidence/capture_time_known/缺口）统一按 {day.isoformat()} 与平台时钟 sent_at 统计；窗口总量只放在 scope.window_messages，不作为任何分母。",
        "heard 排除 possible_duplicate=True 的行；重复证据单列 possible_duplicates，不抬高覆盖率分子。sent 必须由调用方按同一天提供。",
        "tombstone（content_removed）内容不可引用：置信度强制降为 reported，heard/observed 段会被 assert_honest 拒绝。",
        "captured_at=None 表示来源没有采集时钟：记 capture_time_unknown 缺口，强承诺段由 assert_honest 拒绝。",
        "sent_at=None 表示来源没有平台时钟：messages_on_day 跳过它、记 sent_time_unknown 缺口，强承诺段由 assert_honest 拒绝；绝不用 captured_at 冒充。",
        "置信度是消息属性，段落聚合取 min()；一条 reported 会让整段降级。",
        "content_hash 跨主键碰撞只标 possible_duplicate；同主键重复记录在 dropped，不静默丢弃。",
    ])
    return report, merged


def section_claims_from_config(config: Mapping[str, Any]) -> dict[str, str]:
    """读取显式标题承诺配置；缺省空字典表示所有段落按 reported 处理。"""
    offline = ((config.get("offline_commands") or {}).get("honesty") or {}).get("section_claims") or {}
    intelligence = ((config.get("intelligence") or {}).get("honesty") or {}).get("section_claims") or {}
    return {**dict(intelligence), **dict(offline)}


def sections_for_output(
    sections: Sequence[tuple[str, Sequence[Message]]],
    *,
    declared_claims: Mapping[str, str] | None = None,
) -> list[Any]:
    """渲染前构造 assert_honest 的 Section；标题承诺默认 reported。"""
    from .coverage import Section

    declared_claims = dict(declared_claims or {})
    result: list[Any] = []
    for title, messages in sections:
        claimed = declared_claims.get(title) or claim_from_title(title)
        result.append(Section(
            title=str(title), claimed=claimed,
            messages=[to_coverage_message(m) for m in messages],
        ))
    return result


def assert_sections_honest(sections: Sequence[Any]) -> None:
    """出稿前的唯一门禁；失败即拒绝输出，不降级成警告。"""
    assert_honest(sections)


__all__ = [
    "CANONICAL_FIELDS", "METHOD_TO_SOURCE_KIND", "UNKNOWN_METHOD_SOURCE_KIND", "GAP_REASON_MAP",
    "CLAIM_MARKERS", "CoverageReport", "source_kind_for_method", "confidence_for",
    "addressee_for", "content_hash_for", "canonical_fields", "apply_canonical_fields",
    "to_coverage_message", "build_coverage_report", "normalize_gap_reason", "claim_from_title",
    "sections_for_output", "assert_sections_honest", "section_claims_from_config",
]
