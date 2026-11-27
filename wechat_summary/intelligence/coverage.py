"""Coverage, provenance and honesty guards for the QQ/WeChat collection pipeline.

Field names are the agreed ones (bus letter 2026-11-27, Jack <-> Allen):

  source_kind ∈ {live_full, live_at, export, relay, ntqq_db}
  source_ref, captured_at, sent_at
  confidence  ∈ {heard, observed, reported, reconstructed}
  addressee   ∈ {me, other, none}

Rules encoded here, so they cannot drift per report:
  1. Dedupe primary key is (source_kind, group, platform_id). A content hash that
     collides across keys is marked possible_duplicate, never dropped silently.
  2. Cursors are per (source_kind, group). No global cursor.
  3. Gaps are rows with a reason, not an inference.
  4. confidence is a per-message property; aggregation takes min(), never mean().
  5. Reply structure is an edge table, keyed by ids — never text matching.
  6. Withdrawn messages keep a tombstone row (content_removed=True) and the event stays.
  7. coverage() has no denominator when the source cannot produce one: return "unknown",
     never interpolate.
  8. assert_honest() fails a report whose "heard" sections contain anything below heard.

No third-party imports, no I/O, no clock reads outside arguments: every function is
pure, so the tests stay synthetic and the CI assertion stays cheap.
"""
from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from datetime import date
from datetime import datetime
from typing import Iterable, Literal, Sequence

SourceKind = Literal["live_full", "live_at", "export", "relay", "ntqq_db"]
Confidence = Literal["heard", "observed", "reported", "reconstructed"]
Addressee = Literal["me", "other", "none"]

SOURCE_KINDS: tuple[SourceKind, ...] = ("live_full", "live_at", "export", "relay", "ntqq_db")
CONFIDENCE_ORDER: tuple[Confidence, ...] = ("heard", "observed", "reported", "reconstructed")
ADDRESSEES: tuple[Addressee, ...] = ("me", "other", "none")

#: A source that can prove it saw every message in a window. Everything else cannot
#: carry a coverage denominator.
FULL_SOURCES: frozenset[SourceKind] = frozenset({"live_full"})


@dataclass(frozen=True)
class Message:
    group: str
    platform_id: str
    source_kind: SourceKind
    source_ref: str
    sent_at: str | None  # ISO 8601, platform clock; None = the source never showed one (OCR, some exports)
    captured_at: str | None  # ISO 8601, our clock; None = the source never recorded one
    confidence: Confidence
    addressee: Addressee
    content_hash: str | None = None
    text: str = ""
    content_removed: bool = False  # tombstone: recalled / expired attachment
    possible_duplicate: bool = False

    def __post_init__(self) -> None:
        if self.source_kind not in SOURCE_KINDS:
            raise ValueError(f"source_kind must be one of {SOURCE_KINDS}, got {self.source_kind!r}")
        if self.confidence not in CONFIDENCE_ORDER:
            raise ValueError(f"confidence must be one of {CONFIDENCE_ORDER}, got {self.confidence!r}")
        if self.addressee not in ADDRESSEES:
            raise ValueError(f"addressee must be one of {ADDRESSEES}, got {self.addressee!r}")
        if self.sent_at is not None:
            # The capture clock must never stand in for the platform clock: a screenshot time is when we
            # looked, not when it was said. Unknown stays None and is refused by strong claims below.
            try:
                datetime.fromisoformat(self.sent_at)
            except ValueError as error:
                raise ValueError(f"sent_at must be ISO 8601 or None, got {self.sent_at!r}") from error
        if self.captured_at is not None:
            # A capture time we cannot parse is not an audit coordinate. Unknown is None, not a string
            # sentinel: a sentinel would satisfy "has a value" while recording nothing.
            try:
                datetime.fromisoformat(self.captured_at)
            except ValueError as error:
                raise ValueError(f"captured_at must be ISO 8601 or None, got {self.captured_at!r}") from error

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.source_kind, self.group, self.platform_id)

    @property
    def hash(self) -> str:
        if self.content_hash:
            return self.content_hash
        return hashlib.sha1(self.text.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True)
