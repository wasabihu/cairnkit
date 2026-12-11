"""Offline tests for interleave fusion and deterministic Chinese date-window parsing."""

from __future__ import annotations

from datetime import date

import pytest

from cairnkit.knowledge import (
    Chunk,
    ChunkHit,
    DateWindow,
    Document,
    KnowledgeBase,
    Query,
    SQLiteStore,
    extract_chinese_date_window,
    interleave_fusion,
    rrf,
)


def _hit(chunk_id: str, via: str, score: float = 0.8) -> ChunkHit:
    doc = Document(id=f"doc-{chunk_id}", collection="notes", title=f"Title {chunk_id}")
    chunk = Chunk(id=chunk_id, document_id=doc.id, ordinal=0, heading_path="", text=chunk_id)
    return ChunkHit(chunk=chunk, document=doc, score=score, snippet=chunk_id, via=(via,))


class _TinyEmbedder:
    name = "tiny-test"

    def embed_documents(self, texts):
        return [self.embed_query(t) for t in texts]

    def embed_query(self, text: str) -> list[float]:
        # Dimension 0 tracks "semantic twin" concepts; dimension 1 tracks keyword-heavy notes.
        if "过敏" in text or "花生" in text or "nut" in text.lower():
            return [1.0, 0.0]
        return [0.0, 1.0]


def test_interleave_fusion_preserves_single_arm_top_hit_and_merges_via():
    semantic_twin = _hit("c-twin", "vector", 0.95)
    both_a = _hit("c-both-a", "vector", 0.70)
    both_b = _hit("c-both-b", "vector", 0.65)
    lex_only = _hit("c-lex-1", "lexical", 0.90)

    # Under RRF, items appearing in both lists accumulate two 1/(k+rank) contributions
    # and can outrank a vector #1 hit that has zero keyword overlap.
    rrf_ranked = rrf(
        [
            [lex_only, _hit("c-both-a", "lexical"), _hit("c-both-b", "lexical")],
            [semantic_twin, both_a, both_b],
        ]
    )
    assert rrf_ranked[0].chunk.id == "c-both-a"

    # Under interleave_fusion, semantic #1 stays #1, duplicates merge `via`, and scores decrease.
    interleaved = interleave_fusion(
        [
            [semantic_twin, both_a, both_b],
            [lex_only, _hit("c-both-a", "lexical"), _hit("c-both-b", "lexical")],
        ]
    )
    assert [h.chunk.id for h in interleaved] == ["c-twin", "c-lex-1", "c-both-a", "c-both-b"]
    by_id = {h.chunk.id: h for h in interleaved}
    assert by_id["c-both-a"].via == ("vector", "lexical")
    assert by_id["c-twin"].via == ("vector",)
    scores = [h.score for h in interleaved]
    assert scores == sorted(scores, reverse=True)
    assert len(set(scores)) == len(scores)


def test_knowledge_base_interleave_mode_and_validation():
    store = SQLiteStore(":memory:")
    store.ensure_collection("notes", language="zh")

    with pytest.raises(ValueError, match="fusion"):
        KnowledgeBase(store, _TinyEmbedder(), fusion="unknown")  # type: ignore[arg-type]

    kb = KnowledgeBase(store, _TinyEmbedder(), fusion="interleave", min_similarity=0.5)
    kb.add(
        Document(
            id="doc-allergy",
            collection="notes",
            title="饮食禁忌",
            text="对花生严重过敏，点餐必须避开坚果。",
        )
    )
    kb.add(
        Document(
            id="doc-lunch",
            collection="notes",
            title="餐厅推荐",
            text="今日午餐推荐餐厅清单，适合聚餐。",
        )
    )

    hits = kb.search(Query(text="nut 餐厅推荐", collections=["notes"], limit=5))
    assert hits
    assert hits[0].document.id == "doc-allergy"


