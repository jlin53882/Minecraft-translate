"""lm_batch_budget：token 估算、依預算取前綴、學習式預算（issue #108）。"""

from __future__ import annotations

import json

import pytest

from translation_tool.core import lm_batch_budget as bb
from translation_tool.core.lm_batch_budget import (
    BatchBudgetTracker,
    BudgetConfig,
    TokenEstimatorConfig,
    estimate_payload_tokens,
    estimate_prompt_tokens,
    estimate_text_tokens,
    get_tracker,
    profile_for_cache_type,
    select_batch_size,
)


def _items(n: int, text: str = "Hello world") -> list[dict]:
    return [{"path": f"p{i}", "text": text, "cache_type": "lang"} for i in range(n)]


# 明確指定預算（不跟著預設值走）：輸出 24K、輸入 60K、係數 1.5
CFG = BudgetConfig(max_output_token_budget=24_000, max_input_token_budget=60_000)


# ---------------------------------------------------------------------------
# 估算
# ---------------------------------------------------------------------------


def test_ascii_and_cjk_estimates():
    estimator = bb.DEFAULT_TOKEN_ESTIMATOR
    assert estimate_text_tokens("") == 0
    assert estimate_text_tokens("a" * 100) == pytest.approx(
        100 * estimator.item_ascii_tokens_per_char
    )
    assert estimate_text_tokens("中" * 10) == pytest.approx(
        10 * estimator.item_cjk_tokens_per_char
    )
    # 混合：逐字元累加
    assert estimate_text_tokens("ab中") == pytest.approx(
        2 * estimator.item_ascii_tokens_per_char + estimator.item_cjk_tokens_per_char
    )


def test_non_ascii_non_cjk_counts_between():
    assert estimate_text_tokens("é") == pytest.approx(
        bb.DEFAULT_TOKEN_ESTIMATOR.item_other_tokens_per_char
    )


def test_tiktoken_calibrated_estimator_counts_serialized_request_parts():
    estimator = TokenEstimatorConfig(algorithm="tiktoken_calibrated")
    prompt = "Translate this prompt to Traditional Chinese. " * 100
    payload = {"items": [{"id": "0", "value": "Pressure Chamber"}]}

    prompt_tokens = estimate_prompt_tokens(prompt, estimator=estimator)
    payload_tokens = estimate_payload_tokens(payload, estimator=estimator)

    assert prompt_tokens > 0
    assert payload_tokens > 0
    assert payload_tokens != estimate_text_tokens(
        json.dumps(payload, ensure_ascii=False), estimator=estimator
    )


def test_tiktoken_fit_uses_shared_payload_and_real_item_ids(monkeypatch):
    estimator = TokenEstimatorConfig(algorithm="tiktoken_calibrated")
    cfg = BudgetConfig(
        max_input_token_budget=25,
        max_output_token_budget=10**9,
        token_estimator=estimator,
    )
    seen_payloads = []

    monkeypatch.setattr(bb, "_uses_tiktoken", lambda _estimator: True)

    def fake_payload_estimate(payload, *, estimator=None):
        seen_payloads.append(payload)
        return float(len(payload["items"]) * 10)

    monkeypatch.setattr(bb, "estimate_payload_tokens", fake_payload_estimate)

    tracker = BatchBudgetTracker("lang")
    item_ids = ["real-a", "real-b", "real-c"]
    assert (
        tracker.fit(
            _items(3, "hello"),
            3,
            cfg,
            item_ids=item_ids,
        )
        == 2
    )
    assert [item["id"] for item in seen_payloads[-1]["items"]] == item_ids


