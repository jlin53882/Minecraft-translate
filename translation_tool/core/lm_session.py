"""跨批次、跨種類的同模組 LLM session 狀態。"""

from __future__ import annotations

from dataclasses import dataclass, field

from translation_tool.core.lm_batch_budget import (
    TokenEstimatorConfig,
    estimate_prompt_tokens,
)

DEFAULT_SESSION_HISTORY_TOKEN_LIMIT = 32_000
CONVERSATION_TURN_OVERHEAD_TOKENS = 4


def estimate_conversation_history_tokens(
    history: list[dict[str, str]],
    *,
    estimator: TokenEstimatorConfig | None = None,
) -> float:
    """Count history with the same prompt model used by batch budgeting."""
    return sum(
        estimate_prompt_tokens(
            turn.get("text", ""),
            estimator=estimator,
            include_request_bias=False,
        )
        + CONVERSATION_TURN_OVERHEAD_TOKENS
        for turn in history
    )


def request_history(
    turns: list[dict[str, str]],
    max_tokens: int | None,
    *,
    estimator: TokenEstimatorConfig | None = None,
) -> list[dict[str, str]]:
    """一次請求要附上的歷史：從最舊的一問一答開始捨去，直到不超過上限；可能一組都不附。

    ``max_tokens`` 為 None 表示不限制。
    """
    if max_tokens is None:
        return turns
    while (
        turns
        and estimate_conversation_history_tokens(turns, estimator=estimator)
        > max_tokens
    ):
        turns = turns[2:]
    return turns


@dataclass
class TranslationSessionState:
    """Keep one logical conversation per translation operation and module.

    Provider calls remain ordinary stateless HTTP requests; the history is the
    explicit session contract passed to Gemini/Responses. Older turns are rolled
    off before the provider context is exhausted, while the current module and
    its kind-specific payloads remain isolated from other modules.
    """

    key: str
    max_history_tokens: int = DEFAULT_SESSION_HISTORY_TOKEN_LIMIT
    estimator: TokenEstimatorConfig = field(default_factory=TokenEstimatorConfig)
    history: list[dict[str, str]] = field(default_factory=list)
    generation: int = 0

    def snapshot(self) -> list[dict[str, str]]:
        return [dict(turn) for turn in self.history]

    def replace(self, history: list[dict[str, str]]) -> None:
        self.history = [
            {"role": str(turn["role"]), "text": str(turn["text"])}
            for turn in history
            if isinstance(turn, dict)
            and turn.get("role") in {"user", "model"}
            and isinstance(turn.get("text"), str)
        ]
        self._trim()
        self.generation += 1

    def _trim(self) -> None:
        while len(self.history) > 2 and self._token_count() > self.max_history_tokens:
            del self.history[:2]

    def _token_count(self) -> float:
        return estimate_conversation_history_tokens(
            self.history, estimator=self.estimator
        )


__all__ = [
    "CONVERSATION_TURN_OVERHEAD_TOKENS",
    "TranslationSessionState",
    "estimate_conversation_history_tokens",
    "request_history",
]
