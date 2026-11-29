# Adapted from hermes-agent v0.23.0 (2bd378e): tools/memory_tool.py, tools/memory_tool_store.py
# Copyright (c) 2025 Nous Research. MIT License.
"""Bounded memory snapshots and write screening.

Storage is the host application's job (a database, per user, per record...). This
module keeps Hermes' two rules that make memory safe to put in a prompt:

* the snapshot is bounded in characters (model independent) and frozen when the
  conversation starts, so mid-conversation writes never rebuild the system prompt;
* anything written into memory is screened for injection first.

``make_memory_tool`` gives a model Hermes' add / patch / remove editing over any
host :class:`MemoryStore`; the store decides whether changes apply now or wait for
a person to approve them.
"""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Collection
from dataclasses import dataclass
from typing import Any, Protocol

from cairnkit.memory_governance import is_confirmed_for_injection
from cairnkit.memory_ops import MemoryPlan, MemoryPlanError, plan_operations, total_chars
from cairnkit.security import first_threat_message, scan_for_threats
from cairnkit.tools import Handler, ToolContext, ToolError, ToolSpec, tool_error, tool_result

DEFAULT_SNAPSHOT_CHARS = 2200  # Hermes' default MEMORY.md budget


@dataclass(frozen=True)
class MemoryItem:
    id: str
    text: str
    label: str = ""  # e.g. "preference", shown in brackets
    source_kind: str = ""  # optional: "user_stated", "observed", "inferred"
    source_id: str = ""  # optional provenance anchor in host storage
    attested_by: str = ""  # optional reviewer/user ID attesting an inferred entry


def render_snapshot(
    items: list[MemoryItem],
    *,
    title: str = "Memory",
    max_chars: int = DEFAULT_SNAPSHOT_CHARS,
    max_items: int | None = None,
    exclude_source_kinds: Collection[str] = (),
    include_source_kind: bool = False,
    require_confirmed: bool = False,
) -> tuple[str, list[str]]:
    """Render fitting items in priority order, skipping oversized or duplicate IDs.

    Returns the text and the ids that made it in, so callers can verify citations.
    Items flagged by the context-scope threat scan, listed in ``exclude_source_kinds``,
    or unconfirmed when ``require_confirmed=True`` are left out rather than injected.
    """
    excluded = {s.strip() for s in exclude_source_kinds if s and s.strip()}
    lines: list[str] = []
    included: list[str] = []
    used = len(title) + 2
    for item in items:
        if max_items is not None and len(included) >= max_items:
            break
        if item.id in included:
            continue
        if excluded and item.source_kind.strip() in excluded:
            continue
        if (
            require_confirmed
            and item.source_kind.strip()
            and not is_confirmed_for_injection(item.source_kind, attested_by=item.attested_by)
        ):
            continue
        if scan_for_threats(item.text, scope="context"):
            continue
        tags = [t for t in (item.label, item.source_kind if include_source_kind else "") if t]
        label = f"[{' | '.join(tags)}] " if tags else ""
        line = f"- ({item.id}) {label}{item.text}"
        if used + len(line) + 1 > max_chars:
            continue
        lines.append(line)
        included.append(item.id)
        used += len(line) + 1
    if not lines:
        empty = f"{title}:\n- (nothing recorded)"
        return empty if len(empty) <= max_chars else "", []
    return f"{title}:\n" + "\n".join(lines), included


def screen_memory_write(text: str) -> str | None:
    """None when safe to store, else a message explaining why it was refused."""
    return first_threat_message(text, scope="strict")


# ── Memory tool ─────────────────────────────────────────────────────────────


class MemoryStore(Protocol):
    """Host-side storage (sync or async). ``save`` decides whether changes apply now or wait
    for approval."""

    def load(self, target: str, ctx: ToolContext) -> list[str] | Awaitable[list[str]]: ...

    def limit(self, target: str) -> int | Awaitable[int]: ...

    def save(self, target: str, plan: MemoryPlan, ctx: ToolContext) -> str | Awaitable[str]:
        """Persist (or stage) ``plan.changes``; return a short message for the model.
        Raise :class:`cairnkit.tools.ToolError` to refuse."""
        ...


_MEMORY_DESCRIPTION = (
    "Save durable facts to memory. Make ALL your changes to one target in ONE call via an "
    "'operations' array (each item: {action, content?, old_text?}); the batch applies "
    "atomically and the size limit is checked on the final result, so one call can remove or "
    "shorten stale entries AND add new ones. 'patch' replaces the old_text span inside one "
    "entry; 'remove' deletes the whole entry that contains old_text. Copy old_text verbatim "
    "from an existing entry. Only save facts that will matter later; skip trivia."
)


_MISSING_OPERATIONS = (
    "Missing required parameter: 'operations', a list of {action: add/patch/remove, content?, "
    "old_text?} changes; a single change is a one-item list."
)


