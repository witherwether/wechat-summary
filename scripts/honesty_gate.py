"""CI gate for the coverage / assert_honest contract (synthetic data only).

Runs in CI before any brief can be published. No I/O beyond stdout, no clock reads,
no credentials, no chat access. This is the snippet sent to Jack Kilby for review.
"""
from __future__ import annotations

import inspect
import sys
from typing import get_type_hints
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wechat_summary.intelligence.coverage import (  # noqa: E402
    ALLOWED_CLAIM, CONFIDENCE_ORDER, Gap, Message, Section, assert_honest, coverage,
    merge_messages, messages_on_day, worst_confidence,
)

DAY = date(2026, 11, 27)
CAPTURED_AT = "2026-11-27T09:01:00+08:00"


def _msg(**over):
    values = dict(
        group="synthetic-group", platform_id="synthetic-1", source_kind="export",
        source_ref="ci-fixture", sent_at="2026-11-27T09:00:00+08:00",
        captured_at=CAPTURED_AT, confidence="reported", addressee="none",
        content_hash="ci-hash-a", text="合成文本",
    )
    values.update(over)
    return Message(**values)


def _must_raise(exc, call, label: str) -> None:
    try:
        call()
    except exc:
        return
    raise AssertionError(label)


def check_interface() -> None:
    # 冻结被审过的接口；改字段顺序/参数名会让 CI 失败而不是悄悄漂移。
    assert list(inspect.signature(Message).parameters) == [
        "group", "platform_id", "source_kind", "source_ref", "sent_at", "captured_at",
        "confidence", "addressee", "content_hash", "text", "content_removed",
        "possible_duplicate",
    ]
    assert list(inspect.signature(coverage).parameters) == [
        "group", "day", "heard", "sent", "source_kind",
    ]
    assert list(inspect.signature(assert_honest).parameters) == ["sections"]
    # Jack的顺带确认：策略表漂移不能靠 .get() 兜底悄悄改变语义。
    assert {"heard", "observed", "reported"} <= set(ALLOWED_CLAIM)
    assert set(ALLOWED_CLAIM) <= set(CONFIDENCE_ORDER)
    for claim, allowed in ALLOWED_CLAIM.items():
        assert claim in allowed and set(allowed) <= set(CONFIDENCE_ORDER)
    reasons = get_type_hints(Gap)["reason"].__args__
    assert "capture_time_unknown" in reasons and "sent_time_unknown" in reasons


def check_honesty_gate() -> None:
    reported = _msg()
    _must_raise(
        AssertionError,
        lambda: assert_honest([Section(title="亲耳听到：合成群", claimed="heard", messages=[reported])]),
        "assert_honest accepted a 'heard' heading carrying reported evidence",
    )
    assert_honest([Section(title="LATER｜留待后续摘要", claimed="reported", messages=[reported])]) is None
    _must_raise(
        AssertionError,
        lambda: assert_honest([Section(title="实测", claimed="observed", messages=[reported])]),
        "assert_honest accepted an 'observed' heading carrying reported evidence",
    )
    # 新增反向用例：空强承诺段必须拒绝；零段落=零承诺，允许；未知 claimed 报错。
    _must_raise(
        AssertionError,
        lambda: assert_honest([Section(title="亲耳听到", claimed="heard", messages=[])]),
        "assert_honest accepted an empty 'heard' section",
    )
    _must_raise(
        AssertionError,
        lambda: assert_honest([Section(title="实测", claimed="observed", messages=[])]),
        "assert_honest accepted an empty 'observed' section",
    )
    assert assert_honest([]) is None  # zero sections = zero promises
    _must_raise(
        ValueError,
        lambda: assert_honest([Section(title="未知", claimed="unknown", messages=[reported])]),
        "assert_honest silently accepted an unknown claim",
    )
    # tombstone 双保险：事件保留，内容不得支撑强承诺。
    _must_raise(
        AssertionError,
        lambda: assert_honest([Section(
            title="亲耳听到：撤回", claimed="heard",
            messages=[_msg(content_removed=True, confidence="heard")],
        )]),
        "assert_honest accepted a tombstone under a strong claim",
    )
    # 采集时钟未知：强承诺段拒绝，reported 段允许；None 不是空字符串哨兵。
    _must_raise(
        AssertionError,
        lambda: assert_honest([Section(
            title="亲耳听到", claimed="heard", messages=[_msg(captured_at=None, confidence="heard")],
        )]),
        "assert_honest accepted a heard section with no capture time",
    )
    _must_raise(
        AssertionError,
        lambda: assert_honest([Section(
            title="实测", claimed="observed", messages=[_msg(captured_at=None, confidence="observed")],
        )]),
        "assert_honest accepted an observed section with no capture time",
    )
    assert assert_honest([Section(
        title="LATER", claimed="reported", messages=[_msg(captured_at=None)],
    )]) is None
    # 同样：没有平台时钟的消息不能支撑强承诺（reported 段可以）。
    undated = _msg(sent_at=None, confidence="heard")
    _must_raise(
        AssertionError,
        lambda: assert_honest([Section(title="亲耳听到", claimed="heard", messages=[undated])]),
        "assert_honest accepted a heard section with no sent_at",
    )
    assert assert_honest([Section(
        title="LATER", claimed="reported", messages=[_msg(sent_at=None)],
    )]) is None


