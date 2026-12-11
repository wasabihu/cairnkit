"""Offline tests for memory governance primitives and snapshot provenance filters."""

from __future__ import annotations

import pytest

from cairnkit import (
    SOURCE_KINDS,
    GroundingRef,
    MemoryItem,
    MemoryProvenance,
    RetractionReport,
    RevisionGuard,
    check_commit_guard,
    detect_retracted_grounding,
    has_independent_evidence,
    independent_origin_ids,
    is_confirmed_for_injection,
    is_grounded_in_source,
    prune_grounding_refs,
    render_snapshot,
)


def test_provenance_validation_and_origins():
    p = MemoryProvenance(source_kind="user_stated", source_id=" msg-1 ")
    assert p.source_id == "msg-1"
    assert p.effective_origins() == frozenset({"msg-1"})

    derived = MemoryProvenance(
        source_kind="observed",
        source_id="msg-5",
        origin_ids=("msg-1", " msg-2 ", ""),
    )
    assert derived.effective_origins() == frozenset({"msg-1", "msg-2"})

    with pytest.raises(ValueError, match="source_kind"):
        MemoryProvenance(source_kind="guessed", source_id="msg-1")  # type: ignore[arg-type]

    with pytest.raises(ValueError, match="source_id"):
        MemoryProvenance(source_kind="user_stated", source_id="   ")

    assert SOURCE_KINDS == ("user_stated", "observed", "inferred")


def test_independent_evidence_blocks_recall_feedback_loop():
    # Repeated recalls derived from the same root message must count as ONE origin.
    first = MemoryProvenance(source_kind="user_stated", source_id="msg-1")
    recalled_copy = MemoryProvenance(
        source_kind="observed",
        source_id="msg-9",
        origin_ids=("msg-1",),
    )
    assert independent_origin_ids([first, recalled_copy]) == frozenset({"msg-1"})
    assert not has_independent_evidence([first, recalled_copy], min_sources=2)

    # A second distinct root message raises independent evidence count to 2.
    second_independent = MemoryProvenance(source_kind="user_stated", source_id="msg-14")
    assert has_independent_evidence([first, recalled_copy, second_independent], min_sources=2)

    with pytest.raises(ValueError, match="min_sources"):
        has_independent_evidence([first], min_sources=0)


def test_commit_guard_blocks_generation_drift_and_tombstones():
    guard = RevisionGuard(
        expected_generation=3,
        excluded_source_ids=frozenset({"msg-deleted", "msg-revoked"}),
    )

    ok = check_commit_guard(3, ["msg-10", "msg-11"], guard)
    assert ok.allowed
    assert ok.reason == ""
    assert ok.blocked_source_ids == ()

    stale = check_commit_guard(4, ["msg-10"], guard)
    assert not stale.allowed
    assert stale.reason == "generation_mismatch"

    tombstone = check_commit_guard(3, ["msg-10", "msg-deleted"], guard)
    assert not tombstone.allowed
    assert tombstone.reason == "excluded_source"
    assert tombstone.blocked_source_ids == ("msg-deleted",)

    negative = check_commit_guard(-1, ["msg-10"], guard)
    assert not negative.allowed
    assert negative.reason == "invalid_generation"


def test_is_confirmed_for_injection():
    assert is_confirmed_for_injection("user_stated")
    assert is_confirmed_for_injection("observed")
    assert not is_confirmed_for_injection("inferred")
    assert is_confirmed_for_injection("inferred", attested_by="reviewer-1")
    assert not is_confirmed_for_injection("unknown")