async def _resolve(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _has_async_method(obj: object, names: tuple[str, ...]) -> bool:
    return any(inspect.iscoroutinefunction(getattr(obj, m, None)) for m in names)


def _parse_memory_args(
    args: dict[str, Any], targets: dict[str, str]
) -> tuple[str, list[dict[str, Any]]] | str:
    target = args.get("target") or (next(iter(targets)) if len(targets) == 1 else None)
    if target not in targets:
        raise ToolError(f"target must be one of {', '.join(targets)}")
    operations = args.get("operations")
    if not operations:
        # Only operations[] is advertised, but models drift and older transcripts replay the
        # single-change shape (and the new_text alias), so it is still accepted.
        if not args.get("action"):
            return tool_error(_MISSING_OPERATIONS, failure_class="invalid_args")
        legacy = ("action", "content", "old_text", "new_text")
        operations = [{k: args[k] for k in legacy if k in args}]
    if not isinstance(operations, list) or not all(isinstance(o, dict) for o in operations):
        raise ToolError("operations must be a list of {action, content?, old_text?} objects")
    return target, operations


def _plan_or_early_result(
    entries: list[str], operations: list[dict[str, Any]], limit: int
) -> MemoryPlan | str:
    try:
        plan = plan_operations(entries, operations, limit)
    except MemoryPlanError as exc:
        return tool_error(exc.message, failure_class=exc.failure_class, **exc.extra)
    if not plan.changes:
        return tool_result(message=" ".join(plan.messages), usage=f"{total_chars(entries)}/{limit}")
    return plan


def _saved_result(message: str, plan: MemoryPlan, limit: int) -> str:
    return tool_result(
        message=message,
        changes=len(plan.changes),
        usage=f"{total_chars(plan.entries):,}/{limit:,}",
    )


async def _finish_memory_async(
    store: MemoryStore,
    target: str,
    operations: list[dict[str, Any]],
    entries_or_awaitable: Any,
    limit_or_awaitable: Any,
    ctx: ToolContext,
) -> str:
    entries = await _resolve(entries_or_awaitable)
    limit = await _resolve(limit_or_awaitable)
    planned = _plan_or_early_result(entries, operations, limit)
    if isinstance(planned, str):
        return planned
    message = await _resolve(store.save(target, planned, ctx))
    return _saved_result(message, planned, limit)


async def _finish_save_async(
    message_awaitable: Awaitable[str], plan: MemoryPlan, limit: int
) -> str:
    message = await message_awaitable
    return _saved_result(message, plan, limit)


def make_memory_tool(
    store: MemoryStore,
    targets: dict[str, str],
    *,
    name: str = "memory",
    description: str = _MEMORY_DESCRIPTION,
    roles: set[str] | None = None,
) -> ToolSpec:
    """Build the memory tool. ``targets`` maps target name -> what it holds."""
    target_help = "; ".join(f"'{k}' = {v}" for k, v in targets.items())

    async def async_handler(args: dict[str, Any], ctx: ToolContext) -> str:
        parsed = _parse_memory_args(args, targets)
        if isinstance(parsed, str):
            return parsed
        target, operations = parsed
        return await _finish_memory_async(
            store, target, operations, store.load(target, ctx), store.limit(target), ctx
        )

    def sync_handler(args: dict[str, Any], ctx: ToolContext) -> str | Awaitable[str]:
        parsed = _parse_memory_args(args, targets)
        if isinstance(parsed, str):
            return parsed
        target, operations = parsed
        entries = store.load(target, ctx)
        limit = store.limit(target)
        if inspect.isawaitable(entries) or inspect.isawaitable(limit):
            return _finish_memory_async(store, target, operations, entries, limit, ctx)
        assert isinstance(entries, list) and isinstance(limit, int)
        planned = _plan_or_early_result(entries, operations, limit)
        if isinstance(planned, str):
            return planned
        message = store.save(target, planned, ctx)
        if inspect.isawaitable(message):
            return _finish_save_async(message, planned, limit)
        return _saved_result(message, planned, limit)

    chosen: Handler = (
        async_handler if _has_async_method(store, ("load", "limit", "save")) else sync_handler
    )

    return ToolSpec(
        name=name,
        description=f"{description} Targets: {target_help}.",
        access="propose",
        roles=frozenset(roles) if roles else None,
        handler=chosen,
        parameters={
            "type": "object",
            "properties": {
                "target": {"type": "string", "enum": list(targets)},
                "operations": {
                    "type": "array",
                    "description": (
                        "Changes applied atomically in one call against the final size limit; "
                        "a single change is a one-item list."
                    ),
                    "items": {
                        "type": "object",
                        "properties": {
                            "action": {"type": "string", "enum": ["add", "patch", "remove"]},
                            "content": {
                                "type": "string",
                                "description": (
                                    "Required for 'add' and 'patch'. For 'add', the new entry. "
                                    "For 'patch', the text that replaces old_text; the rest of "
                                    "the entry is kept."
                                ),
                            },
                            "old_text": {
                                "type": "string",
                                "description": (
                                    "Required for 'patch' and 'remove': text from one entry. "
                                    "'patch' replaces exactly this span (it must occur once in "
                                    "the entry); 'remove' deletes the whole entry. Omit for 'add'."
                                ),
                            },
                        },
                        "required": ["action"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["target", "operations"] if len(targets) > 1 else ["operations"],
        },
    )