def check_coverage_policy() -> None:
    # 分母缺失/非 full 来源一律 unknown；live_at 永远拿不到 live_full 的分母。
    assert coverage("synthetic-group", DAY, heard=1, sent=None, source_kind="export") == "unknown"
    assert coverage("synthetic-group", DAY, heard=1, sent=10, source_kind="export") == "unknown"
    assert coverage("synthetic-group", DAY, heard=1, sent=10, source_kind="live_at") == "unknown"
    assert coverage("synthetic-group", DAY, heard=1, sent=10, source_kind="ntqq_db") == "unknown"
    assert coverage("synthetic-group", DAY, heard=8, sent=10, source_kind="live_full") == 0.8
    # 新增：0 是可知的 n/a，不是 unknown；越界和非 date 必须报错。
    assert coverage("synthetic-group", DAY, heard=0, sent=0, source_kind="live_full") == "n/a"
    _must_raise(
        ValueError,
        lambda: coverage("synthetic-group", DAY, heard=11, sent=10, source_kind="live_full"),
        "coverage accepted heard > sent",
    )
    _must_raise(
        TypeError,
        lambda: coverage("synthetic-group", "2026-11-27", heard=1, sent=10, source_kind="live_full"),
        "coverage accepted a non-date day",
    )


def check_ntqq_semantics() -> None:
    """本地库原始行是 observed：不能撑 heard 段，可以撑 observed/reported 段；分母未知。"""
    on_disk = _msg(
        source_kind="ntqq_db", confidence="observed", platform_id="ntqq-row",
        source_ref="qq_nt:synthetic.db:rowid:7",
    )
    _must_raise(
        AssertionError,
        lambda: assert_honest([Section(title="亲耳听到", claimed="heard", messages=[on_disk])]),
        "assert_honest accepted an ntqq_db observed row under a heard claim",
    )
    assert assert_honest([Section(title="实测", claimed="observed", messages=[on_disk])]) is None
    assert assert_honest([Section(title="LATER", claimed="reported", messages=[on_disk])]) is None
    assert coverage("synthetic-group", DAY, heard=1, sent=10, source_kind="ntqq_db") == "unknown"


def check_sent_time_policy() -> None:
    dated = _msg(platform_id="dated", content_hash="hash-dated")
    undated = _msg(platform_id="undated", sent_at=None, content_hash="hash-undated")
    assert undated.sent_at is None
    _must_raise(ValueError, lambda: _msg(sent_at="unrecorded"), "Message accepted a non-ISO sent_at")
    assert len(messages_on_day([dated, undated], DAY)) == 1
    # 无时间戳行仍保留为证据，但在组内排最后。
    merged = merge_messages([undated, dated])
    assert [m.platform_id for m in merged.messages] == ["dated", "undated"]


def check_dedupe_and_min() -> None:
    export = _msg(platform_id="p-export", source_kind="export")
    relay = _msg(platform_id="p-relay", source_kind="relay", confidence="observed")
    merged = merge_messages([export, relay])
    assert len(merged.messages) == 2, "different primary keys must not be dropped"
    assert len(merged.duplicates) == 1, "same hash across keys must be flagged"
    assert merged.duplicates[0].possible_duplicate is True
    assert worst_confidence([export, relay]) == "reported", "aggregation must take min()"
    # 新增反向用例：弱度末尾 reconstructed、空列表抛、同主键 dropped、三路同 hash 两条标记。
    assert worst_confidence([_msg(confidence="reported"), _msg(confidence="reconstructed")]) == "reconstructed"
    _must_raise(ValueError, lambda: worst_confidence([]), "worst_confidence([]) returned a default")
    same_key = merge_messages([_msg(platform_id="p1"), _msg(platform_id="p1")])
    assert len(same_key.dropped) == 1, "same primary key must be recorded as dropped"
    three = merge_messages([
        _msg(platform_id="a"), _msg(platform_id="b"), _msg(platform_id="c"),
    ])
    assert len(three.duplicates) == 2, "same hash on three keys must flag both later rows"
    assert all(m.possible_duplicate for m in three.duplicates)
    # 采集时间缺失不能伪造证据坐标。
    _must_raise(
        ValueError,
        lambda: _msg(captured_at=""),
        "Message accepted an empty captured_at",
    )
    assert _msg(captured_at=None).captured_at is None  # unknown is None, allowed
    _must_raise(
        ValueError,
        lambda: _msg(captured_at="unrecorded"),
        "Message accepted a non-ISO captured_at sentinel",
    )


def main() -> None:
    check_interface()
    check_honesty_gate()
    check_coverage_policy()
    check_sent_time_policy()
    check_ntqq_semantics()
    check_dedupe_and_min()
    print("coverage/assert_honest CI gate ok")


if __name__ == "__main__":
    main()
