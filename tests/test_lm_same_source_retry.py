"""可選同來源一次確認流程的回歸測試。"""

from __future__ import annotations

import json
import threading
from copy import deepcopy

import pytest
import requests

from translation_tool.core import lm_translator_main as main
from translation_tool.core.lm_batch_budget import get_tracker
from translation_tool.core.lm_format_policy import (
    LANG_KEY_CONTEXT_PROMPT,
    LANG_SEMANTIC_FORMAT_POLICY_PROMPT,
)
from translation_tool.core.lm_key_health import (
    get_key_health_registry,
    get_model_quota_registry,
)
from translation_tool.utils.cancellation import TaskCancelled, cancel_scope


def _http_error(status):
    response = requests.Response()
    response.status_code = status
    return requests.HTTPError(str(status), response=response)


@pytest.fixture
def configure_batch(monkeypatch):
    def configure(*, retry=True):
        # 共用模型時鐘是跨任務的；每個測試先清空，避免前一測試的等待狀態污染本測試。
        get_model_quota_registry().clear()
        config = {
            "lm_translator": {
                "models": {"same-source-test-model": {"enabled": True}},
                "temperature": 0.25,
                "retry_same_as_source": retry,
                "token_budget_enabled": False,
                "max_output_tokens": 2048,
                "initial_batch_size_patchouli": 100,
                "initial_batch_size_lang": 100,
                "initial_batch_size_ftb": 100,
                "initial_batch_size_kubejs": 100,
                "initial_batch_size_md": 100,
                "batch_shrink_factor": 0.75,
                "min_batch_size": 1,
                "lang_system_prompt": "LANG PROFILE PROMPT",
                "patchouli_system_prompt": "PATCHOULI PROFILE PROMPT",
            }
        }
        monkeypatch.setattr(main, "load_config", lambda: config)
        monkeypatch.setattr(
            "translation_tool.core.lm_config_rules._get_all_keys",
            lambda: ["test-key"],
        )
        monkeypatch.setattr(main, "interruptible_sleep", lambda _seconds: None)
        return config

    return configure


def _reply(call, by_value):
    return json.dumps(
        {
            "items": [
                {
                    "id": item["id"],
                    "value": by_value.get(item["value"], item["value"]),
                }
                for item in call["payload"]["items"]
            ]
        },
        ensure_ascii=False,
    )


def _lang_cache_key(item):
    """快取鍵由 CacheRule 產生（含模組身分，v3 結構化鍵）。"""
    from translation_tool.core.lm_translator_shared_cache import CacheRule

    return CacheRule("path").make_key(
        {"path": item["path"], "_mod_id": item["_mod_id"]}
    )


def _item(text, index, **extra):
    return {
        "path": f"sample.key.{index}",
        "text": text,
        "source_text": text,
        "cache_type": "lang",
        "_entry_id": index + 100,
        "_kind": "lang",
        "_mod_id": "samplemod",
        "file": "samplemod/lang/en_us.json",
        **extra,
    }


def _run_with_api(monkeypatch, items, replies):
    calls = []

    def call_api(**kwargs):
        calls.append(kwargs)
        response = replies[len(calls) - 1]
        if isinstance(response, BaseException):
            raise response
        return response(kwargs) if callable(response) else response

    monkeypatch.setattr(main, "call_gemini_requests", call_api)
    result, status = main.translate_batch_smart(items, len(items))
    return result, status, calls


def test_setting_off_keeps_one_request_and_accepts_same_text(
    monkeypatch, configure_batch
):
    configure_batch(retry=False)
    item = _item("Minecraft", 0)

    result, status, calls = _run_with_api(
        monkeypatch, [item], [lambda call: _reply(call, {})]
    )

    assert status == "AUTO"
    assert len(calls) == 1
    assert result == [{**item, "text": "Minecraft"}]
    assert "_untranslated" not in result[0]


def test_cancel_before_provider_request_does_not_send_api_call(
    monkeypatch, configure_batch
):
    configure_batch(retry=False)
    calls = []
    monkeypatch.setattr(
        main, "call_gemini_requests", lambda **kwargs: calls.append(kwargs)
    )

    with cancel_scope(lambda: True), pytest.raises(TaskCancelled):
        main.translate_batch_smart([_item("Pressure Chamber", 0)], 1)

    assert calls == []