def test_tiktoken_fit_limits_prefix_work_and_uses_logarithmic_probes(monkeypatch):
    estimator = TokenEstimatorConfig(algorithm="tiktoken_calibrated")
    cfg = BudgetConfig(
        max_input_token_budget=10**9,
        max_output_token_budget=10**9,
        token_estimator=estimator,
    )
    seen_payloads = []

    monkeypatch.setattr(bb, "_uses_tiktoken", lambda _estimator: True)

    def fake_payload_estimate(payload, *, estimator=None):
        seen_payloads.append(payload)
        return float(len(payload["items"]))

    monkeypatch.setattr(bb, "estimate_payload_tokens", fake_payload_estimate)

    items = _items(10_000, "hello")
    item_ids = [f"real-{index}" for index in range(len(items))]
    assert (
        BatchBudgetTracker("lang").fit(
            items,
            300,
            cfg,
            item_ids=item_ids,
        )
        == 300
    )

    # The cap is applied before payload construction and exponential probing
    # avoids the previous 1 + 2 + ... + 300 prefix-estimate work.
    assert max(len(payload["items"]) for payload in seen_payloads) == 300
    assert len(seen_payloads) <= 10
    assert all(
        payload["items"][-1]["id"] == item_ids[len(payload["items"]) - 1]
        for payload in seen_payloads
    )


def test_character_payload_estimate_includes_fixed_item_overhead():
    estimator = TokenEstimatorConfig()
    payload = {"items": [{"id": "0", "value": "hello"}]}

    raw = estimate_text_tokens(
        json.dumps(payload, ensure_ascii=False), estimator=estimator
    )

    assert estimate_payload_tokens(payload, estimator=estimator) == pytest.approx(
        raw + estimator.input_item_overhead_tokens
    )


def test_estimate_includes_json_wrapper_and_fixed_input():
    tracker = BatchBudgetTracker("lang")
    est = tracker.estimate(_items(4, "a " * 20), CFG, fixed_input_tokens=100)

    value = 4 * 40 * CFG.token_estimator.item_ascii_tokens_per_char
    assert est.count == 4
    assert est.value_tokens == pytest.approx(value)
    assert est.input_tokens == pytest.approx(
        100 + value + 4 * CFG.token_estimator.input_item_overhead_tokens
    )
    assert est.output_tokens == pytest.approx(
        value * 1.5 + 4 * CFG.token_estimator.output_item_overhead_tokens
    )


def test_fixed_prompt_tokens_are_input_only():
    tracker = BatchBudgetTracker("lang")
    items = _items(2, "a" * 40)

    without_prompt = tracker.estimate(items, CFG)
    with_prompt = tracker.estimate(items, CFG, fixed_input_tokens=250)

    assert with_prompt.input_tokens - without_prompt.input_tokens == pytest.approx(250)
    assert with_prompt.output_tokens == pytest.approx(without_prompt.output_tokens)


def test_profile_mapping():
    assert profile_for_cache_type("lang") == "lang"
    assert profile_for_cache_type("ftbquests") == "ftb"
    assert profile_for_cache_type("patchouli") == "patch"
    assert profile_for_cache_type("kubejs") == "kubejs"
    assert profile_for_cache_type("md") == "md"
    assert profile_for_cache_type(None) == "lang"
    assert profile_for_cache_type("whatever") == "lang"


# ---------------------------------------------------------------------------
# 切批：先到者為準、只取前綴
# ---------------------------------------------------------------------------


def test_fit_count_cap_wins_for_short_items():
    tracker = BatchBudgetTracker("lang")
    assert tracker.fit(_items(500), 300, CFG) == 300


def test_fit_output_budget_wins_for_long_items():
    tracker = BatchBudgetTracker("lang")
    # 每條 2000 ASCII 字元 = 500 value token → 輸出約 500*1.5+12 = 762
    n = tracker.fit(_items(200, "a" * 2000), 300, CFG)

    assert 25 <= n <= 35
    est = tracker.estimate(_items(n, "a" * 2000), CFG)
    assert est.output_tokens <= CFG.max_output_token_budget
    # 再多一條就會超過預算
    over = tracker.estimate(_items(n + 1, "a" * 2000), CFG)
    assert over.output_tokens > CFG.max_output_token_budget


def test_fit_input_budget_can_be_the_binding_constraint():
    tracker = BatchBudgetTracker("lang")
    cfg = BudgetConfig(max_input_token_budget=1000, max_output_token_budget=10**9)

    n = tracker.fit(_items(100, "a" * 400), 100, cfg)  # 每條輸入約 126

    assert n == 7  # 7*126 = 882 ≤ 1000 < 8*126


