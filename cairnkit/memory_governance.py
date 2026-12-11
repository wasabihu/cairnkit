"""Pure memory governance primitives: provenance, grounding, and commit guards.

Storage, transactions, and access control stay in the host application. This module
provides small, zero-dependency helpers for three recurring failure modes in long-lived
agent memory systems:

* **Source classification & recall feedback loops.** Track whether a memory came from an
  explicit user statement, an external observation, or a model inference, and count
  independent root sources rather than repeated recalls of the same origin.
* **Source grounding.** Verify that a proposed memory entry is grounded in the source
  utterance instead of re-filing recalled history or assistant paraphrases.
* **Delete-resurrection races.** Check the host's revocation generation and Tombstone
  source exclusions inside the commit transaction so an in-flight background worker
  cannot write back deleted or revoked evidence under a fresh ID.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from typing import Literal

SourceKind = Literal["user_stated", "observed", "inferred"]
SOURCE_KINDS: tuple[SourceKind, ...] = ("user_stated", "observed", "inferred")

_LATIN_WORD = re.compile(r"[a-z0-9]+")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]+")
_LATIN_STOP = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "that",
        "this",
        "from",
        "they",
        "them",
        "their",
        "there",
        "have",
        "has",
        "had",
        "was",
        "were",
        "will",
        "would",
        "about",
        "into",
        "onto",
        "over",
        "under",
        "than",
        "then",
        "when",
        "what",
        "which",
        "who",
        "whom",
        "whose",
        "why",
        "how",
        "also",
        "just",
        "said",
        "says",
        "told",
        "tell",
        "asked",
        "wants",
        "want",
        "like",
        "likes",
        "could",
        "should",
        "his",
        "her",
        "hers",
        "him",
        "she",
        "you",
        "your",
        "our",
        "are",
        "not",
        "but",
        "can",
        "all",
        "any",
        "one",
        "two",
        "today",
        "tomorrow",
    }
)
_CJK_SINGLE_STOP = frozenset("的了是在我和你他她它这那也就都有把被给让会要能去来到说")


@dataclass(frozen=True)
class MemoryProvenance:
    """Origin record attached to a memory entry or derived summary."""

    source_kind: SourceKind
    source_id: str
    origin_ids: tuple[str, ...] = ()
    attested_by: str = ""

    def __post_init__(self) -> None:
        if self.source_kind not in SOURCE_KINDS:
            raise ValueError(f"source_kind must be one of {SOURCE_KINDS}, got {self.source_kind!r}")
        if not self.source_id or not self.source_id.strip():
            raise ValueError("source_id must be a non-empty string")
        cleaned_origins = tuple(o.strip() for o in self.origin_ids if o and o.strip())
        object.__setattr__(self, "source_id", self.source_id.strip())
        object.__setattr__(self, "origin_ids", cleaned_origins)
        object.__setattr__(self, "attested_by", self.attested_by.strip())

    def effective_origins(self) -> frozenset[str]:
        """Root evidence IDs backing this entry; falls back to ``source_id``."""
        return frozenset(self.origin_ids) if self.origin_ids else frozenset({self.source_id})


@dataclass(frozen=True)
class RevisionGuard:
    """Snapshot of revocation state captured when a background review starts.

    Pass this into :func:`check_commit_guard` inside the host's write transaction before
    persisting any asynchronously extracted memory.
    """

    expected_generation: int
    excluded_source_ids: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        cleaned = frozenset(s.strip() for s in self.excluded_source_ids if s and s.strip())
        object.__setattr__(self, "excluded_source_ids", cleaned)


@dataclass(frozen=True)
class CommitGuardResult:
    """Outcome of checking a candidate memory commit against revocation state."""

    allowed: bool
    reason: str = ""
    blocked_source_ids: tuple[str, ...] = ()


def check_commit_guard(
    current_generation: int,
    candidate_source_ids: Collection[str],
    guard: RevisionGuard,
) -> CommitGuardResult:
    """Verify that a background memory write may still commit.

    Blocks the commit when:
    * either generation counter is negative (fail-closed);
    * the host's current revocation generation changed since the job started; or
    * any candidate source/origin ID appears in ``guard.excluded_source_ids`` (Tombstone).
    """
    if current_generation < 0 or guard.expected_generation < 0:
        return CommitGuardResult(allowed=False, reason="invalid_generation")
    if current_generation != guard.expected_generation:
        return CommitGuardResult(allowed=False, reason="generation_mismatch")
    normalized = {s.strip() for s in candidate_source_ids if s and s.strip()}
    blocked = sorted(normalized & guard.excluded_source_ids)
    if blocked:
        return CommitGuardResult(
            allowed=False,
            reason="excluded_source",
            blocked_source_ids=tuple(blocked),
        )
    return CommitGuardResult(allowed=True)


def is_confirmed_for_injection(source_kind: str, *, attested_by: str = "") -> bool:
    """Whether an entry's provenance allows default injection into conversation snapshots.

    Unverified ``"inferred"`` candidates must stay out of confirmed fact snapshots until
    explicitly attested by a user or reviewer (``attested_by`` non-empty).
    """
    kind = source_kind.strip()
    if kind == "inferred":
        return bool(attested_by.strip())
    return kind in ("user_stated", "observed")


def independent_origin_ids(provenances: Sequence[MemoryProvenance]) -> frozenset[str]:
    """Deduplicate root evidence IDs across entries to prevent recall feedback loops."""
    roots: set[str] = set()
    for prov in provenances:
        roots.update(prov.effective_origins())
    return frozenset(roots)


def has_independent_evidence(
    provenances: Sequence[MemoryProvenance],
    *,
    min_sources: int = 2,
) -> bool:
    """Return True only when at least ``min_sources`` distinct root origins support a claim."""
    if min_sources < 1:
        raise ValueError("min_sources must be >= 1")
    return len(independent_origin_ids(provenances)) >= min_sources


def _content_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for word in _LATIN_WORD.findall(text.lower()):
        if word.isdigit():
            tokens.add(f"num:{word}")
        elif len(word) > 2 and word not in _LATIN_STOP:
            # Five-char stem keeps common inflections aligned (visiting/visit, gloves/glove).
            tokens.add(f"en:{word[:5]}")
    for run in _CJK_RUN.findall(text):
        if len(run) == 1:
            if run not in _CJK_SINGLE_STOP:
                tokens.add(f"zh:{run}")
            continue
        for i in range(len(run) - 1):
            bigram = run[i : i + 2]
            if not all(ch in _CJK_SINGLE_STOP for ch in bigram):
                tokens.add(f"zh:{bigram}")
    return tokens


def is_grounded_in_source(
    candidate_text: str,
    source_text: str,
    *,
    min_overlap: float = 0.5,
) -> bool:
    """Return True when ``candidate_text`` shares enough content tokens with ``source_text``.

    Fail-closed on empty or stopword-only inputs. Supports both Latin scripts (5-char
    stems plus digits) and CJK text (character bigrams).
    """
    if not 0.0 < min_overlap <= 1.0:
        raise ValueError("min_overlap must be in (0, 1]")
    candidate_tokens = _content_tokens(candidate_text)
    if not candidate_tokens:
        return False
    source_tokens = _content_tokens(source_text)
    if not source_tokens:
        return False
    return len(candidate_tokens & source_tokens) / len(candidate_tokens) >= min_overlap


@dataclass(frozen=True)
class GroundingRef:
    """Reference from a derived summary or view back to its backing source record."""

    source_id: str
    text: str = ""

    def __post_init__(self) -> None:
        if not self.source_id or not self.source_id.strip():
            raise ValueError("source_id must be a non-empty string")
        object.__setattr__(self, "source_id", self.source_id.strip())
        object.__setattr__(self, "text", self.text.strip())


@dataclass(frozen=True)
class RetractionReport:
    """Result of checking summary backing references against live host records."""

    retracted: tuple[GroundingRef, ...] = ()
    live_ids: tuple[str, ...] = ()
    cited_count: int = 0

    @property
    def retracted_ids(self) -> frozenset[str]:
        """IDs of cited backing records that are no longer live."""
        return frozenset(ref.source_id for ref in self.retracted)

    @property
    def needs_rebuild(self) -> bool:
        """True when every cited backing record vanished and incremental editing cannot salvage."""
        return self.cited_count > 0 and len(self.retracted) == self.cited_count

    def __bool__(self) -> bool:
        return bool(self.retracted)


def detect_retracted_grounding(
    refs: Sequence[GroundingRef],
    live_source_ids: Collection[str],
) -> RetractionReport:
    """Partition summary backing refs into live IDs and missing/retracted refs.

    Preserves first-seen order and deduplicates by ``source_id`` so incremental
    summary refreshes can retract claims whose underlying facts were deleted.
    """
    live = {s.strip() for s in live_source_ids if s and s.strip()}
    retracted: list[GroundingRef] = []
    live_refs: list[str] = []
    seen: set[str] = set()
    for ref in refs:
        if ref.source_id in seen:
            continue
        seen.add(ref.source_id)
        if ref.source_id in live:
            live_refs.append(ref.source_id)
        else:
            retracted.append(ref)
    return RetractionReport(
        retracted=tuple(retracted),
        live_ids=tuple(live_refs),
        cited_count=len(seen),
    )


def prune_grounding_refs(
    refs: Sequence[GroundingRef],
    acted_ids: Collection[str],
) -> tuple[GroundingRef, ...]:
    """Drop only references that were actually retracted in the refresh pass.

    Deferred retracted refs stay in the list so a subsequent refresh still knows
    the summary cites missing evidence.
    """
    drop = {s.strip() for s in acted_ids if s and s.strip()}
    return tuple(ref for ref in refs if ref.source_id not in drop)


__all__ = [
    "SOURCE_KINDS",
    "CommitGuardResult",
    "GroundingRef",
    "MemoryProvenance",
    "RetractionReport",
    "RevisionGuard",
    "SourceKind",
    "check_commit_guard",
    "detect_retracted_grounding",
    "has_independent_evidence",
    "independent_origin_ids",
    "is_confirmed_for_injection",
    "is_grounded_in_source",
    "prune_grounding_refs",
]