def test_cancel_during_provider_request_discards_successful_response(
    monkeypatch, configure_batch
):
    configure_batch(retry=False)
    cancel = threading.Event()
    calls = []

    def complete_then_cancel(**kwargs):
        calls.append(kwargs)
        response = _reply(kwargs, {kwargs["payload"]["items"][0]["value"]: "壓力室"})
        cancel.set()
        return response

    monkeypatch.setattr(main, "call_gemini_requests", complete_then_cancel)

    with cancel_scope(cancel.is_set), pytest.raises(TaskCancelled):
        main.translate_batch_smart([_item("Pressure Chamber", 0)], 1)

    assert len(calls) == 1


def test_same_as_source_is_reconfirmed_and_second_translation_is_used(
    monkeypatch, configure_batch
):
    configure_batch()
    item = _item("Pressure Chamber", 0)
    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [
            lambda call: _reply(call, {}),
            lambda call: _reply(call, {"Pressure Chamber": "壓力室"}),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    assert [entry["value"] for entry in calls[1]["payload"]["items"]] == [
        "Pressure Chamber"
    ]
    assert calls[1]["model_name"] == calls[0]["model_name"]
    assert calls[1]["api_key"] == calls[0]["api_key"]
    assert calls[1]["temperature"] == calls[0]["temperature"]
    retry_prompt = calls[1]["system_prompt"]
    assert retry_prompt.startswith("LANG PROFILE PROMPT")
    assert "retry_reasons" in retry_prompt and "format_issues" in retry_prompt
    assert "主體、動作、對象、條件、否定、數量、單位、時間、比較與因果" in retry_prompt
    assert calls[1]["payload"]["items"][0]["retry_reasons"]
    assert result == [{**item, "text": "壓力室"}]


def test_provider_and_reasoning_snapshot_are_used_for_normal_and_same_source_calls(
    monkeypatch, configure_batch
):
    active_config = configure_batch()
    lm_config = active_config["lm_translator"]
    lm_config.update(
        {
            "provider": "chatgpt",
            "chatgpt_model": "gpt-5-codex",
            "chatgpt_model_profile_id": "profile-a",
            "chatgpt_model_settings": {"gpt-5-codex": {"reasoning_effort": "high"}},
        }
    )
    monkeypatch.setattr(main, "load_config", lambda: deepcopy(active_config))
    monkeypatch.setattr(main, "get_translation_provider", lambda: "chatgpt")
    monkeypatch.setattr(main, "validate_translation_credentials", lambda: None)
    active_profile = {"id": "profile-a"}
    monkeypatch.setattr(
        main,
        "chatgpt_account_status",
        lambda: {"active_profile_id": active_profile["id"]},
    )
    calls = []

    def call_api(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            # Simulate settings being saved while the already-started batch runs.
            active_config["lm_translator"]["provider"] = "gemini"
            active_profile["id"] = "profile-b"
            return _reply(kwargs, {})
        return _reply(kwargs, {"Pressure Chamber": "壓力室"})

    monkeypatch.setattr(main, "call_gemini_requests", call_api)
    item = _item("Pressure Chamber", 0)

    result, status = main.translate_batch_smart([item], 1)

    assert status == "AUTO"
    assert result == [{**item, "text": "壓力室"}]
    assert len(calls) == 2
    assert [call["provider"] for call in calls] == ["chatgpt", "chatgpt"]
    assert [call["lm_config"]["provider"] for call in calls] == [
        "chatgpt",
        "chatgpt",
    ]
    assert [call["reasoning_effort"] for call in calls] == ["high", "high"]
    assert [call["profile_id"] for call in calls] == ["profile-a", "profile-a"]


def test_still_same_after_retry_is_normal_final_result_with_no_third_request(
    monkeypatch, configure_batch
):
    configure_batch()
    item = _item("Minecraft", 0)

    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [lambda call: _reply(call, {}), lambda call: _reply(call, {})],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    assert result == [{**item, "text": "Minecraft"}]
    assert "_untranslated" not in result[0]


def test_mixed_batch_retries_candidates_only_and_restores_order_and_metadata(
    monkeypatch, configure_batch
):
    configure_batch()
    items = [_item("Alpha", 0), _item("Beta", 1), _item("Gamma", 2), _item("Delta", 3)]

    result, status, calls = _run_with_api(
        monkeypatch,
        items,
        [
            lambda call: _reply(call, {"Alpha": "阿爾法", "Gamma": "伽瑪"}),
            lambda call: _reply(call, {"Beta": "貝塔", "Delta": "德爾塔"}),
        ],
    )

    assert status == "AUTO"
    assert [entry["value"] for entry in calls[1]["payload"]["items"]] == [
        "Beta",
        "Delta",
    ]
    assert [entry["id"] for entry in calls[1]["payload"]["items"]] == ["1", "3"]
    assert [entry["text"] for entry in result] == ["阿爾法", "貝塔", "伽瑪", "德爾塔"]
    for original, translated in zip(items, result, strict=True):
        for field in ("_entry_id", "_kind", "_mod_id", "file", "path", "source_text"):
            assert translated[field] == original[field]


@pytest.mark.parametrize(
    ("cache_type", "expected_prompt"),
    [
        ("lang", "LANG PROFILE PROMPT"),
        ("patchouli", "PATCHOULI PROFILE PROMPT"),
        ("ftbquests", "PATCHOULI PROFILE PROMPT"),
        ("kubejs", "LANG PROFILE PROMPT"),
        ("md", "PATCHOULI PROFILE PROMPT"),
    ],
)
def test_all_batch_profiles_use_their_existing_prompt_route(
    monkeypatch, configure_batch, cache_type, expected_prompt
):
    configure_batch()
    item = {**_item("Minecraft", 0), "cache_type": cache_type}
    _result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [lambda call: _reply(call, {}), lambda call: _reply(call, {})],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    assert calls[0]["system_prompt"].startswith(expected_prompt + "\n")
    assert "【格式契約（程式驗證的硬性規則）】" in calls[0]["system_prompt"]
    assert calls[1]["system_prompt"].startswith(expected_prompt)


def test_candidate_filter_keeps_short_and_uppercase_words_but_skips_symbols(
    monkeypatch, configure_batch
):
    configure_batch()
    values = [
        "123",
        "---",
        "§",
        "%%",
        "RF",
        "FE",
        "JEI",
        "API",
        "Ore",
        "Axe",
        "Log",
        "Create",
        "Minecraft",
    ]
    items = [_item(value, index) for index, value in enumerate(values)]
    items.append(_item("Marked fallback", len(items), _untranslated=True))
    result, status, calls = _run_with_api(
        monkeypatch,
        items,
        [lambda call: _reply(call, {}), lambda call: _reply(call, {})],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    assert [entry["value"] for entry in calls[1]["payload"]["items"]] == values[4:]
    assert calls[1]["payload"]["items"][-1]["value"] == "Minecraft"
    assert len(result) == len(items)


def test_retry_rate_limit_falls_back_to_first_valid_result(
    monkeypatch, configure_batch
):
    configure_batch()
    item = _item("Minecraft", 0)
    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [lambda call: _reply(call, {}), _http_error(429)],
    )

    assert status == "AUTO"
    assert len(calls) == 2  # 429 屬於配額問題，不在品質重試內就地重送
    assert result == [{**item, "text": "Minecraft"}]


@pytest.mark.parametrize(
    "failure",
    [requests.Timeout("timeout"), _http_error(503), _http_error(500)],
    ids=["timeout", "http-503", "http-500"],
)
def test_retry_transient_failure_is_resent_and_the_fix_is_used(
    monkeypatch, configure_batch, failure
):
    configure_batch()
    item = _item("Minecraft", 0)
    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [
            lambda call: _reply(call, {}),
            failure,
            lambda call: _reply(call, {"Minecraft": "我的世界"}),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 3  # 首次 + 暫時性故障 + 原樣重送
    assert result == [{**item, "text": "我的世界"}]


def test_retry_transient_failure_gives_up_after_bounded_attempts(
    monkeypatch, configure_batch
):
    configure_batch()
    item = _item("Minecraft", 0)
    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [lambda call: _reply(call, {})] + [_http_error(503)] * 3,
    )

    assert status == "AUTO"
    assert len(calls) == 4  # 首次 + 3 次暫時性故障，之後保留第一次譯文
    assert result == [{**item, "text": "Minecraft"}]


def test_retry_structured_response_failure_does_not_shrink_or_fail_batch(
    monkeypatch, configure_batch
):
    configure_batch()
    item = _item("Minecraft", 0)
    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [lambda call: _reply(call, {}), '{"items":[]}'],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    assert result == [{**item, "text": "Minecraft"}]


@pytest.mark.parametrize(
    "blank_value", ["", " ", "\n"], ids=["empty", "space", "newline"]
)
def test_blank_retry_value_keeps_first_valid_result(
    monkeypatch, configure_batch, blank_value
):
    configure_batch()
    item = _item("Minecraft", 0)
    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [
            lambda call: _reply(call, {}),
            lambda call: _reply(call, {"Minecraft": blank_value}),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    assert result == [{**item, "text": "Minecraft"}]


def test_partial_blank_retry_keeps_first_value_only_for_blank_candidate(
    monkeypatch, configure_batch
):
    configure_batch()
    items = [_item("Alpha", 0), _item("Beta", 1), _item("Gamma", 2)]
    result, status, calls = _run_with_api(
        monkeypatch,
        items,
        [
            lambda call: _reply(call, {"Alpha": "阿爾法"}),
            lambda call: _reply(call, {"Beta": "貝塔", "Gamma": " \n "}),
            lambda call: _reply(call, {"Gamma": " \n "}),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 3
    assert [entry["value"] for entry in calls[1]["payload"]["items"]] == [
        "Beta",
        "Gamma",
    ]
    # 第二輪只重送仍不合格的項目；第二輪沒有改善就保留第一次譯文。
    assert [entry["value"] for entry in calls[2]["payload"]["items"]] == ["Gamma"]
    assert [entry["text"] for entry in result] == ["阿爾法", "貝塔", "Gamma"]


def test_second_quality_round_fixes_what_the_first_round_missed(
    monkeypatch, configure_batch
):
    configure_batch()
    items = [_item("Alpha", 0), _item("Beta", 1)]
    result, status, calls = _run_with_api(
        monkeypatch,
        items,
        [
            lambda call: _reply(call, {}),
            lambda call: _reply(call, {"Alpha": "阿爾法"}),
            lambda call: _reply(call, {"Beta": "貝塔"}),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 3
    assert [entry["value"] for entry in calls[2]["payload"]["items"]] == ["Beta"]
    assert [entry["text"] for entry in result] == ["阿爾法", "貝塔"]


def test_retry_cancellation_propagates_instead_of_falling_back(
    monkeypatch, configure_batch
):
    configure_batch()
    item = _item("Minecraft", 0)

    with pytest.raises(TaskCancelled):
        _run_with_api(
            monkeypatch,
            [item],
            [lambda call: _reply(call, {}), TaskCancelled()],
        )


def test_retry_token_estimate_uses_only_candidates_and_extended_prompt(
    monkeypatch, configure_batch
):
    config = configure_batch()
    config["lm_translator"]["retry_same_as_source"] = True
    items = [_item("Translated", 0), _item("Minecraft", 1), _item("JEI", 2)]
    tracker = get_tracker("lang")
    estimate = tracker.estimate
    observations = []

    def record_estimate(batch, budget, fixed_input_tokens=0, *, item_ids=None):
        observations.append((len(batch), fixed_input_tokens))
        return estimate(
            batch,
            budget,
            fixed_input_tokens,
            item_ids=item_ids,
        )

    monkeypatch.setattr(tracker, "estimate", record_estimate)
    _result, _status, calls = _run_with_api(
        monkeypatch,
        items,
        [
            lambda call: _reply(call, {"Translated": "已翻譯"}),
            lambda call: _reply(call, {}),
        ],
    )

    assert len(calls) == 2
    assert observations[0][0] == 3
    assert observations[1][0] == 2
    assert observations[1][1] > observations[0][1]


def test_quality_retry_is_skipped_when_history_exceeds_input_budget(
    monkeypatch, configure_batch
):
    config = configure_batch()
    config["lm_translator"].update(
        {"token_budget_enabled": True, "max_input_token_budget": 1}
    )
    item = _item("Minecraft", 0)
    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [lambda call: _reply(call, {})],
    )

    assert status == "AUTO"
    assert len(calls) == 1
    assert result == [{**item, "text": "Minecraft"}]


def test_format_mismatch_is_sent_back_with_detected_issues_and_repaired(
    monkeypatch, configure_batch
):
    configure_batch(retry=False)
    item = _item("§aUse %s\nnext", 0)

    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [
            lambda call: _reply(call, {"§aUse %s\nnext": "使用 next"}),
            lambda call: _reply(call, {"§aUse %s\nnext": "§a使用 %s\n下一個"}),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    retry_item = calls[1]["payload"]["items"][0]
    assert retry_item["id"] == "0"
    assert retry_item["value"] == "§aUse %s\nnext"
    assert retry_item["format_issues"]
    assert calls[1]["system_prompt"].startswith("LANG PROFILE PROMPT")
    assert LANG_SEMANTIC_FORMAT_POLICY_PROMPT in calls[0]["system_prompt"]
    assert LANG_SEMANTIC_FORMAT_POLICY_PROMPT in calls[1]["system_prompt"]
    assert "format_issues" in calls[1]["system_prompt"]
    assert [turn["role"] for turn in calls[1]["conversation_history"]] == [
        "user",
        "model",
    ]
    assert (
        json.loads(calls[1]["conversation_history"][0]["text"]) == calls[0]["payload"]
    )
    assert result == [{**item, "text": "§a使用 %s\n下一個"}]


def test_format_mismatch_retry_keeps_original_when_issue_remains(
    monkeypatch, configure_batch
):
    configure_batch(retry=False)
    item = _item("§aUse %s\nnext", 0)

    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [
            lambda call: _reply(call, {"§aUse %s\nnext": "使用 next"}),
            lambda call: _reply(call, {"§aUse %s\nnext": "使用 next"}),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    assert result == [{**item, "text": "使用 next"}]


def test_quality_retry_does_not_accept_source_after_format_failure(
    monkeypatch, configure_batch
):
    configure_batch(retry=False)
    item = _item("Hello %s", 0)

    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [
            lambda call: _reply(call, {"Hello %s": "你好"}),
            lambda call: _reply(call, {"Hello %s": "Hello %s"}),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    assert result == [{**item, "text": "你好"}]


def test_quality_retry_request_failure_keeps_original_and_logs_exception_detail(
    monkeypatch, configure_batch
):
    configure_batch(retry=False)
    warnings = []
    normal_error_handler_calls = []
    monkeypatch.setattr(main, "log_warning", warnings.append)
    monkeypatch.setattr(
        main,
        "_handle_batch_error",
        lambda *args, **kwargs: normal_error_handler_calls.append((args, kwargs)),
    )
    item = _item("§aUse %s\nnext", 0)

    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [
            lambda call: _reply(call, {"§aUse %s\nnext": "使用 next"}),
            _http_error(429),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    assert result == [{**item, "text": "使用 next"}]
    quality_warnings = [
        message
        for message in warnings
        if "[品質重試]" in message and "保留第一次譯文" in message
    ]
    assert len(quality_warnings) == 1
    assert "HTTPError" in quality_warnings[0]
    assert "429" in quality_warnings[0]
    assert normal_error_handler_calls == []


def test_quality_retry_forbidden_key_stays_cooling_after_batch_success(
    monkeypatch, configure_batch
):
    configure_batch(retry=False)
    key_health = get_key_health_registry()
    key_health.clear()
    try:
        item = _item("Use %s\nnext", 0)
        result, status, calls = _run_with_api(
            monkeypatch,
            [item],
            [
                lambda call: _reply(call, {"Use %s\nnext": "使用 next"}),
                _http_error(403),
            ],
        )

        assert status == "AUTO"
        assert len(calls) == 2
        assert result == [{**item, "text": "使用 next"}]
        assert key_health.is_cooling("test-key")
    finally:
        key_health.clear()


def test_quality_retry_rpm_retry_after_updates_shared_scheduler(
    monkeypatch, configure_batch
):
    configure_batch(retry=False)
    quota = get_model_quota_registry()
    quota.clear()
    response = requests.Response()
    response.status_code = 429
    response._content = json.dumps(
        {
            "error": {
                "message": "RPM limit",
                "details": [
                    {
                        "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                        "violations": [{"quotaId": "GenerateRequestsPerMinute"}],
                    },
                    {
                        "@type": "type.googleapis.com/google.rpc.RetryInfo",
                        "retryDelay": "30s",
                    },
                ],
            }
        }
    ).encode()
    try:
        item = _item("Use %s\nnext", 0)
        result, status, calls = _run_with_api(
            monkeypatch,
            [item],
            [
                lambda call: _reply(call, {"Use %s\nnext": "使用 next"}),
                requests.HTTPError("429", response=response),
            ],
        )

        assert status == "AUTO"
        assert len(calls) == 2
        assert result == [{**item, "text": "使用 next"}]
        assert quota.reserve_request_slot("gemini", "same-source-test-model", 4) > 29
    finally:
        quota.clear()


def test_chatgpt_quality_retry_retry_after_updates_shared_scheduler(
    monkeypatch, configure_batch
):
    from types import SimpleNamespace

    from translation_tool.core.openai_codex_client import ChatGPTAPIError

    configure_batch(retry=False)
    quota = get_model_quota_registry()
    quota.clear()
    runtime = SimpleNamespace(
        provider="chatgpt",
        batch_interval_sec=4.0,
        missing_models=set(),
        quota_owner=object(),
        key_cycle=SimpleNamespace(mark_failed=lambda **_kwargs: None),
    )
    try:
        main._record_quality_retry_failure(
            runtime,
            ChatGPTAPIError(
                "rate_limit_exceeded",
                status=429,
                error_type="rate_limit_error",
                retry_after=30,
            ),
            0,
            "same-source-test-model",
        )
        assert quota.reserve_request_slot("chatgpt", "same-source-test-model", 4) > 29
    finally:
        quota.clear()


def test_quality_retry_health_update_failure_keeps_first_translation(
    monkeypatch, configure_batch
):
    configure_batch(retry=False)
    monkeypatch.setattr(
        main,
        "_record_quality_retry_failure",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(RuntimeError("health")),
    )
    item = _item("Use %s\nnext", 0)

    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [
            lambda call: _reply(call, {"Use %s\nnext": "使用 next"}),
            _http_error(429),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    assert result == [{**item, "text": "使用 next"}]


def test_format_repair_runs_before_the_next_batch_is_requested(
    monkeypatch, configure_batch
):
    config = configure_batch(retry=False)
    waits = []
    monkeypatch.setattr(main, "interruptible_sleep", waits.append)
    # 此測試驗證批次間節流等待，明確還原預設間隔（conftest 預設為 0）。
    monkeypatch.setattr(main, "_DEFAULT_BATCH_SLEEP", 4.0)
    config["lm_translator"]["initial_batch_size_lang"] = 1
    items = [_item("§aUse %s\nnext", 0), _item("Second", 1)]

    result, status, calls = _run_with_api(
        monkeypatch,
        items,
        [
            lambda call: _reply(call, {"§aUse %s\nnext": "使用 next"}),
            lambda call: _reply(call, {"§aUse %s\nnext": "§a使用 %s\n下一個"}),
            lambda call: _reply(call, {"Second": "第二個"}),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 3
    assert [item["value"] for item in calls[0]["payload"]["items"]] == [
        "§aUse %s\nnext"
    ]
    assert [item["value"] for item in calls[1]["payload"]["items"]] == [
        "§aUse %s\nnext"
    ]
    assert [item["value"] for item in calls[2]["payload"]["items"]] == ["Second"]
    assert [entry["text"] for entry in result] == ["§a使用 %s\n下一個", "第二個"]
    assert len(waits) >= 2
    assert all(wait >= 0 for wait in waits)


def test_one_batch_combines_quality_candidates_into_one_retry(
    monkeypatch, configure_batch
):
    configure_batch()
    items = [_item("Minecraft", 0), _item("Use %s\nnext", 1)]

    result, status, calls = _run_with_api(
        monkeypatch,
        items,
        [
            lambda call: _reply(
                call,
                {"Minecraft": "Minecraft", "Use %s\nnext": "使用 next"},
            ),
            lambda call: _reply(
                call,
                {
                    "Minecraft": "Minecraft 翻譯",
                    "Use %s\nnext": "使用 %s\n下一個",
                },
            ),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    assert [item["value"] for item in calls[1]["payload"]["items"]] == [
        "Minecraft",
        "Use %s\nnext",
    ]
    assert [entry["text"] for entry in result] == [
        "Minecraft 翻譯",
        "使用 %s\n下一個",
    ]


def test_quality_retry_uses_the_configured_batch_interval(monkeypatch, configure_batch):
    config = configure_batch(retry=False)
    config["lm_translator"]["rate_limit"] = {"sleep_seconds_between_batches": 3.5}
    # 固定配額登記的時鐘：否則機器忙碌時，兩次讀取之間經過的時間會讓等待秒數變少
    monkeypatch.setattr(
        main.get_model_quota_registry(), "_request_clock", lambda: 1000.0
    )
    waits = []
    monkeypatch.setattr(main, "interruptible_sleep", waits.append)
    item = _item("Use %s\nnext", 0)

    _result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [
            lambda call: _reply(call, {"Use %s\nnext": "使用 next"}),
            lambda call: _reply(call, {"Use %s\nnext": "使用 %s\n下一個"}),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    assert 3.5 in waits


def test_batch_input_fit_reserves_retry_prompt_only_when_enabled(
    monkeypatch, configure_batch
):
    item = _item("Minecraft", 0)
    config = configure_batch(retry=True)
    enabled_runtime = main._build_batch_runtime([item], 1)
    assert enabled_runtime.batch_fit_input_tokens == max(
        enabled_runtime.retry_fixed_input_tokens,
        enabled_runtime.quality_retry_fixed_input_tokens,
    )
    assert enabled_runtime.batch_fit_input_tokens > enabled_runtime.fixed_input_tokens

    config["lm_translator"]["retry_same_as_source"] = False
    disabled_runtime = main._build_batch_runtime([item], 1)
    assert disabled_runtime.batch_fit_input_tokens == max(
        disabled_runtime.fixed_input_tokens,
        disabled_runtime.quality_retry_fixed_input_tokens,
    )


def test_prepare_batch_refreshes_token_budget_after_session_history_grows(
    monkeypatch, configure_batch
):
    """驗證工作階段歷史增加後會重新計算批次 Token 預算。"""
    configure_batch()
    items = [_item("First", 0), _item("Second", 1)]
    runtime = main._build_batch_runtime(items, len(items))
    runtime.batch_size = 1

    main._prepare_batch(runtime)
    first_budget = runtime.batch_fit_input_tokens
    runtime.remaining_items = runtime.remaining_items[1:]
    runtime.remaining_item_ids = runtime.remaining_item_ids[1:]
    runtime.conversation_history.extend(
        [
            {"role": "user", "text": '{"items":[{"id":"0","value":"First"}]}'},
            {"role": "model", "text": '{"items":[{"id":"0","value":"第一"}]}'},
        ]
    )

    main._prepare_batch(runtime)

    assert runtime.batch_fit_input_tokens > first_budget


def test_prepare_batch_keeps_payload_ids_stable_across_internal_slices(
    configure_batch,
):
    """驗證批次內部分片仍維持負載識別碼穩定。"""
    configure_batch()
    items = [_item("First", 0), _item("Second", 1)]
    runtime = main._build_batch_runtime(items, len(items))
    runtime.batch_size = 1

    first = main._prepare_batch(runtime)
    runtime.remaining_items = runtime.remaining_items[1:]
    runtime.remaining_item_ids = runtime.remaining_item_ids[1:]
    second = main._prepare_batch(runtime)

    assert first.payload["items"][0]["id"] == "0"
    assert second.payload["items"][0]["id"] == "1"
    assert second.id_to_item["1"] is items[1]


def test_prepare_batch_keeps_repeated_item_references_distinct(configure_batch):
    """驗證批次中重複項目參考仍保持獨立。"""
    configure_batch()
    item = _item("Repeated", 0)
    runtime = main._build_batch_runtime([item, item], 2)
    runtime.batch_size = 2

    round_data = main._prepare_batch(runtime)

    assert [entry["id"] for entry in round_data.payload["items"]] == ["0", "1"]
    assert round_data.id_to_item == {"0": item, "1": item}


@pytest.mark.parametrize(
    ("second_value", "expected"),
    [("壓力室", "壓力室"), ("Pressure Chamber", "Pressure Chamber")],
    ids=["updated", "still-same"],
)
def test_cache_receives_only_the_final_retry_translation(
    monkeypatch, configure_batch, second_value, expected
):
    from translation_tool.core import lm_translator_shared_loop as shared_loop

    config = configure_batch()
    monkeypatch.setattr(shared_loop, "_lm_config", lambda: config["lm_translator"])
    calls = []

    def call_api(**kwargs):
        calls.append(kwargs)
        if len(calls) == 1:
            return _reply(kwargs, {})
        return _reply(kwargs, {"Pressure Chamber": second_value})

    monkeypatch.setattr(main, "call_gemini_requests", call_api)
    writes = []
    saves = []
    item = _item("Pressure Chamber", 0)
    result = shared_loop.translate_items_with_cache_loop(
        [item],
        total_for_smart=1,
        translate_batch_smart=main.translate_batch_smart,
        batch_size_by_type={"lang": 1},
        reload_cache=False,
        sleep_seconds_between_batches=0,
        cache_add=lambda *args, **kwargs: writes.append(args) or True,
        cache_save=lambda cache_type, **kwargs: saves.append(cache_type) or True,
    )

    assert result.status == "DONE"
    assert result.processed == 1
    assert writes == [("lang", _lang_cache_key(item), "Pressure Chamber", expected)]
    assert saves == ["lang"]


def test_quality_retry_gate_matches_final_diagnostics_not_only_tokens(
    monkeypatch, configure_batch
):
    """重試判定與最終驗證共用規則：自訂標記數量不符也要被重送。"""
    configure_batch()
    source = "Use <b>this</b> and <i>that</i>"
    item = _item(source, 0)
    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [
            lambda call: _reply(call, {source: "使用<b>這個</b>與那個"}),
            lambda call: _reply(call, {source: "使用<b>這個</b>與<i>那個</i>"}),
        ],
    )
    assert status == "AUTO"
    assert len(calls) == 2
    assert result[0]["text"] == "使用<b>這個</b>與<i>那個</i>"


def test_reordered_tags_do_not_trigger_a_retry(monkeypatch, configure_batch):
    """標籤種類與數量相同、只有順序不同是合理的語序調整，不重送。"""
    configure_batch()
    source = "Use <b>this</b> and <i>that</i>"
    item = _item(source, 0)
    result, _status, calls = _run_with_api(
        monkeypatch,
        [item],
        [lambda call: _reply(call, {source: "使用<i>那個</i>與<b>這個</b>"})],
    )
    assert len(calls) == 1
    assert result[0]["text"] == "使用<i>那個</i>與<b>這個</b>"


def test_item_quality_gate_hook_drives_the_retry(monkeypatch, configure_batch):
    """呼叫端（如格式修復）可用 ``_quality_gate`` 掛上自己的最終驗證規則。"""
    configure_batch()

    def gate(_source, translated):
        return [] if "好" in translated else ["缺少關鍵字"]

    item = _item("Hello", 0, _quality_gate=gate)
    result, status, calls = _run_with_api(
        monkeypatch,
        [item],
        [
            lambda call: _reply(call, {"Hello": "哈囉"}),
            lambda call: _reply(call, {"Hello": "你好"}),
        ],
    )

    assert status == "AUTO"
    assert len(calls) == 2
    assert result[0]["text"] == "你好"


def test_chatgpt_5xx_recovery_waits_for_retry_after(monkeypatch, configure_batch):
    from translation_tool.core.openai_codex_client import ChatGPTAPIError

    configure_batch()
    waits = []
    monkeypatch.setattr(main, "interruptible_sleep", waits.append)
    item = _item("Minecraft", 0)
    err = ChatGPTAPIError("overloaded", status=503, retry_after=12)
    result, _status, calls = _run_with_api(
        monkeypatch,
        [item],
        [
            lambda call: _reply(call, {}),
            err,
            lambda call: _reply(call, {"Minecraft": "我的世界"}),
        ],
    )

    assert len(calls) == 3
    assert 12 in waits
    assert result[0]["text"] == "我的世界"


def test_ambiguous_short_lang_labels_send_their_keys(monkeypatch, configure_batch):
    """很短的語言檔原文意思取決於鍵：請求附上鍵與說明，一般原文不附。"""
    configure_batch(retry=False)
    items = [
        _item("min", 0, path="gui.m.duration.min"),
        _item("min", 1, path="gui.m.limit.min"),
        _item("Iron Sword", 2),
    ]
    result, status, calls = _run_with_api(
        monkeypatch,
        items,
        [lambda call: _reply(call, {"min": "分鐘", "Iron Sword": "鐵劍"})],
    )

    assert status == "AUTO"
    sent = calls[0]["payload"]["items"]
    assert [item.get("key") for item in sent] == [
        "gui.m.duration.min",
        "gui.m.limit.min",
        None,
    ]
    assert LANG_KEY_CONTEXT_PROMPT in calls[0]["system_prompt"]
    assert [item["text"] for item in result] == ["分鐘", "分鐘", "鐵劍"]


def test_key_context_prompt_is_omitted_without_short_labels(
    monkeypatch, configure_batch
):
    configure_batch(retry=False)
    _result, _status, calls = _run_with_api(
        monkeypatch,
        [_item("Iron Sword", 0)],
        [lambda call: _reply(call, {"Iron Sword": "鐵劍"})],
    )
    assert "key" not in calls[0]["payload"]["items"][0]
    assert LANG_KEY_CONTEXT_PROMPT not in calls[0]["system_prompt"]
