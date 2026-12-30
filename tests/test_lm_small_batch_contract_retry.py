"""不能再縮小的批次收到不完整回覆時：重送一次，仍失敗才保留原文並如實回報。"""

from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from translation_tool.core import lm_translator
from translation_tool.core.lm_translator_main import translate_batch_smart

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
    "JSON 不完整": lambda ok: '{"items":[{"id":"0","val',
}


@pytest.fixture
def gemini(monkeypatch):
    """假的 Gemini：``bad_calls`` 指定第幾次請求回傳壞回覆。"""
    state = SimpleNamespace(calls=[], bad=None, bad_calls=lambda n: False)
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
    main = "translation_tool.core.lm_translator_main"
    monkeypatch.setattr(f"{main}.load_config", lambda: config)
    monkeypatch.setattr(
        "translation_tool.core.lm_config_rules._get_all_keys", lambda: ["k"]
    )
    monkeypatch.setattr(f"{main}.interruptible_sleep", lambda *_: None)

    def fake(*, payload, meta_out=None, **_kw):
        state.calls.append([i["id"] for i in payload["items"]])
        if meta_out is not None:
            meta_out.update(finish_reason="STOP", prompt_tokens=1, candidates_tokens=1)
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