def test_fit_fixed_input_tokens_reduce_room():
    tracker = BatchBudgetTracker("lang")
    cfg = BudgetConfig(max_input_token_budget=1000, max_output_token_budget=10**9)

    with_prompt = tracker.fit(_items(100, "a" * 400), 100, cfg, fixed_input_tokens=500)
    without = tracker.fit(_items(100, "a" * 400), 100, cfg)

    assert with_prompt < without


def test_fit_always_takes_at_least_one_item_and_handles_empty():
    tracker = BatchBudgetTracker("lang")
    huge = _items(3, "中" * 100_000)  # 單一項目就遠超預算

    assert tracker.fit(huge, 300, CFG) == 1
    assert tracker.fit([], 300, CFG) == 0


def test_fit_takes_prefix_in_order():
    """切批只看前綴：中間有長項目時在它之前停下，不會跳過去拿後面的短項目。"""
    tracker = BatchBudgetTracker("lang")
    cfg = BudgetConfig(max_output_token_budget=300)
    items = _items(5, "a" * 40) + _items(1, "a" * 4000) + _items(5, "a" * 40)

    n = tracker.fit(items, 100, cfg)

    assert n == 5  # 第 6 條（長項目）放不下，不會跳過它


def test_planning_signature_tracks_only_budget_inputs_used_by_fit():
    tracker = BatchBudgetTracker("lang")
    enabled_signature = tracker.planning_signature(CFG)

    tracker.on_truncated("MAX_TOKENS")

    assert tracker.planning_signature(CFG) != enabled_signature
    disabled = BudgetConfig(enabled=False)
    disabled_signature = tracker.planning_signature(disabled)
    tracker.on_truncated("MAX_TOKENS")
    assert tracker.planning_signature(disabled) == disabled_signature


# ---------------------------------------------------------------------------
# 學習：撞牆減半、持續保存、緩慢回升
# ---------------------------------------------------------------------------


def test_truncation_halves_output_budget_and_shrinks_next_fit():
    tracker = BatchBudgetTracker("lang")
    items = _items(200, "a" * 2000)
    before = tracker.fit(items, 300, CFG)

    assert tracker.on_truncated("MAX_TOKENS") is True
    after = tracker.fit(items, 300, CFG)

    assert tracker.scale == pytest.approx(0.5)
    assert after < before
    assert after == pytest.approx(before / 2, abs=1.5)


def test_scale_never_goes_below_min_scale_in_effective_budget():
    tracker = BatchBudgetTracker("lang")
    cfg = BudgetConfig(min_scale=0.25)

    for _ in range(10):
        tracker.on_truncated("MAX_TOKENS")

    out_budget, _ = tracker.effective_budgets(cfg)
    assert out_budget == pytest.approx(cfg.max_output_token_budget * 0.25)


def test_stop_finish_reason_does_not_shrink_budget():
    """模型正常結束（STOP）卻產出壞 JSON：不是大小問題，不學習、交給項目數縮小。"""
    tracker = BatchBudgetTracker("lang")

    assert tracker.on_truncated("STOP") is False
    assert tracker.scale == 1.0


def test_unknown_finish_reason_is_treated_as_truncation():
    tracker = BatchBudgetTracker("lang")

    assert tracker.on_truncated(None) is True
    assert tracker.scale == pytest.approx(0.5)


def test_missing_items_only_learn_on_explicit_max_tokens():
    tracker = BatchBudgetTracker("lang")

    assert tracker.on_truncated("STOP", kind="missing") is False
    assert tracker.on_truncated(None, kind="missing") is False
    assert tracker.scale == 1.0
    assert tracker.on_truncated("MAX_TOKENS", kind="missing") is True
    assert tracker.scale == pytest.approx(0.5)


def test_budget_recovers_slowly_after_consecutive_successes():
    tracker = BatchBudgetTracker("lang")
    cfg = BudgetConfig(recover_after=3, recover_factor=2.0)
    tracker.on_truncated("MAX_TOKENS")
    tracker.on_truncated("MAX_TOKENS")  # scale 0.25

    def ok():
        tracker.on_success(cfg, value_tokens=100, item_count=10)

    ok()
    ok()
    assert tracker.scale == pytest.approx(0.25)  # 還沒連續 3 次成功
    ok()
    assert tracker.scale == pytest.approx(0.5)
    ok()
    ok()
    ok()
    assert tracker.scale == pytest.approx(1.0)
    for _ in range(10):  # 回升到頂就不再增加
        ok()
    assert tracker.scale == pytest.approx(1.0)


