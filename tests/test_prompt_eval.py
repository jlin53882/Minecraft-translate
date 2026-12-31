"""提示詞比較工具：全部離線，用假的回覆走完凍結、續跑、盲評與統計。"""

from __future__ import annotations

import json

import pytest

from tools import prompt_eval as pe


def _sample(number: int, source: str, **extra) -> dict:
    return {
        "id": f"Q{number}",
        "group": "一般",
        "type": "短詞",
        "kind": "lang",
        "key": f"item.demo.q{number}",
        "source": source,
        **extra,
    }


SAMPLES = [
    _sample(1, "Copper Sieve", reference="銅篩"),
    _sample(2, "Heals 8 hearts of damage", type="數字"),
    _sample(3, "Lead", type="同文異義"),
]
REPLIES = {"Copper Sieve": "銅篩", "Heals 8 hearts of damage": "恢復 8 顆心"}


def _sender(changed: dict | None = None, fail_at: int | None = None):
    calls = []

    def send(request, meta):
        calls.append(request["id"])
        if len(calls) == fail_at:
            raise RuntimeError("額度用完")
        meta.update(prompt_tokens=100, candidates_tokens=10)
        table = REPLIES | (changed or {} if request["variant"] == "dedicated" else {})
        items = [
            {"id": item["id"], "value": table.get(item["value"], "鉛")}
            for item in request["payload"]["items"]
        ]
        return json.dumps({"items": items}, ensure_ascii=False)

    return send, calls


def _frozen(tmp_path, provider="chatgpt", size=2):
    folder = tmp_path / "eval"
    pe.freeze(folder, SAMPLES, provider, size, seed=1)
    return folder


def _ratings(folder, grades: dict[str, str]):
    key = json.loads((folder / "blind_key.json").read_text(encoding="utf-8"))
    sheet = json.loads((folder / "blind.json").read_text(encoding="utf-8"))
    texts = {t["code"]: t["text"] for row in sheet for t in row["translations"]}
    return {code: {"grade": grades.get(texts[code], "正確")} for code in key}


@pytest.mark.parametrize("provider", ["chatgpt", "gemini"])
def test_both_prompts_use_the_same_batches(tmp_path, provider):
    folder = _frozen(tmp_path, provider)
    requests = json.loads((folder / "requests.json").read_text(encoding="utf-8"))

    pairs = {v: [r for r in requests if r["variant"] == v] for v in pe.VARIANTS}
    assert sorted(r["samples"] for r in pairs["current"]) == sorted(
        r["samples"] for r in pairs["dedicated"]
    )
    assert {r["system"] for r in pairs["current"]}.isdisjoint(
        r["system"] for r in pairs["dedicated"]
    )
    assert "銅篩" not in "".join(r["system"] for r in requests)
    with pytest.raises(SystemExit, match="已經凍結過"):
        pe.freeze(folder, SAMPLES, provider, 2, seed=1)


def test_interrupted_run_resumes_and_never_exceeds_the_limit(tmp_path, capsys):
    folder = _frozen(tmp_path)
    send, calls = _sender(fail_at=2)
    pe.run(folder, send, max_requests=5)
    assert len(calls) == 2 and "先停止" in capsys.readouterr().out

    send, calls = _sender()
    pe.run(folder, send, max_requests=4)
    assert len(calls) == 2  # 前面用掉 2 次（含失敗），只剩 2 次
    assert "其餘批次未測" in capsys.readouterr().out

    send, calls = _sender()
    pe.run(folder, send, max_requests=10)
    assert len(calls) == 1
    assert len(pe._lines(folder / "ledger.jsonl")) == 5


def test_changed_samples_are_refused(tmp_path):
    folder = _frozen(tmp_path)
    path = folder / "samples.json"
    path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
    with pytest.raises(SystemExit, match="凍結之後被改過"):
        pe.run(folder, _sender()[0], max_requests=1)


