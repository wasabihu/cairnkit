"""Offline walkthrough of recallable tool-output elision and recall calibration.

Run offline: ``uv run python examples/recallable_elision_demo.py``

Demonstrates:
1. Large JSON tool output (500 rows) deterministically elided before entering the model context.
2. Scoped recall via ``recall_tool_output`` using plain substring ``query`` (zero regex/ReDoS).
3. Strict host-owned ``(tenant_id, user_id, session_id)`` isolation blocking cross-tenant recall.
4. Closed-loop savings and ``too_aggressive`` calibration via ``store.stats()`` /
   ``store.aggressive_eliders()``.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any

from cairnkit import (
    Agent,
    AgentSpec,
    ModelResponse,
    ScriptedModel,
    SQLiteToolOutputStore,
    ToolCall,
    ToolContext,
    ToolOutputElider,
    ToolRegistry,
)

_RECALL_ID_RE = re.compile(r"recall_id=(el_[0-9a-f]+)")


def _sample_ledger(n: int = 500) -> list[dict[str, Any]]:
    return [
        {
            "row_id": f"LEDGER-{i:04d}",
            "date": f"2026-{(i % 12) + 1:02d}-{(i % 28) + 1:02d}",
            "account": f"ACCT-{(i % 25) + 1:03d}",
            "amount_cents": 10_000 + i * 37,
            "currency": "USD",
            "status": "settled" if i % 7 else "pending_review",
            "memo": f"Quarterly batch line #{i:04d}",
        }
        for i in range(1, n + 1)
    ]


async def run_demo() -> dict[str, Any]:
    rows = _sample_ledger(500)
    tools = ToolRegistry()

    @tools.tool(
        name="fetch_ledger",
        description="Return all quarterly ledger entries.",
        parameters={"type": "object", "properties": {"quarter": {"type": "string"}}},
    )
    def fetch_ledger(args: dict[str, Any], ctx: ToolContext) -> dict[str, Any]:
        return {"quarter": args["quarter"], "total": len(rows), "rows": rows}

    with SQLiteToolOutputStore(":memory:") as store:
        elider = ToolOutputElider(store, min_chars=1_000, max_preview_chars=1_200)
        spec = AgentSpec(
            name="ledger_helper",
            description="Answers exact questions about large ledgers.",
            persona="Be concise and verify exact row values via recall_tool_output when elided.",
            tools=["fetch_ledger"],
            max_iterations=5,
        )

        def responder(messages: list[dict[str, Any]], _tools: Any) -> ModelResponse:
            tool_msgs = [m for m in messages if m.get("role") == "tool"]
            if len(tool_msgs) == 0:
                return ModelResponse(
                    content=None,
                    tool_calls=[ToolCall("c1", "fetch_ledger", '{"quarter": "2026-Q4"}')],
                )
            if len(tool_msgs) == 1:
                match = _RECALL_ID_RE.search(tool_msgs[0]["content"])
                assert match is not None
                recall_id = match.group(1)
                args = json.dumps({"recall_id": recall_id, "query": "LEDGER-0420"})
                return ModelResponse(
                    content=None,
                    tool_calls=[ToolCall("c2", "recall_tool_output", args)],
                )
            recalled = json.loads(tool_msgs[1]["content"])
            assert "LEDGER-0420" in recalled["content"]
            return ModelResponse(
                content="LEDGER-0420 is 25540 cents USD with status pending_review."
            )

        owner_ctx = ToolContext(
            principal={"id": "analyst-1", "tenant_id": "acme"},
            scope={"session_id": "sess-demo"},
        )
        agent = Agent(
            spec, model=ScriptedModel(responder=responder), tools=tools, output_elider=elider
        )
        result = await agent.run("Check LEDGER-0420 for 2026-Q4.", owner_ctx)

        recall_id = result.tool_records[0].recall_id
        assert recall_id is not None

        # Cross-tenant recall is uniformly rejected without bumping recall_count.
        other_tenant = ToolContext(
            principal={"id": "analyst-1", "tenant_id": "other-corp"},
            scope={"session_id": "sess-demo"},
        )
        cross_tenant_blocked = store.recall(recall_id, other_tenant) is None

        # Demonstrate calibration flagging when an elider's recall rate exceeds 25% (>= 5 elisions).
        for i in range(5):
            rec = store.put(
                ctx=owner_ctx,
                tool_name="verbose_logs",
                elider_name="log",
                raw_text="INFO ok\n" * 400,
                elided_chars=300,
            )
            if i < 2:
                store.recall(rec.recall_id, owner_ctx)

        stats = store.stats(scope=owner_ctx, min_elisions=5, max_recall_rate=0.25)
        flagged = [b.key for b in store.aggressive_eliders(scope=owner_ctx)]
        owner_record = store.get(recall_id, owner_ctx)
        assert owner_record is not None

        return {
            "reply": result.text,
            "recall_id": recall_id,
            "raw_chars": len(result.tool_records[0].result),
            "elided_chars": len(
                [m for m in result.messages if m.get("role") == "tool"][0]["content"]
            ),
            "ledger_recall_count": owner_record.recall_count,
            "cross_tenant_blocked": cross_tenant_blocked,
            "saved_chars": stats.saved_chars,
            "saved_tokens": stats.saved_tokens,
            "flagged_eliders": flagged,
        }


async def main() -> None:
    s = await run_demo()
    print("== Recallable tool-output elision & calibration ==")
    print(f"Ledger raw -> elided : {s['raw_chars']:,} -> {s['elided_chars']:,} chars")
    print(f"Recall ID            : {s['recall_id']} (recall_count={s['ledger_recall_count']})")
    print(f"Cross-tenant blocked : {s['cross_tenant_blocked']}")
    print(f"Total saved          : {s['saved_chars']:,} chars (~{s['saved_tokens']:,} tokens)")
    print(f"Too-aggressive alert : {s['flagged_eliders']}")
    print(f"Agent reply          : {s['reply']}")


if __name__ == "__main__":
    asyncio.run(main())