def test_truncation_resets_recovery_streak():
    tracker = BatchBudgetTracker("lang")
    cfg = BudgetConfig(recover_after=3, recover_factor=2.0)
    tracker.on_truncated("MAX_TOKENS")  # 0.5

    tracker.on_success(cfg, value_tokens=10, item_count=1)
    tracker.on_success(cfg, value_tokens=10, item_count=1)
    tracker.on_truncated("MAX_TOKENS")  # 0.25，連續成功歸零
    tracker.on_success(cfg, value_tokens=10, item_count=1)
    tracker.on_success(cfg, value_tokens=10, item_count=1)

    assert tracker.scale == pytest.approx(0.25)


def test_conservative_budget_does_not_keep_batches_small_forever():
    """預算過保守時不會讓批次無謂變小：連續成功後批次大小會回到原本。"""
    tracker = BatchBudgetTracker("lang")
    items = _items(300, "a" * 2000)
    baseline = tracker.fit(items, 300, CFG)
    tracker.on_truncated("MAX_TOKENS")
    shrunk = tracker.fit(items, 300, CFG)
    assert shrunk < baseline

    for _ in range(20):
        tracker.on_success(CFG, value_tokens=1000, item_count=shrunk)

    assert tracker.fit(items, 300, CFG) == baseline


def test_output_factor_calibrates_from_actual_usage():
    tracker = BatchBudgetTracker("lang")
    assert tracker.output_factor(CFG) == pytest.approx(1.5)

    # 100 條、value 1000 token；實際輸出 = 100*12 + 1000*3.0 → 觀測係數 3.0
    for _ in range(30):
        tracker.on_success(
            CFG, value_tokens=1000, item_count=100, actual_output_tokens=100 * 12 + 3000
        )

    assert tracker.output_factor(CFG) == pytest.approx(3.0, abs=0.05)
    # 係數變大 → 同樣的項目會被切成更小的批次
    fresh = BatchBudgetTracker("lang")
    items = _items(200, "a" * 2000)
    assert tracker.fit(items, 300, CFG) < fresh.fit(items, 300, CFG)


def test_calibration_is_clamped_and_ignores_missing_usage():
    tracker = BatchBudgetTracker("lang")
    tracker.on_success(CFG, value_tokens=1000, item_count=1, actual_output_tokens=None)
    assert tracker.output_factor(CFG) == pytest.approx(1.5)

    for _ in range(100):  # 荒謬的觀測值也不能讓係數失控
        tracker.on_success(
            CFG, value_tokens=10, item_count=1, actual_output_tokens=10**7
        )
    assert tracker.output_factor(CFG) <= bb.MAX_OUTPUT_FACTOR


# ---------------------------------------------------------------------------
# 登錄：依 profile 保存、跨呼叫保留
# ---------------------------------------------------------------------------


def test_registry_keeps_state_across_calls_and_isolates_profiles():
    get_tracker("lang").on_truncated("MAX_TOKENS")

    assert get_tracker("lang") is get_tracker("lang")
    assert get_tracker("lang").scale == pytest.approx(0.5)
    assert get_tracker("ftb").scale == 1.0


def test_select_batch_size_uses_learned_budget_across_calls():
    items = _items(200, "a" * 2000)
    first = select_batch_size(items, "lang", 300, {})
    get_tracker("lang").on_truncated("MAX_TOKENS")

    second = select_batch_size(items, "lang", 300, {})

    assert second < first


def test_select_batch_size_disabled_matches_old_count_only_behaviour():
    items = _items(500, "a" * 4000)

    assert select_batch_size(items, "lang", 300, {"token_budget_enabled": False}) == 300
    assert (
        select_batch_size(items, "lang", 1000, {"token_budget_enabled": False}) == 500
    )
    assert select_batch_size([], "lang", 300, {}) == 0


# ---------------------------------------------------------------------------
# 設定讀取
# ---------------------------------------------------------------------------