@pytest.mark.parametrize(
    ("query", "expected_start", "expected_end"),
    [
        ("2026年2月3日会议纪要", date(2026, 2, 3), date(2026, 2, 3)),
        ("查 2024-02-29 的记录", date(2024, 2, 29), date(2024, 2, 29)),
        ("2024年2月复盘", date(2024, 2, 1), date(2024, 2, 29)),
        ("2026年2月复盘", date(2026, 2, 1), date(2026, 2, 28)),
        ("2025年第三季度总结", date(2025, 7, 1), date(2025, 9, 30)),
        ("2025年Q1财报", date(2025, 1, 1), date(2025, 3, 31)),
        ("2026年上半年计划", date(2026, 1, 1), date(2026, 6, 30)),
        ("去年下半年发生了什么", date(2025, 7, 1), date(2025, 12, 31)),
        ("今年三月预算", date(2026, 3, 1), date(2026, 3, 31)),
        ("上个月的支出明细", date(2026, 11, 1), date(2026, 11, 30)),
        ("本月工作汇总", date(2026, 12, 1), date(2026, 12, 31)),
        ("近3个月的变化", date(2026, 9, 11), date(2026, 12, 11)),
        ("最近兩個月的記錄", date(2026, 10, 11), date(2026, 12, 11)),
        ("上周张三发的文档", date(2026, 11, 30), date(2026, 12, 6)),
        ("上週的會議紀要", date(2026, 11, 30), date(2026, 12, 6)),
        ("本周安排", date(2026, 12, 7), date(2026, 12, 13)),
        ("最近两周反馈", date(2026, 11, 28), date(2026, 12, 11)),
        ("昨天的对话", date(2026, 12, 10), date(2026, 12, 10)),
        ("近7天报错日志", date(2026, 12, 5), date(2026, 12, 11)),
        ("今年年报", date(2026, 1, 1), date(2026, 12, 31)),
        ("去年年底的复盘", date(2025, 11, 1), date(2025, 12, 31)),
        ("去年底", date(2025, 11, 1), date(2025, 12, 31)),
        ("今年年初计划", date(2026, 1, 1), date(2026, 2, 28)),
        ("2024年初规划", date(2024, 1, 1), date(2024, 2, 29)),
        ("上周文档", date(2026, 11, 30), date(2026, 12, 6)),
        ("本月文章汇总", date(2026, 12, 1), date(2026, 12, 31)),
        ("近3个月文章", date(2026, 9, 11), date(2026, 12, 11)),
        ("上周品牌会议", date(2026, 11, 30), date(2026, 12, 6)),
        ("近半年", date(2026, 6, 11), date(2026, 12, 11)),
        ("最近一年", date(2025, 12, 11), date(2026, 12, 11)),
        ("客服电话0571-8888，查上周记录", date(2026, 11, 30), date(2026, 12, 6)),
    ],
)
def test_extract_chinese_date_window_positive(query: str, expected_start: date, expected_end: date):
    ref = date(2026, 12, 11)  # Friday
    win = extract_chinese_date_window(query, reference_date=ref)
    assert isinstance(win, DateWindow)
    assert (win.start, win.end) == (expected_start, expected_end)
    assert win.iso_range() == (expected_start.isoformat(), expected_end.isoformat())


def test_extract_chinese_date_window_month_rollover_clamping():
    # January -> December across year boundary, and Mar 31 -> Feb 28 clamping.
    jan_prev = extract_chinese_date_window("上个月的汇报", reference_date=date(2026, 1, 15))
    assert jan_prev is not None
    assert (jan_prev.start, jan_prev.end) == (date(2025, 12, 1), date(2025, 12, 31))

    mar_roll = extract_chinese_date_window("近1个月记录", reference_date=date(2026, 3, 31))
    assert mar_roll is not None
    assert (mar_roll.start, mar_roll.end) == (date(2026, 2, 28), date(2026, 3, 31))


@pytest.mark.parametrize(
    "query",
    [
        "",
        "   ",
        "产品周期分析与迭代节奏",
        "周围竞品调研",
        "风花雪月的散文",
        "前天涯海角游记",
        "上周刊精选文章",
        "近一周年庆典方案",
        "2026年2月30日无效日期",
        "2026-13-01",
        "客服电话0571-8",
        "近2000年历史",
        "前天涯海角",
        "没有时间词的普通问题",
    ],
)
def test_extract_chinese_date_window_negative_controls(query: str):
    assert extract_chinese_date_window(query, reference_date=date(2026, 12, 11)) is None