class Gap:
    """A window we know we did not fully see. Written down, never inferred away."""

    group: str
    source_kind: SourceKind
    from_ts: str | None
    to_ts: str | None
    reason: Literal[
        "no_source_during_window",
        "export_interval_unknown",
        "db_lag",
        "permission_denied",
        "attachment_unreadable",
        "not_full_source",
        "capture_time_unknown",
        "sent_time_unknown",
    ]


@dataclass(frozen=True)
class Cursor:
    source_kind: SourceKind
    group: str
    value: str  # file offset, last sent_at, or seq — source-specific, opaque here


@dataclass(frozen=True)
class Edge:
    """A reply/forward relationship. Built from ids, never from '@name' text."""

    group: str
    child_id: str
    parent_id: str
    kind: Literal["reply", "quote", "forward"]


@dataclass
class MergeResult:
    messages: list[Message] = field(default_factory=list)
    duplicates: list[Message] = field(default_factory=list)  # possible_duplicate, kept for audit
    dropped: list[tuple[tuple[str, str, str], tuple[str, str, str]]] = field(default_factory=list)


def merge_messages(incoming: Iterable[Message]) -> MergeResult:
    """Primary key wins; a later row with the same content hash on a different key is kept
    and flagged. Nothing is dropped silently — a silent drop inflates coverage."""
    by_key: dict[tuple[str, str, str], Message] = {}
    hash_to_key: dict[str, tuple[str, str, str]] = {}
    result = MergeResult()
    for message in incoming:
        existing = by_key.get(message.key)
        if existing is not None:
            result.dropped.append((message.key, existing.key))
            continue
        other = hash_to_key.get(message.hash)
        if other is not None and other != message.key:
            message = Message(**{**message.__dict__, "possible_duplicate": True})
            result.duplicates.append(message)
        by_key[message.key] = message
        hash_to_key.setdefault(message.hash, message.key)
    # Undated rows sort last within their group: they are still evidence, but they cannot be placed.
    result.messages = sorted(
        by_key.values(),
        key=lambda m: (m.group, m.sent_at is None, m.sent_at or "", m.platform_id),
    )
    return result


def worst_confidence(messages: Sequence[Message]) -> Confidence:
    """Aggregate by min(): one reported line makes the paragraph reported."""
    if not messages:
        raise ValueError("worst_confidence() needs at least one message")
    return max(messages, key=lambda m: CONFIDENCE_ORDER.index(m.confidence)).confidence


def coverage(group: str, day: date, heard: int, sent: int | None, source_kind: SourceKind) -> float | str:
    """Observed / actually sent. No denominator → 'unknown'. Never an estimate.

    `heard` and `sent` must already be restricted to that `day` and `group`: this function does
    no filtering, because the counts come from the source adapter. Use `messages_on_day` to
    derive them from a message list, so a wrong-day report is impossible to build by accident.
    """
    if not isinstance(day, date):
        raise TypeError(f"day must be a date, got {type(day).__name__}")
    if source_kind not in FULL_SOURCES or sent is None:
        return "unknown"
    if sent == 0:
        return "n/a"  # a day with no messages is knowable, and is not the same as "unknown"
    if sent < 0:
        raise ValueError(f"sent must not be negative: {sent}")
    if heard < 0 or heard > sent:
        raise ValueError(f"impossible coverage for {group} {day}: heard={heard} sent={sent}")
    return round(heard / sent, 3)


def messages_on_day(messages: Iterable[Message], day: date) -> list[Message]:
    """Filter by the platform clock, not the capture clock. Used to feed `coverage` honestly."""
    # A message with no platform clock cannot be placed on a day; it belongs to a gap, not to a count.
    return [
        m
        for m in messages
        if m.sent_at is not None and datetime.fromisoformat(m.sent_at).date() == day
    ]


