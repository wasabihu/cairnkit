# Adapted from hermes-agent v1.0.2 (750c82d): agent/tool_guardrails.py
# (is_rate_limited originally from v0.23.0 agent/tool_result_classification.py).
# Copyright (c) 2025 Nous Research. MIT License. Condensed to the per-turn loop detectors.
"""Per-turn tool loop detection. Side-effect free: returns decisions, the loop acts on them."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass
from typing import Any, Literal

Action = Literal["allow", "warn", "block", "halt"]


@dataclass(frozen=True)
class GuardrailConfig:
    exact_failure_warn_after: int = 2
    exact_failure_block_after: int = 3
    same_tool_failure_halt_after: int = 5
    identical_result_halt_after: int = 3
    mutating_replay_warn_after: int = 2


@dataclass(frozen=True)
class Decision:
    action: Action = "allow"
    code: str = "allow"
    message: str = ""

    @property
    def allows_execution(self) -> bool:
        return self.action in ("allow", "warn")


_RATE_LIMIT = re.compile(r"rate[\s_-]?limit|too many requests|\b429\b", re.IGNORECASE)
_RETRY_AFTER_KEYS = ("retry_after", "retryAfter", "retry_after_seconds", "retry_after_ms")


def is_rate_limited(result: str) -> bool:
    """True when a FAILED result says the backend throttled the call: a ``retry_after`` field,
    a 429 status, or rate-limit wording in its error. Only meaningful for failed results."""
    try:
        data = json.loads(result.strip())
    except ValueError:
        return bool(_RATE_LIMIT.search(result[:500]))
    if not isinstance(data, dict):
        return False
    if any(data.get(k) for k in _RETRY_AFTER_KEYS) or 429 in (
        data.get("status"),
        data.get("status_code"),
        data.get("code"),
    ):
        return True
    error = data.get("error")
    text = error.get("message") or error.get("code") if isinstance(error, dict) else error
    return isinstance(text, str) and bool(_RATE_LIMIT.search(text))


_IDENTIFIER_KEYS = frozenset(
    {
        "id",
        "ids",
        "uuid",
        "guid",
        "url",
        "uri",
        "href",
        "link",
        "etag",
        "timestamp",
        "created",
        "updated",
    }
)
_IDENTIFIER_KEY_SUFFIXES = ("_id", "_ids", "_url", "_uri", "_at", "_ts", "Id", "Ids", "Url", "At")
_READ_ONLY_ACTIONS = frozenset(
    {
        "list",
        "status",
        "get",
        "show",
        "read",
        "view",
        "search",
        "poll",
        "wait",
        "log",
        "logs",
        "info",
        "describe",
    }
)


def _is_identifier_key(key: Any) -> bool:
    return isinstance(key, str) and (
        key.lower() in _IDENTIFIER_KEYS or key.endswith(_IDENTIFIER_KEY_SUFFIXES)
    )


def _without_identifiers(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: _without_identifiers(v) for k, v in value.items() if not _is_identifier_key(k)}
    if isinstance(value, list):
        return [_without_identifiers(v) for v in value]
    return value


def _replay_result_hash(result: str) -> str:
    """Fingerprint a tool result while stripping volatile identifier/timestamp fields."""
    try:
        parsed = json.loads(result)
    except (ValueError, TypeError):
        return hashlib.sha256(result.encode()).hexdigest()
    if not isinstance(parsed, (dict, list)):
        return hashlib.sha256(result.encode()).hexdigest()
    canonical = json.dumps(
        _without_identifiers(parsed),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def signature(tool_name: str, arguments: dict[str, Any]) -> str:
    canonical = json.dumps(
        arguments, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str
    )
    return f"{tool_name}:{hashlib.sha256(canonical.encode()).hexdigest()[:16]}"


class GuardrailController:
    def __init__(self, config: GuardrailConfig | None = None):
        self.config = config or GuardrailConfig()
        self._exact_failures: Counter[str] = Counter()
        self._tool_failures: Counter[str] = Counter()
        self._last: tuple[str, str] | None = None
        self._identical_streak = 0
        self._replay_last: tuple[str, str] | None = None
        self._replay_streak = 0

    def before_call(self, tool_name: str, arguments: dict[str, Any]) -> Decision:
        count = self._exact_failures[signature(tool_name, arguments)]
        if count >= self.config.exact_failure_block_after:
            return Decision(
                "block",
                "repeated_exact_failure_block",
                f"Blocked {tool_name}: the same call failed {count} times with identical "
                "arguments. Stop retrying it unchanged; change strategy or explain the blocker.",
            )
        return Decision()

    def after_call(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        result: str,
        failed: bool,
        *,
        access: str = "read",
    ) -> Decision:
        sig = signature(tool_name, arguments)
        if failed:
            self._last = None
            self._identical_streak = 0
            self._replay_last = None
            self._replay_streak = 0
            # A throttled call retried after its cooldown is the right move, not a replay: keep
            # it out of the identical-arguments streak. It still counts per tool, so a dead
            # endpoint is bounded by the halt below.
            throttled = is_rate_limited(result)
            if not throttled:
                self._exact_failures[sig] += 1
            self._tool_failures[tool_name] += 1
            if self._tool_failures[tool_name] >= self.config.same_tool_failure_halt_after:
                return Decision(
                    "halt",
                    "same_tool_failure_halt",
                    f"Stopped {tool_name}: it failed {self._tool_failures[tool_name]} times this "
                    "turn. Choose a different approach.",
                )
            if not throttled and self._exact_failures[sig] >= self.config.exact_failure_warn_after:
                return Decision(
                    "warn",
                    "repeated_exact_failure_warning",
                    f"{tool_name} has failed {self._exact_failures[sig]} times with identical "
                    "arguments. Inspect the error and change strategy.",
                )
            return Decision()
        raw_current = (sig, hashlib.sha256(result.encode()).hexdigest())
        self._identical_streak = self._identical_streak + 1 if raw_current == self._last else 1
        self._last = raw_current
        if self._identical_streak >= self.config.identical_result_halt_after:
            return Decision(
                "halt",
                "identical_call_streak_halt",
                f"Stopped {tool_name}: the same call returned the same result "
                f"{self._identical_streak} times in a row. Use the result already provided.",
            )
        action_val = arguments.get("action") if isinstance(arguments, dict) else None
        is_mutating = access in ("propose", "write") and not (
            isinstance(action_val, str) and action_val.strip().lower() in _READ_ONLY_ACTIONS
        )
        if is_mutating:
            replay_current = (sig, _replay_result_hash(result))
            self._replay_streak = (
                self._replay_streak + 1 if replay_current == self._replay_last else 1
            )
            self._replay_last = replay_current
            if self._replay_streak >= self.config.mutating_replay_warn_after:
                return Decision(
                    "warn",
                    "repeated_successful_replay_warning",
                    f"{tool_name} has succeeded {self._replay_streak} times in a row with "
                    "identical arguments (apart from fresh IDs or timestamps). The action is "
                    "already done; move on instead of duplicating its effect.",
                )
        else:
            self._replay_last = None
            self._replay_streak = 0
        return Decision()