def test_is_grounded_in_source_english_and_cjk():
    assert is_grounded_in_source(
        "Prefers morning tee times and sparkling water",
        "Customer said they prefer morning tee times with sparkling water.",
    )
    assert not is_grounded_in_source(
        "Allergic to peanuts and travels to Boston monthly",
        "Customer asked for an invoice copy for April.",
    )

    assert is_grounded_in_source(
        "习惯用思维导图整理每周读书笔记",
        "我平时习惯用思维导图来整理每周的读书笔记。",
    )
    assert not is_grounded_in_source(
        "计划下周去图书馆归还借阅的教材",
        "今天主要讨论了项目管理里的进度拆解方法。",
    )

    # Fail-closed on empty or stopword-only inputs.
    assert not is_grounded_in_source("", "anything here")
    assert not is_grounded_in_source("the and for", "the and for")
    assert not is_grounded_in_source("Prefers morning", "")
    with pytest.raises(ValueError, match="min_overlap"):
        is_grounded_in_source("hello", "hello", min_overlap=0.0)


def test_render_snapshot_source_kind_filtering_and_label_formatting():
    items = [
        MemoryItem(
            id="m1",
            text="Prefers concise checklists.",
            label="preference",
            source_kind="user_stated",
        ),
        MemoryItem(
            id="m2", text="Might prefer evening calls.", label="preference", source_kind="inferred"
        ),
        MemoryItem(id="m3", text="Submitted onboarding form.", source_kind="observed"),
    ]

    # Backward compatible default: all safe items included without provenance suffix.
    text_default, ids_default = render_snapshot(items)
    assert ids_default == ["m1", "m2", "m3"]
    assert "[preference] Prefers concise checklists." in text_default

    # Exclude unverified inferred candidates and render source_kind tags.
    text_filtered, ids_filtered = render_snapshot(
        items,
        exclude_source_kinds=("inferred",),
        include_source_kind=True,
    )
    assert ids_filtered == ["m1", "m3"]
    assert "[preference | user_stated] Prefers concise checklists." in text_filtered
    assert "[observed] Submitted onboarding form." in text_filtered
    assert "evening calls" not in text_filtered

    # require_confirmed admits attested inferred entries while blocking unattested ones.
    attested = MemoryItem(
        id="m4",
        text="Prefers morning check-ins.",
        label="preference",
        source_kind="inferred",
        attested_by="user-1",
    )
    text_conf, ids_conf = render_snapshot(
        [*items, attested],
        require_confirmed=True,
        include_source_kind=True,
    )
    assert ids_conf == ["m1", "m3", "m4"]
    assert "evening calls" not in text_conf
    assert "morning check-ins" in text_conf


def test_detect_retracted_grounding_partial_full_and_prune():
    with pytest.raises(ValueError, match="source_id"):
        GroundingRef(source_id="   ")

    refs = [
        GroundingRef(source_id=" fact-1 ", text=" Prefers quiet rooms. "),
        GroundingRef(source_id="fact-2", text="Drinks jasmine tea."),
        GroundingRef(source_id="fact-1", text="Duplicate entry ignored."),
        GroundingRef(source_id="fact-3", text="Lives in Hangzhou."),
    ]
    partial = detect_retracted_grounding(refs, {"fact-1"})
    assert isinstance(partial, RetractionReport)
    assert partial.cited_count == 3
    assert partial.live_ids == ("fact-1",)
    assert [r.source_id for r in partial.retracted] == ["fact-2", "fact-3"]
    assert partial.retracted_ids == frozenset({"fact-2", "fact-3"})
    assert not partial.needs_rebuild
    assert bool(partial)

    # Full disappearance triggers full rebuild signal.
    gone = detect_retracted_grounding(refs, set())
    assert gone.cited_count == 3
    assert gone.live_ids == ()
    assert gone.needs_rebuild
    assert bool(gone)

    # Empty reference list never flags rebuild.
    empty = detect_retracted_grounding([], {"fact-1"})
    assert empty.cited_count == 0
    assert not empty.needs_rebuild
    assert not bool(empty)

    # Prune removes only acted-on IDs while keeping deferred retracted refs intact.
    remaining = prune_grounding_refs(refs[:2] + refs[3:], {"fact-2"})
    assert [r.source_id for r in remaining] == ["fact-1", "fact-3"]
