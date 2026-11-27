"""CI gate for the coverage / assert_honest contract (synthetic data only).

Runs in CI before any brief can be published. No I/O beyond stdout, no clock reads,
no credentials, no chat access. This is the snippet sent to Jack Kilby for review.
"""
from __future__ import annotations

import inspect
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from wechat_summary.intelligence.coverage import (  # noqa: E402
    Message, Section, assert_honest, coverage, merge_messages, worst_confidence,
)

DAY = date(2026, 11, 27)


def _msg(**over):
    values = dict(
        group="synthetic-group", platform_id="synthetic-1", source_kind="export",
        source_ref="ci-fixture", sent_at="2026-11-27T09:00:00+08:00",
        captured_at="", confidence="reported", addressee="none",
        content_hash="ci-hash-a", text="合成文本",
    )
    values.update(over)
    return Message(**values)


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


def check_honesty_gate() -> None:
    reported = _msg()
    # 标题承诺 "heard"，段内最弱消息只有 reported → 必须拒绝出稿。
    try:
        assert_honest([Section(title="亲耳听到：合成群", claimed="heard", messages=[reported])])
    except AssertionError:
        pass
    else:
        raise AssertionError("assert_honest accepted a 'heard' heading carrying reported evidence")
    # 同为 reported 的标题允许通过；observed 则仍要拒绝。
    assert_honest([Section(title="LATER｜留待后续摘要", claimed="reported", messages=[reported])]) is None
    try:
        assert_honest([Section(title="实测", claimed="observed", messages=[reported])])
    except AssertionError:
        pass
    else:
        raise AssertionError("assert_honest accepted an 'observed' heading carrying reported evidence")


def check_coverage_policy() -> None:
    # 分母缺失一律 unknown；live_at 永远拿不到 live_full 的分母。
    assert coverage("synthetic-group", DAY, heard=1, sent=None, source_kind="export") == "unknown"
    assert coverage("synthetic-group", DAY, heard=1, sent=10, source_kind="export") == "unknown"
    assert coverage("synthetic-group", DAY, heard=1, sent=10, source_kind="live_at") == "unknown"
    assert coverage("synthetic-group", DAY, heard=1, sent=10, source_kind="ntqq_db") == "unknown"
    assert coverage("synthetic-group", DAY, heard=8, sent=10, source_kind="live_full") == 0.8


def check_dedupe_and_min() -> None:
    export = _msg(platform_id="p-export", source_kind="export")
    relay = _msg(platform_id="p-relay", source_kind="relay", confidence="observed")
    merged = merge_messages([export, relay])
    assert len(merged.messages) == 2, "different primary keys must not be dropped"
    assert len(merged.duplicates) == 1, "same hash across keys must be flagged"
    assert merged.duplicates[0].possible_duplicate is True
    assert worst_confidence([export, relay]) == "reported", "aggregation must take min()"


def main() -> None:
    check_interface()
    check_honesty_gate()
    check_coverage_policy()
    check_dedupe_and_min()
    print("coverage/assert_honest CI gate ok")


if __name__ == "__main__":
    main()
