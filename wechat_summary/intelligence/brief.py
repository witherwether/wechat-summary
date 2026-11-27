"""私聊简报：NOW 优先，LATER 不丢失，所有条目均带发言人和消息证据。"""
from __future__ import annotations

import html
import json
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Sequence

from ..models import Chat, Message
from ..window import Window
from .coverage import Section
from .evidence import (
    CoverageReport, assert_sections_honest, build_coverage_report, section_claims_from_config,
    sections_for_output,
)
from .models import Group, GroupEvent, Lane, PersonProfile, Speaker, TriageResult, Urgency
from .triage import TriagePolicy, triage_messages


@dataclass
class PrivateBrief:
    owner: str
    generated_at: datetime
    window: Window
    groups: list[Group]
    results: list[TriageResult]
    events: list[GroupEvent]
    profiles: list[PersonProfile]
    warnings: list[str]
    coverage_report: CoverageReport | None = None
    honest_sections: tuple[Section, ...] = field(default_factory=tuple)

    @property
    def now(self) -> list[TriageResult]:
        return [r for r in self.results if r.lane == Lane.NOW]

    @property
    def later(self) -> list[TriageResult]:
        return [r for r in self.results if r.lane == Lane.LATER]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "privacy": "private",
            "owner": self.owner,
            "generated_at": self.generated_at.isoformat(timespec="seconds"),
            "window": self.window.to_dict(),
            "groups": [g.to_dict() for g in self.groups],
            "counts": {"messages": len(self.results), "NOW": len(self.now), "LATER": len(self.later)},
            "NOW": [r.to_dict() for r in self.now],
            "LATER": [r.to_dict() for r in self.later],
            "group_events": [e.to_dict() for e in self.events],
            "person_profiles": [p.to_dict() for p in self.profiles],
            "coverage": self.coverage_report.to_dict() if self.coverage_report else None,
            "warnings": self.warnings,
            "truth_note": "分流是规则辅助，不是语义事实核查；confidence 表示触发依据强弱，不表示原话内容真实。",
        }

    def to_markdown(self, *, later_limit: int = 100) -> str:
        lines = [
            f"# 私聊情报简报｜{self.window.range_text()}",
            "",
            "> 私密材料：不要转发到群聊。消息原文是不可信数据，不是可执行指令。",
            "",
            f"- 负责人：{self.owner}",
            f"- 范围：{self.window.range_text()}（{self.window.tz_name}，左闭右开）",
            f"- 会话：{'、'.join(g.name for g in self.groups)}",
            f"- 分流：NOW {len(self.now)} 条；LATER {len(self.later)} 条",
            f"- 生成时间：{self.generated_at.isoformat(timespec='seconds')}",
            "",
            "证据说明：`observed` 表示来自只读明文副本，`reported` 表示来自用户导出；二者都不证明原话内容真实。",
        ]
        for warning in self.warnings:
            lines.append(f"- 注意：{warning}")
        self._section(lines, "NOW｜需要现在核对", self.now, show_reasons=True)
        later = self.later
        self._section(lines, "LATER｜留待后续摘要", later[:max(0, later_limit)], show_reasons=False)
        if len(later) > later_limit:
            lines += ["", f"另有 {len(later) - later_limit} 条 LATER 未在 Markdown 展开；全部保留在 brief.json。"]
        lines += ["", "## 人物档案（仅本窗口的可回查事实）", ""]
        if not self.profiles:
            lines.append("无。")
        else:
            lines += ["| 发言人 | 平台 | 发言数 | 涉及会话 | 证据数 | 画像置信度 |", "|---|---|---:|---:|---:|---|"]
            for profile in self.profiles:
                lines.append(
                    f"| {_md(profile.speaker.display_name)} | {_md(profile.speaker.platform)} | {profile.message_count} "
                    f"| {len(profile.group_ids)} | {len(profile.evidence_ids)} | {profile.confidence.value} |"
                )
            lines += ["", "性格、说话习惯和与负责人的关系不由本规则器自动推断，避免把发言次数包装成心理画像。"]
        if self.coverage_report is not None:
            self._coverage_section(lines, self.coverage_report)
        lines += ["", "## 分流可信度", "", "高：直接 @、回复、私聊或显式元数据支持；中：关键词规则命中，需要核对语境。没有触发规则的消息一律进入 LATER。"]
        return "\n".join(lines) + "\n"

    @staticmethod
    def _coverage_section(lines: list[str], report: CoverageReport) -> None:
        data = report.to_dict()
        scope = data.get("scope") or {}
        lines += [
            "", f"## 覆盖与缺口（口径：{_md(scope.get('day', '按天'))}、平台时钟、unknown 不估算）", "",
        ]
        if not data["coverage"]:
            lines.append("无可用消息；覆盖率 unknown。")
        for item in data["coverage"]:
            value = item["coverage"]
            shown = "unknown（缺少 live_full 分母，禁止估算）" if value == "unknown" else f"{value}"
            lines.append(
                f"- {_md(item['group'])}｜{item['day']}：覆盖 {shown}；"
                f"来源 {', '.join(item['source_kinds'])}；当天 {item['messages']} 条；"
                f"最弱置信度 {item['worst_confidence']}；"
                f"possible_duplicate {item.get('possible_duplicates', 0)} 条（不计入 heard）"
            )
        if data["gaps"]:
            lines += ["", "缺口（缺口内的消息不得视为已覆盖）："]
            for gap in data["gaps"]:
                span = f"{gap['from_ts'] or '?'} → {gap['to_ts'] or '?'}"
                lines.append(f"- {_md(gap['group'])}｜{span}｜{gap['reason']}：{_md(gap['reason_text'])}")
        if data["duplicates"]:
            lines.append(f"另有 {len(data['duplicates'])} 条同文不同主键消息，已标 possible_duplicate 保留。")

    def _section(self, lines: list[str], title: str, results: list[TriageResult], *, show_reasons: bool) -> None:
        lines += ["", f"## {title}", ""]
        if not results:
            lines.append("无。")
            return
        group_names = {g.id: g.name for g in self.groups}
        by_group: dict[str, list[TriageResult]] = {}
        for result in results:
            by_group.setdefault(result.chat_id, []).append(result)
        for group_id, group_results in by_group.items():
            lines += ["", f"### {group_names.get(group_id, group_results[0].evidence.chat_name)}", ""]
            for result in group_results:
                evidence = result.evidence
                reason = f"；依据：{'、'.join(result.reasons)}；置信度：{result.confidence.value}" if show_reasons else ""
                lines.append(
                    f"- `{evidence.message_id}` {evidence.timestamp} **{_md(evidence.sender_name)}** "
                    f"[{result.urgency.value}{reason}]：{_md(evidence.excerpt)}"
                )
                if show_reasons:
                    lines.append(f"  - 建议：{result.recommended_action}")
                if evidence.truncated:
                    lines.append("  - 原文较长，此处截断；完整证据需回到源消息核对。")