def test_live_flag_is_required(tmp_path, monkeypatch, capsys):
    folder = _frozen(tmp_path)
    monkeypatch.setattr(pe, "live_sender", lambda *_: pytest.fail("不該送出"))
    pe.main(["run", str(folder), "--config", "none.json", "--max-requests", "9"])
    assert "不會送出" in capsys.readouterr().out
    assert not (folder / "ledger.jsonl").exists()


def test_report_keeps_judges_rejections_and_reversals_apart(tmp_path):
    folder = _frozen(tmp_path)
    changed = {"Heals 8 hearts of damage": "恢復 4 顆心", "Lead": "領先"}
    pe.run(folder, _sender(changed)[0], max_requests=9)

    assert pe.blind(folder) == 5  # 銅篩三個來源相同，只評一次
    assert "variants" not in (folder / "blind.json").read_text(encoding="utf-8")
    first = _ratings(folder, {})
    second = _ratings(folder, {"領先": "重大錯誤"})
    summary = pe.report(folder, [first, second])

    old, new = (summary["variants"][name] for name in pe.VARIANTS)
    assert (old["passed"], new["passed"]) == (3, 1)
    assert new["grades"] == {"正確": 2, "重大錯誤": 1}
    assert (new["product_rejected"], new["unusable"]) == (1, 0)
    assert (new["reversal_checked"], new["reversal_found"]) == (1, 1)
    assert (old["reversal_checked"], old["reversal_found"]) == (1, 0)
    assert summary["paired"]["regressed"] == ["Q2", "Q3"]
    assert old["usage"]["input_tokens"] == 200
    assert summary["variants"]["reference"]["untested"] == 2
    assert summary["after_product_retry"] == "未測"


def test_missing_answers_are_not_counted_as_passed(tmp_path):
    folder = _frozen(tmp_path, size=3)
    pe.run(folder, _sender()[0], max_requests=1)
    pe.blind(folder)
    summary = pe.report(folder, [_ratings(folder, {})])

    assert sorted(v["tested"] for v in summary["variants"].values()) == [0, 1, 3]
    assert summary["paired"]["samples"] == 0


@pytest.mark.parametrize(
    ("reply", "problem"),
    [
        ("not json", "不是有效"),
        ('{"items": [{"id": "9", "value": "x"}]}', "題號"),
        ('{"items": [{"id": "0"}]}', "exactly id and value"),
    ],
)
def test_unusable_replies_are_kept_as_problems(reply, problem):
    values, message = pe._parse_reply(reply, {"items": [{"id": "0", "value": "a"}]})
    assert values == {} and problem in message


def test_reversal_is_untested_when_nothing_can_be_checked():
    assert pe.reversal_check("Copper Sieve", "銅篩") == "未測"
    assert pe.reversal_check("Heals 8 hearts", "恢復 8 顆心") == []
    assert pe.reversal_check("Heals 8 hearts", "恢復 4 顆心")


@pytest.mark.parametrize(
    ("provider", "variant", "model", "effort"),
    [
        ("gemini", "current", "gemini-3.1-flash-lite", None),
        ("gemini", "dedicated", "gemini-3.1-flash-lite", "high"),
        ("chatgpt", "dedicated", "gpt-demo", "medium"),
    ],
)
def test_live_request_uses_the_configured_model(
    monkeypatch, provider, variant, model, effort
):
    sent = {}
    monkeypatch.setattr(pe.lm_api_client, "NETWORK_RETRY_ATTEMPTS", 3)
    monkeypatch.setattr(
        pe.lm_api_client, "call_gemini_requests", lambda **kw: sent.update(kw) or "{}"
    )
    config = {
        "lm_translator": {
            "keys": ["demo"],
            "models": {"gemini-3.1-flash-lite": {"enabled": True}},
            "chatgpt_model": "gpt-demo",
            "chatgpt_model_settings": {"gpt-demo": {"reasoning_effort": "medium"}},
        }
    }

    send = pe.live_sender(config, provider)
    send({"variant": variant, "system": "s", "payload": {"items": []}}, {})

    assert (sent["model_name"], sent["reasoning_effort"]) == (model, effort)
    assert pe.lm_api_client.NETWORK_RETRY_ATTEMPTS == 1