def gap_for_window(
    group: str, source_kind: SourceKind, from_ts: str | None, to_ts: str | None, reason: str
) -> Gap:
    return Gap(
        group=group,
        source_kind=source_kind,
        from_ts=from_ts,
        to_ts=to_ts,
        reason=reason,  # type: ignore[arg-type]
    )


@dataclass(frozen=True)
class Section:
    title: str
    claimed: Confidence  # what the heading promises the reader
    messages: Sequence[Message]


ALLOWED_CLAIM: dict[str, tuple[Confidence, ...]] = {
    "heard": ("heard",),
    "observed": ("heard", "observed"),
    "reported": CONFIDENCE_ORDER,
}


STRONG_CLAIMS: tuple[Confidence, ...] = ("heard", "observed")


def assert_honest(sections: Sequence[Section]) -> None:
    """Raise when a section promises more than its weakest message can support.

    This is the CI gate: it is deliberately blunt, so a wrong heading fails the build
    instead of reaching fortuna's brief. Three refusals beyond the plain comparison:
      * an unknown `claimed` is an error, not a silent exact-match fallback;
      * a strong claim with no messages is refused — no evidence, no heading;
      * a tombstone (recalled/expired) may never back a strong claim: the event survives,
        its content does not.
    """
    for section in sections:
        if section.claimed not in CONFIDENCE_ORDER:
            raise ValueError(f"section {section.title!r} claims unknown confidence {section.claimed!r}")
        if section.claimed in STRONG_CLAIMS and not section.messages:
            raise AssertionError(f"section {section.title!r} claims {section.claimed!r} with no evidence")
        allowed = ALLOWED_CLAIM[section.claimed]
        for message in section.messages:
            if message.content_removed and section.claimed in STRONG_CLAIMS:
                raise AssertionError(
                    f"section {section.title!r} claims {section.claimed!r} but carries a tombstone "
                    f"(group={message.group} id={message.platform_id})"
                )
            if message.sent_at is None and section.claimed in STRONG_CLAIMS:
                raise AssertionError(
                    f"section {section.title!r} claims {section.claimed!r} but the message "
                    f"(group={message.group} id={message.platform_id}) has no platform timestamp; "
                    f"we cannot say when it was said"
                )
            if message.captured_at is None and section.claimed in STRONG_CLAIMS:
                raise AssertionError(
                    f"section {section.title!r} claims {section.claimed!r} but the message "
                    f"(group={message.group} id={message.platform_id}) has no capture time; "
                    f"'heard' needs a clock, not just a value"
                )
            if message.confidence not in allowed:
                raise AssertionError(
                    f"section {section.title!r} claims {section.claimed!r} "
                    f"but carries a {message.confidence!r} message "
                    f"(group={message.group} id={message.platform_id} source={message.source_kind})"
                )


def _validate_policy() -> None:
    """Import-time self-check: a drifted policy table must fail loudly, not behave differently.

    ALLOWED_CLAIM drives every honesty decision, so a typo'd key or a dropped strong claim would
    quietly change what the gate accepts while the tests still pass.
    """
    strong = {"heard", "observed", "reported"}
    unknown = set(ALLOWED_CLAIM) - set(CONFIDENCE_ORDER)
    if unknown:
        raise RuntimeError(f"ALLOWED_CLAIM has claims that are not confidences: {sorted(unknown)}")
    missing = strong - set(ALLOWED_CLAIM)
    if missing:
        raise RuntimeError(f"ALLOWED_CLAIM is missing claims: {sorted(missing)}")
    for claim, allowed in ALLOWED_CLAIM.items():
        if claim not in allowed:
            raise RuntimeError(f"ALLOWED_CLAIM[{claim!r}] must allow its own claim")
        bad = set(allowed) - set(CONFIDENCE_ORDER)
        if bad:
            raise RuntimeError(f"ALLOWED_CLAIM[{claim!r}] allows unknown confidences: {sorted(bad)}")


_validate_policy()
