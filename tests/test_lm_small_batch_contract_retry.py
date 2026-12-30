"""不能再縮小的批次收到不完整回覆時：重送一次，仍失敗才保留原文並如實回報。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
import requests

from translation_tool.core import lm_translator
from translation_tool.core.lm_translator_main import translate_batch_smart
from translation_tool.core.lm_translator_shared_loop import (
    translate_items_with_cache_loop,
)

GEMINI = "translation_tool.core.lm_translator_main.call_gemini_requests"


def _items(count: int) -> list[dict]:
    return [
        {
            "path": f"k{i}",
            "text": f"Copper Sieve {i}",
            "source_text": f"Copper Sieve {i}",
            "cache_type": "lang",
        }
        for i in range(count)
    ]


def _good(payload) -> list[dict]:
    return [{"id": i["id"], "value": "銅篩 " + i["id"]} for i in payload["items"]]


BAD_REPLIES = {
    "漏答一筆": lambda ok: json.dumps({"items": ok[1:]}),
    "錯誤 id": lambda ok: json.dumps({"items": [{**ok[0], "id": "zz"}, *ok[1:]]}),
    "重複 id": lambda ok: json.dumps({"items": [*ok, ok[0]]}),
    "不是 JSON": lambda ok: "抱歉，我無法回答",
    "空字串": lambda ok: "",
    "只有空白": lambda ok: " \n ",
    "JSON 不完整": lambda ok: '{"items":[{"id":"0","val',
}


@pytest.fixture
def gemini(monkeypatch):
    """假的 Gemini：``bad_calls`` 指定第幾次請求回傳壞回覆。"""
    state = SimpleNamespace(
        calls=[], bad=None, bad_calls=lambda n: False, finish="STOP"
    )
    config = {
        "lm_translator": {
            "initial_batch_size_lang": 300,
            "batch_shrink_factor": 0.5,
            "min_batch_size": 20,
            "models": {"m": {"enabled": True}},
            "temperature": 0.2,
            "lang_system_prompt": "p",
            "patchouli_system_prompt": "p",
        }
    }
    state.config = config
    main = "translation_tool.core.lm_translator_main"
    monkeypatch.setattr(f"{main}.load_config", lambda: config)
    monkeypatch.setattr(
        "translation_tool.core.lm_config_rules._get_all_keys", lambda: ["k"]
    )
    monkeypatch.setattr(f"{main}.interruptible_sleep", lambda *_: None)

    def fake(*, payload, meta_out=None, **_kw):
        state.calls.append([i["id"] for i in payload["items"]])
        if meta_out is not None:
            meta_out.update(
                finish_reason=state.finish, prompt_tokens=1, candidates_tokens=1
            )
        ok = _good(payload)
        if state.bad_calls(len(state.calls)):
            return state.bad(ok)
        return json.dumps({"items": ok})

    monkeypatch.setattr(GEMINI, fake)
    return state


@pytest.mark.parametrize("kind", BAD_REPLIES)
def test_one_bad_reply_in_a_minimum_batch_is_resent_and_recovers(gemini, kind):
    gemini.bad, gemini.bad_calls = BAD_REPLIES[kind], lambda n: n == 1

    results, status = translate_batch_smart(_items(13), 13)

    assert status == "AUTO"
    assert len(gemini.calls) == 2 and gemini.calls[0] == gemini.calls[1]
    assert [r["path"] for r in results] == [f"k{i}" for i in range(13)]
    assert not any(r.get("_untranslated") for r in results)
    assert all(r["text"].startswith("銅篩") for r in results)


@pytest.mark.parametrize("kind", BAD_REPLIES)
def test_a_minimum_batch_that_keeps_failing_stops_after_one_resend(gemini, kind):
    gemini.bad, gemini.bad_calls = BAD_REPLIES[kind], lambda n: True

    results, status = translate_batch_smart(_items(13), 13)

    assert status == "AUTO"
    assert len(gemini.calls) == 2
    assert all(r["_untranslated"] for r in results)
    assert [r["text"] for r in results] == [i["text"] for i in _items(13)]


def test_each_minimum_batch_has_its_own_single_resend(gemini):
    """前一批用掉重送機會，不影響後面的批次。"""
    gemini.bad = BAD_REPLIES["漏答一筆"]
    # 40 筆先縮成 20；第一個 20 筆一直失敗（2 次），第二個 20 筆失敗一次後恢復
    gemini.bad_calls = lambda n: n <= 4

    results, _status = translate_batch_smart(_items(40), 40)

    assert [len(c) for c in gemini.calls] == [40, 20, 20, 20, 20]
    assert [bool(r.get("_untranslated")) for r in results] == [True] * 20 + [False] * 20


@pytest.mark.parametrize(
    "reply", ['{"items":[]}', "抱歉，我無法回答", "", '{"items":[{"id":"0","val']
)
def test_output_limit_is_not_resent(gemini, reply):
    """輸出 token 用盡時重送同一批沒有幫助，也會重複縮減跨批次共用的預算。"""
    gemini.finish = "MAX_TOKENS"
    gemini.bad, gemini.bad_calls = lambda ok: reply, lambda n: True

    results, _status = translate_batch_smart(_items(13), 13)

    assert len(gemini.calls) == 1
    assert all(r["_untranslated"] for r in results)


@pytest.mark.parametrize(
    ("first", "second", "calls"),
    [
        (("STOP", " "), ("MAX_TOKENS", ""), 2),
        (("MAX_TOKENS", " "), ("STOP", ""), 2),
        (("MAX_TOKENS", " "), ("STOP", '{"items":[]}'), 2),
        (("STOP", " "), ("STOP", '{"items":[]}'), 4),
        (("MAX_TOKENS", " "), ("STOP", '{"items":[{"id":"0","val'), 2),
        (("STOP", " "), ("STOP", '{"items":[{"id":"0","val'), 4),
    ],
)
def test_no_resend_when_any_model_hit_the_output_limit(
    gemini, monkeypatch, first, second, calls
):
    """多個模型輪流嘗試時，只要有一個回報輸出 token 用盡，就不再送同一批。"""
    gemini.config["lm_translator"]["models"] = {
        "a": {"enabled": True},
        "b": {"enabled": True},
    }
    asked: list[str] = []

    def fake(*, model_name, meta_out=None, **_kw):
        asked.append(model_name)
        finish, text = first if model_name == "a" else second
        if meta_out is not None:
            meta_out.update(finish_reason=finish)
        return text

    monkeypatch.setattr(GEMINI, fake)

    results, _status = translate_batch_smart(_items(13), 13)

    assert asked == ["a", "b"] * (calls // 2)
    assert all(r["_untranslated"] for r in results)


@pytest.mark.parametrize("finish", ["MAX_TOKENS", "STOP"])
@pytest.mark.parametrize("first_reply", [None, "抱歉，我無法回答"])
def test_blank_reply_does_not_restart_the_rate_limit_retry_budget(
    gemini, monkeypatch, finish, first_reply
):
    """A 一直回空白、B 一直回無法解析的 429：空白不算成功，重試次數仍會用完。"""
    gemini.config["lm_translator"]["models"] = {
        "a": {"enabled": True},
        "b": {"enabled": True},
    }
    limited = requests.Response()
    limited.status_code = 429
    limited._content = b"{}"
    asked: list[str] = []

    def fake(*, model_name, meta_out=None, **_kw):
        asked.append(model_name)
        assert len(asked) <= 40, "同一批沒有停止重送"
        if first_reply and len(asked) == 1:
            meta_out.update(finish_reason="STOP")
            return first_reply
        if model_name == "b":
            raise requests.HTTPError("429", response=limited)
        meta_out.update(finish_reason=finish)
        return " "

    monkeypatch.setattr(GEMINI, fake)

    _results, status = translate_batch_smart(_items(13), 13)

    assert status == "ALL_KEYS_EXHAUSTED"


def _http_error(status: int, body: bytes) -> requests.HTTPError:
    response = requests.Response()
    response.status_code = status
    response._content = body
    return requests.HTTPError(str(status), response=response)


@pytest.mark.parametrize(
    ("first", "later", "second", "status", "calls"),
    [
        # 可解析的 RPM 限流沒有自己的次數上限，由重送後的輪數上限收尾
        ('{"items":[]}', " ", (429, b'{"error":{"message":"RPM limit"}}'), "AUTO", 13),
        # 一般 503 不清空另一個模型的 429 次數，仍會用完重試
        ('{"items":[]}', (503, b"{}"), (429, b"{}"), "ALL_KEYS_EXHAUSTED", 9),
    ],
)
def test_resent_batch_always_ends_when_providers_stay_limited(
    gemini, monkeypatch, first, later, second, status, calls
):
    gemini.config["lm_translator"]["models"] = {
        "a": {"enabled": True},
        "b": {"enabled": True},
    }
    asked: list[str] = []

    def fake(*, model_name, meta_out=None, **_kw):
        asked.append(model_name)
        assert len(asked) <= 40, "同一批沒有停止重送"
        reply = first if len(asked) == 1 else later if model_name == "a" else second
        if isinstance(reply, tuple):
            raise _http_error(*reply)
        meta_out.update(finish_reason="STOP")
        return reply

    monkeypatch.setattr(GEMINI, fake)

    results, final = translate_batch_smart(_items(13), 13)

    assert (final, len(asked)) == (status, calls)
    if final == "AUTO":
        assert [r["_untranslated"] for r in results] == [True] * 13


def test_output_limit_is_remembered_across_a_rate_limit_retry(gemini, monkeypatch):
    """A 輸出用盡、B 被限流後重新開始：同一批仍算遇過輸出上限，不原樣重送。"""
    gemini.config["lm_translator"]["models"] = {
        "a": {"enabled": True},
        "b": {"enabled": True},
    }
    replies = [("MAX_TOKENS", " "), None, ("STOP", '{"items":[]}')]
    asked: list[str] = []

    def fake(*, model_name, meta_out=None, **_kw):
        reply = replies[len(asked)]
        asked.append(model_name)
        if reply is None:
            raise _http_error(429, b"{}")
        meta_out.update(finish_reason=reply[0])
        return reply[1]

    monkeypatch.setattr(GEMINI, fake)

    results, _status = translate_batch_smart(_items(13), 13)

    assert asked == ["a", "b", "a"]
    assert all(r["_untranslated"] for r in results)


@pytest.mark.parametrize("finish", ["MAX_TOKENS", None])
def test_batch_shrunk_after_a_resend_gets_its_own_resend(gemini, monkeypatch, finish):
    """10 筆重送後才截斷而縮成 6 筆：6 筆是新的一批，漏答時仍可重送一次。"""
    gemini.config["lm_translator"].update(
        max_output_tokens=1024, token_estimate_mode="character"
    )
    items = _items(10)
    for item in items:
        item["text"] = item["source_text"] = "Copper Sieve " * 12
    truncated = '{"items":[{"id":"0","val'
    replies = [("STOP", '{"items":[]}'), (finish, truncated), ("STOP", '{"items":[]}')]
    sizes: list[int] = []

    def fake(*, payload, meta_out=None, **_kw):
        sizes.append(len(payload["items"]))
        if len(sizes) <= len(replies):
            reason, text = replies[len(sizes) - 1]
        else:
            reason, text = "STOP", json.dumps({"items": _good(payload)})
        if reason:
            meta_out.update(finish_reason=reason)
        return text

    monkeypatch.setattr(GEMINI, fake)

    results, status = translate_batch_smart(items, 10)

    assert status == "AUTO"
    assert sizes[:2] == [10, 10] and sizes[2] < 10 and sizes[3] == sizes[2]
    assert sum(sizes[3:]) == 10
    assert not any(r.get("_untranslated") for r in results)


@pytest.mark.parametrize(
    ("error", "status", "kept"),
    [
        (requests.ConnectionError("連線中斷"), "AUTO", 20),
        (requests.exceptions.SSLError("憑證錯誤"), "FAILED", None),
    ],
)
def test_connection_failure_during_a_resend_only_gives_up_that_batch(
    gemini, monkeypatch, error, status, kept
):
    """重送時連線失敗：這一批保留原文，下一批照常翻譯；憑證錯誤仍中止。"""
    gemini.config["lm_translator"]["initial_batch_size_lang"] = 20
    calls: list[int] = []

    def fake(*, payload, meta_out=None, **_kw):
        calls.append(len(payload["items"]))
        if len(calls) == 2:
            raise error
        meta_out.update(finish_reason="STOP")
        items = [] if len(calls) == 1 else _good(payload)
        return json.dumps({"items": items})

    monkeypatch.setattr(GEMINI, fake)

    results, final = translate_batch_smart(_items(40), 40)

    assert final == status
    if kept:
        assert calls == [20, 20, 20]
        assert [bool(r.get("_untranslated")) for r in results] == [True] * kept + [
            False
        ] * 20
    else:
        assert calls == [20, 20]


def test_connection_failure_without_a_resend_still_stops_the_job(gemini, monkeypatch):
    def fake(**_kw):
        raise requests.ConnectionError("連線中斷")

    monkeypatch.setattr(GEMINI, fake)

    assert translate_batch_smart(_items(13), 13) == ([], "FAILED")


@pytest.mark.parametrize("resent", [True, False])
def test_chatgpt_retry_limit_only_gives_up_a_resent_batch(resent):
    from translation_tool.core import lm_translator_main as main
    from translation_tool.core.openai_codex_client import ChatGPTAPIError

    runtime = SimpleNamespace(
        chatgpt_retry_count=main.CHATGPT_MAX_RETRIES, active_batch_resent=resent
    )
    error = ChatGPTAPIError("network_error", "連線中斷")
    if resent:
        action = main._handle_chatgpt_api_error(runtime, error)
        assert action is main.BatchAction.SHRINK_BATCH
        assert runtime.chatgpt_retry_count == 0
    else:
        with pytest.raises(RuntimeError, match="重試上限"):
            main._handle_chatgpt_api_error(runtime, error)


def test_short_rate_limit_after_a_resend_still_recovers(gemini, monkeypatch):
    replies = ['{"items":[]}', (429, b'{"error":{"message":"RPM limit"}}'), "ok"]
    calls: list[int] = []

    def fake(*, payload, meta_out=None, **_kw):
        reply = replies[len(calls)]
        calls.append(1)
        if isinstance(reply, tuple):
            raise _http_error(*reply)
        meta_out.update(finish_reason="STOP")
        if reply != "ok":
            return reply
        return json.dumps(
            {"items": [{"id": i["id"], "value": "譯文"} for i in payload["items"]]}
        )

    monkeypatch.setattr(GEMINI, fake)

    results, status = translate_batch_smart(_items(13), 13)

    assert status == "AUTO" and len(calls) == 3
    assert not any(r.get("_untranslated") for r in results)


def test_shared_loop_counts_and_caches_only_translated_items(gemini):
    """一批保留原文、一批成功、夾一筆空白原文：筆數與快取都只算真正翻好的。"""
    cached: list[str] = []
    gemini.bad, gemini.bad_calls = BAD_REPLIES["漏答一筆"], lambda n: n <= 3
    items = _items(40)
    items.insert(5, {**items[0], "path": "blank", "text": " ", "source_text": " "})

    result = translate_items_with_cache_loop(
        items,
        translate_batch_smart=translate_batch_smart,
        batch_size_by_type={"lang": 40},
        cache_add=lambda _type, path, *_a, **_k: cached.append(path) or True,
        cache_save=lambda *_a, **_k: True,
        reload_cache=False,
        sleep_seconds_between_batches=0,
    )

    assert result.processed == 41
    assert lm_translator._kept_source_count(result, items) == 20
    assert cached == [f"k{i}" for i in range(20, 40)]


def test_final_message_reports_items_kept_in_source_language():
    message = lm_translator._directory_final_message
    assert "完全完成" in message("DONE", 13, 13)
    kept = message("DONE", 13, 13, untranslated=5)
    assert "完全完成" not in kept and "5 筆保留原文" in kept


def test_blank_sources_are_not_reported_as_kept_in_source_language():
    items = [{"text": " "}, {"text": ""}, {"text": "Lead"}]
    count = lm_translator._kept_source_count
    assert count(SimpleNamespace(untranslated=2), items) == 0
    assert count(SimpleNamespace(untranslated=3), items) == 1
