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

    def snapshot(self, max_tokens: int | None = None) -> list[dict[str, str]]:
        """目前歷史的複本；``max_tokens`` 只取最近的部分，不影響 session 保留的內容。"""
        turns = self.history if max_tokens is None else self._recent(max_tokens)
        return [dict(turn) for turn in turns]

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
        self.history = self._recent(self.max_history_tokens)

    def _recent(self, max_tokens: int) -> list[dict[str, str]]:
        """從最舊的一問一答開始捨去，直到不超過上限；至少留最近一組。"""
        turns = self.history
        while len(turns) > 2 and self._token_count(turns) > max_tokens:
            turns = turns[2:]
        return turns

    def _token_count(self, turns: list[dict[str, str]] | None = None) -> float:
        return estimate_conversation_history_tokens(
            self.history if turns is None else turns, estimator=self.estimator
        )


__all__ = [
    "CONVERSATION_TURN_OVERHEAD_TOKENS",
    "TranslationSessionState",
    "estimate_conversation_history_tokens",
]