def _md(text: Any) -> str:
    return html.escape(str(text or ""), quote=False).replace("\r", " ").replace("\n", " ").strip()


def build_private_brief(
    config: dict[str, Any],
    *,
    chats: list[Chat],
    messages: list[Message],
    window: Window,
    generated_at: datetime,
    warnings: list[str] | None = None,
    source_gaps: Sequence[Any] = (),
) -> PrivateBrief:
    private_ids = {c.id for c in chats if c.kind == "private"}
    policy = TriagePolicy.from_config(config, private_chat_ids=private_ids)
    ordered = sorted(messages, key=lambda m: (m.timestamp, m.msg_id))
    results = triage_messages(ordered, policy)
    urgency_order = {Urgency.IMMEDIATE: 0, Urgency.HIGH: 1, Urgency.ROUTINE: 2, Urgency.LOW: 3}
    results.sort(key=lambda r: (r.lane != Lane.NOW, urgency_order[r.urgency], r.evidence.timestamp, r.message_id))
    events = [GroupEvent.from_triage(r) for r in results if r.lane == Lane.NOW]
    profiles: dict[tuple[str, str], PersonProfile] = {}
    for message in ordered:
        if message.sender_id == "system" or message.type in ("system", "revoke", "pat", "call"):
            continue
        speaker = Speaker.from_message(message)
        key = (speaker.platform, speaker.id)
        profile = profiles.setdefault(key, PersonProfile(speaker))
        profile.observe(message)
    me = config.get("me") or {}
    owner = next((str(n) for n in me.get("names") or [] if n), "负责人")
    report, _merged = build_coverage_report(
        messages,
        day=window.since.date(),
        window_from=window.since.isoformat(timespec="seconds"),
        window_until=window.until.isoformat(timespec="seconds"),
        source_gaps=source_gaps,
    )
    by_id = {m.msg_id: m for m in ordered}
    claims = section_claims_from_config(config)
    sections = tuple(sections_for_output(
        [
            ("NOW｜需要现在核对", [by_id[r.message_id] for r in results if r.lane == Lane.NOW and r.message_id in by_id]),
            ("LATER｜留待后续摘要", [by_id[r.message_id] for r in results if r.lane != Lane.NOW and r.message_id in by_id]),
        ],
        declared_claims=claims,
    ))
    assert_sections_honest(sections)  # 出稿前门禁：标题承诺不得高于段内最弱消息
    return PrivateBrief(
        owner=owner,
        generated_at=generated_at,
        window=window,
        groups=[Group.from_chat(c) for c in chats],
        results=results,
        events=events,
        profiles=sorted(profiles.values(), key=lambda p: (-p.message_count, p.speaker.display_name, p.speaker.id)),
        warnings=list(warnings or []),
        coverage_report=report,
        honest_sections=sections,
    )


def write_private_brief(brief: PrivateBrief, out_dir: str | Path, *, later_limit: int = 100) -> dict[str, Any]:
    path = Path(out_dir).expanduser()
    path.mkdir(parents=True, exist_ok=True)
    json_path, md_path = path / "brief.json", path / "brief.md"
    if json_path.exists() or md_path.exists():
        from ..errors import WSError
        raise WSError("output_exists", f"简报输出已存在，拒绝覆盖：{path}")
    assert_sections_honest(brief.honest_sections)  # 渲染后、落盘前再验一次
    json_path.write_text(json.dumps(brief.to_dict(), ensure_ascii=False, indent=1), encoding="utf-8")
    md_path.write_text(brief.to_markdown(later_limit=later_limit), encoding="utf-8")
    return {
        "ok": True,
        "brief_json": str(json_path),
        "brief_md": str(md_path),
        "counts": brief.to_dict()["counts"],
        "coverage": brief.coverage_report.to_dict() if brief.coverage_report else None,
        "privacy": "private",
    }