def test_budget_config_reads_values_and_falls_back_on_bad_ones():
    cfg = BudgetConfig.from_config(
        {
            "max_input_token_budget": "abc",  # 型別錯 → 預設
            "max_output_tokens": -5,  # 不合法 → 預設
            "output_token_factor": 99,  # 超出範圍 → 預設
            "budget_min_scale": 0.5,
            "budget_recover_after": 0,  # 不合法 → 預設
            "budget_recover_factor": 1.0,  # 必須 > 1 → 預設
            "token_budget_enabled": False,
        }
    )

    d = BudgetConfig()
    assert cfg.max_output_token_budget == d.max_output_token_budget
    assert cfg.max_input_token_budget == d.max_input_token_budget
    assert cfg.max_output_tokens == d.max_output_tokens
    assert cfg.output_token_factor == d.output_token_factor
    assert cfg.min_scale == 0.5
    assert cfg.recover_after == d.recover_after
    assert cfg.recover_factor == d.recover_factor
    assert cfg.enabled is False


def test_budget_config_defaults_when_missing():
    assert BudgetConfig.from_config(None) == BudgetConfig()
    assert BudgetConfig.from_config({}) == BudgetConfig()


def test_output_budget_follows_the_global_output_cap():
    cfg = BudgetConfig.from_config({"max_output_tokens": 128_000})

    assert cfg.max_output_token_budget == 128_000


def test_output_budget_uses_the_smallest_cap_of_enabled_models():
    cfg = BudgetConfig.from_config(
        {
            "max_output_tokens": 128_000,
            "models": {
                "small": {"enabled": True, "max_output_tokens": 8_000},
                "plain": {"enabled": True},
                "off": {"enabled": False, "max_output_tokens": 100},
            },
        }
    )

    assert cfg.max_output_token_budget == 8_000


def test_output_budget_ignores_gemini_model_caps_for_chatgpt():
    cfg = BudgetConfig.from_config(
        {
            "provider": "chatgpt",
            "max_output_tokens": 128_000,
            "models": {"small": {"enabled": True, "max_output_tokens": 8_000}},
        }
    )

    assert cfg.max_output_token_budget == 128_000


def test_output_budget_falls_back_when_no_cap_is_sent():
    d = BudgetConfig()

    assert BudgetConfig.from_config(
        {"max_output_tokens": 0}
    ).max_output_token_budget == (d.max_output_token_budget)
    assert BudgetConfig.from_config({}).max_output_token_budget == (
        d.max_output_token_budget
    )


def test_output_budget_falls_back_when_every_enabled_model_disables_the_cap():
    d = BudgetConfig()
    cfg = BudgetConfig.from_config(
        {
            "max_output_tokens": 1024,
            "models": {
                "a": {"enabled": True, "max_output_tokens": 0},
                "b": {"enabled": True, "max_output_tokens": 0},
            },
        }
    )

    assert cfg.max_output_token_budget == d.max_output_token_budget


def test_output_budget_ignores_models_that_disable_the_cap_when_others_have_one():
    cfg = BudgetConfig.from_config(
        {
            "max_output_tokens": 1024,
            "models": {
                "off": {"enabled": True, "max_output_tokens": 0},
                "on": {"enabled": True, "max_output_tokens": 4096},
            },
        }
    )

    assert cfg.max_output_token_budget == 4096


def test_legacy_output_budget_still_caps_the_batch_budget():
    # 舊設定檔刻意把預算設得比上限小：升級後單批大小維持不變。
    cfg = BudgetConfig.from_config(
        {"max_output_tokens": 65_536, "max_output_token_budget": 24_000}
    )

    assert cfg.max_output_token_budget == 24_000


def test_legacy_output_budget_never_exceeds_the_output_cap():
    cfg = BudgetConfig.from_config(
        {"max_output_tokens": 8_000, "max_output_token_budget": 65_536}
    )

    assert cfg.max_output_token_budget == 8_000


@pytest.mark.parametrize("legacy", [0, -1, True, "24000", None])
def test_invalid_legacy_output_budget_is_ignored(legacy):
    cfg = BudgetConfig.from_config(
        {"max_output_tokens": 32_000, "max_output_token_budget": legacy}
    )

    assert cfg.max_output_token_budget == 32_000
