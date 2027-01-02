"""提示詞比較工具：全部離線，用假的回覆走完凍結、續跑、盲評與統計。"""

from __future__ import annotations

import io
import json

import pytest
import requests
from requests.adapters import HTTPAdapter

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
    for short in ("--l", "--liv"):
        with pytest.raises(SystemExit):
            pe.main(["run", str(folder), "--config", "x", "--max-requests", "9", short])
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

    assert sorted(v["answered"] for v in summary["variants"].values()) == [0, 1, 3]
    assert summary["paired"]["samples"] == 0


@pytest.mark.parametrize(
    ("reply", "problem"),
    [
        ("not json", "not JSON"),
        (None, "不是文字"),
        ('{"items": [{"id": "0", "value": "x"}]} {', "完整的 JSON"),
        ('{"items": [{"id": "0", "value": " "}]}', "全部空白"),
        ('{"items": [{"id": "9", "value": "x"}]}', "題號"),
        ('{"items": [{"id": "0"}]}', "exactly id and value"),
    ],
)
def test_unusable_replies_are_kept_as_problems(reply, problem):
    values, message = pe._parse_reply(reply, {"items": [{"id": "0", "value": "a"}]})
    assert values == {} and problem in message


def test_a_fenced_reply_is_read_like_the_product_does():
    reply = '```json\n{"items": [{"id": "0", "value": "甲"}]}\n```'
    assert pe._parse_reply(reply, {"items": [{"id": "0"}]}) == ({"0": "甲"}, "")


def test_reversal_is_untested_when_nothing_can_be_checked():
    assert pe.reversal_check("Copper Sieve", "銅篩") == "未測"
    assert pe.reversal_check("Heals 8 hearts", "恢復 8 顆心") == []
    assert pe.reversal_check("Heals 8 hearts", "恢復 4 顆心")
    assert pe.reversal_check("Drops 3-5 gems", "掉落 3～5 顆寶石") == []
    assert pe.reversal_check("Drops 3-5 gems", "掉落 3～8 顆寶石")
    # 格式碼與佔位符裡的數字不是內容，譯文沒寫數字時也沒有比對
    for source, text in (
        ("§6Gold", "§6黃金"),
        ("%1$s {0}", "%1$s {0}"),
        ("Heals 8 hearts", "恢復生命"),
    ):
        assert pe.reversal_check(source, text) == "未測"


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
    client = pe.openai_codex_client
    monkeypatch.setattr(client, "get_chatgpt_access_token", lambda **_: "token")
    monkeypatch.setattr(pe.lm_api_client, "NETWORK_RETRY_ATTEMPTS", 3)
    monkeypatch.setattr(
        pe.lm_api_client,
        "call_gemini_requests",
        lambda **kw: (
            sent.update(kw, tries=pe.lm_api_client.NETWORK_RETRY_ATTEMPTS) or "{}"
        ),
    )
    config = {
        "lm_translator": {
            "keys": [None, " demo "],
            "models": {"gemini-3.1-flash-lite": {"enabled": True}},
            "chatgpt_model": "gpt-demo",
            "chatgpt_model_settings": {"gpt-demo": {"reasoning_effort": "medium"}},
        }
    }

    send = pe.live_sender(config, provider)
    send({"variant": variant, "system": "s", "payload": {"items": []}}, {})

    assert (sent["model_name"], sent["reasoning_effort"]) == (model, effort)
    assert sent["api_key"] == ("demo" if provider == "gemini" else "")
    # 送出時關閉自動重送，送完還原，不影響同程序的其他請求
    assert (sent["tries"], pe.lm_api_client.NETWORK_RETRY_ATTEMPTS) == (1, 3)


def test_a_second_run_in_the_same_folder_is_refused(tmp_path):
    folder = _frozen(tmp_path)
    inner = []

    def send(request, meta):
        with pytest.raises(SystemExit, match="另一個指令"):
            pe.run(folder, lambda *_: inner.append(1), max_requests=9)
        return "{}"

    pe.run(folder, send, max_requests=1)
    assert inner == [] and len(pe._lines(folder / "ledger.jsonl")) == 1


@pytest.mark.parametrize("change", ["provider", "seed", "sha256"])
def test_an_edited_manifest_is_refused(tmp_path, change):
    path = _frozen(tmp_path) / "frozen.json"
    frozen = json.loads(path.read_text(encoding="utf-8"))
    frozen[change] = {"provider": "gemini", "seed": 2, "sha256": {}}[change]
    path.write_text(json.dumps(frozen), encoding="utf-8")
    with pytest.raises(SystemExit, match="凍結之後被改過"):
        pe.run(path.parent, lambda *_: pytest.fail("不該送出"), max_requests=9)


def test_changes_made_while_running_stop_the_next_request(tmp_path):
    folder = _frozen(tmp_path)
    calls = []

    def send(request, meta):
        calls.append(request["id"])
        path = folder / "samples.json"
        path.write_text(path.read_text(encoding="utf-8") + " ", encoding="utf-8")
        return "{}"

    with pytest.raises(SystemExit, match="凍結之後被改過"):
        pe.run(folder, send, max_requests=9)
    assert len(calls) == 1


@pytest.mark.parametrize("provider", ["chatgpt", "gemini"])
@pytest.mark.parametrize("status", [401, 307, 308])
def test_one_attempt_is_one_http_request(tmp_path, monkeypatch, provider, status):
    """登入過期、重新導向都會讓產品再送一次；評測要停下來，次數才不會超過上限。"""
    sent = []

    def http(self, request, **kwargs):
        sent.append(request.url)
        response = requests.Response()
        response.status_code, response.request = status, request
        response.url, response.raw = request.url, io.BytesIO(b"{}")
        response.headers["Location"] = request.url
        return response

    monkeypatch.setattr(HTTPAdapter, "send", http)

    def token(*, force_refresh=False, **_):
        if force_refresh:
            requests.post("https://example.test/refresh", timeout=1)
        return "token"

    client = pe.openai_codex_client
    monkeypatch.setattr(client, "get_chatgpt_access_token", token)
    folder = _frozen(tmp_path, provider)
    config = {
        "lm_translator": {
            "keys": ["demo"],
            "models": {"gemini-3.1-flash-lite": {"enabled": True}},
            "chatgpt_model": "gpt-demo",
        }
    }

    pe.run(folder, pe.live_sender(config, provider), max_requests=9)

    assert len(sent) == len(pe._lines(folder / "ledger.jsonl")) == 1
    assert pe._lines(folder / "results.jsonl")[0]["problem"]
    assert HTTPAdapter.send is http  # 送完還原


@pytest.mark.parametrize("content", [None, "{", "[]"])
def test_an_unusable_config_is_refused_before_sending(tmp_path, content):
    folder, config = _frozen(tmp_path), tmp_path / "config.json"
    if content is not None:
        config.write_text(content, encoding="utf-8")
    with pytest.raises(SystemExit, match="設定檔無法使用"):
        args = ["run", str(folder), "--config", str(config)]
        pe.main([*args, "--max-requests", "1", "--live"])
    assert not (folder / "ledger.jsonl").exists()


def test_a_missing_key_or_login_is_refused_before_sending(monkeypatch):
    models = {"gemini-3.1-flash-lite": {"enabled": True}}
    config = {"lm_translator": {"models": models, "chatgpt_model": "gpt-demo"}}
    for keys in ([], [None, " "], [next(iter(pe.LEGACY_API_KEY_PLACEHOLDERS))]):
        config["lm_translator"]["keys"] = keys
        with pytest.raises(SystemExit, match="金鑰"):
            pe.live_sender(config, "gemini")
    for bad in (
        {"temperature": None},
        *({"rate_limit": {"timeout": t}} for t in (0, -1)),
    ):
        with pytest.raises(SystemExit, match="timeout"):
            pe.live_sender(
                {"lm_translator": {**config["lm_translator"], **bad}}, "chatgpt"
            )

    def signed_out(**_):
        raise RuntimeError("尚未登入")

    client = pe.openai_codex_client
    monkeypatch.setattr(client, "get_chatgpt_access_token", signed_out)
    with pytest.raises(SystemExit, match="尚未登入"):
        pe.live_sender(config, "chatgpt")


def test_keys_never_reach_the_screen_or_the_files(tmp_path, monkeypatch, capsys):
    secret = "demo-secret-value-123456"
    folder = _frozen(tmp_path)
    config = tmp_path / "config.json"
    config.write_text(json.dumps({"lm_translator": {"keys": secret}}), encoding="utf-8")
    with pytest.raises(SystemExit) as caught:
        args = ["run", str(folder), "--config", str(config)]
        pe.main([*args, "--max-requests", "1", "--live"])
    assert secret not in str(caught.value) and caught.value.__suppress_context__

    monkeypatch.setattr("translation_tool.utils.redaction._known_secrets", {secret})
    twice = [{"id": secret, "value": "a"}] * 2
    leaks = [
        json.dumps({"items": twice}),
        json.dumps({"items": [{"id": "0", "value": secret + " &6AIza" + "x" * 35}]}),
    ]
    pe.run(folder, lambda *_: leaks[0], max_requests=1)
    pe.run(folder, lambda *_: leaks[1], max_requests=4)
    written = "".join(p.read_text(encoding="utf-8") for p in folder.glob("*.jsonl"))
    shown = capsys.readouterr()
    assert secret not in written + shown.out + shown.err
    assert "AIza" not in written


def test_the_blind_sheet_only_has_public_fields(tmp_path):
    folder = tmp_path / "eval"
    sample = {**SAMPLES[0], "provider": "x", "api_key": "y", "variants": ["z"]}
    pe.freeze(folder, [sample], "chatgpt", 2, seed=1)
    pe.run(folder, _sender()[0], max_requests=9)
    pe.blind(folder)
    (row,) = json.loads((folder / "blind.json").read_text(encoding="utf-8"))
    assert set(row) == {*pe.PUBLIC_FIELDS, "translations"} - {"answer"}
    assert all(set(item) == {"code", "text"} for item in row["translations"])


def test_blank_replies_count_as_unanswered(tmp_path):
    folder = _frozen(tmp_path)
    pe.run(folder, _sender({"Lead": "  "})[0], max_requests=9)
    pe.blind(folder)
    summary = pe.report(folder, [_ratings(folder, {})])
    new = summary["variants"]["dedicated"]
    assert (new["answered"], new["unanswered"], new["untested"]) == (2, 1, 0)
    assert summary["details"]["dedicated"]["Q3"]["passed"] is False
    assert summary["paired"]["samples"] == 2
    assert summary["paired"]["regressed"] == []


@pytest.mark.parametrize(
    "change", [{"id": 1}, {"id": " "}, {"source": ""}, {"kind": "other"}, {"key": None}]
)
def test_unusable_samples_are_refused_before_freezing(tmp_path, change):
    with pytest.raises(SystemExit, match="第 1 題"):
        pe.freeze(tmp_path / "x", [{**SAMPLES[0], **change}], "chatgpt", 2, seed=1)


def test_ratings_only_fit_the_translations_they_were_made_for(tmp_path):
    folder = _frozen(tmp_path)
    pe.run(folder, _sender()[0], max_requests=1)
    pe.blind(folder)
    ratings = _ratings(folder, {})
    changed = {"Copper Sieve": "銅製篩子", "Lead": "領先"}
    pe.run(folder, _sender(changed)[0], max_requests=9)
    with pytest.raises(SystemExit, match="重新執行 blind"):
        pe.report(folder, [ratings])
    pe.blind(folder)
    with pytest.raises(SystemExit, match="別一輪"):
        pe.report(folder, [ratings])
    again = _ratings(folder, {})
    assert ratings.keys() < again.keys()  # 沒變的譯文沿用原本的代碼
    pe.report(folder, [again])


def test_interrupted_and_failed_requests_stay_in_the_totals(tmp_path):
    folder = _frozen(tmp_path, size=3)

    def interrupted(request, meta):
        raise KeyboardInterrupt

    def unusable(request, meta):
        meta.update(prompt_tokens=100, candidates_tokens=10)
        return "not json"

    with pytest.raises(KeyboardInterrupt):
        pe.run(folder, interrupted, max_requests=9)
    pe.blind(folder)
    summary = pe.report(folder, [_ratings(folder, {})])
    first = next(
        v for v in summary["variants"].values() if v.get("usage", {}).get("attempts")
    )
    assert (first["unanswered"], first["untested"]) == (3, 0)
    assert first["usage"]["input_tokens"] is None
    assert first["usage"]["input_tokens_missing_attempts"] == 1

    pe.run(folder, unusable, max_requests=3)
    pe.run(folder, _sender()[0], max_requests=9)
    pe.blind(folder)
    usage = [
        pe.report(folder, [_ratings(folder, {})])["variants"][v]["usage"]
        for v in pe.VARIANTS
    ]
    assert sum(u["attempts"] for u in usage) == 5
    assert sum(u["failed_attempts"] for u in usage) == 3
    assert sum(u["input_tokens_reported"] for u in usage) == 400
    assert sum(u["system_tokens_estimated_unsent"] for u in usage) == 0


def test_a_half_written_line_does_not_break_the_next_run(tmp_path):
    folder = _frozen(tmp_path)
    pe.run(folder, _sender()[0], max_requests=1)
    for name in ("ledger.jsonl", "results.jsonl"):
        with (folder / name).open("a", encoding="utf-8") as file:
            file.write('{"id": "0')
    send, calls = _sender()
    pe.run(folder, send, max_requests=9)
    assert len(calls) == 3 and len(pe._lines(folder / "ledger.jsonl")) == 5
    pe.blind(folder)
    pe.report(folder, [_ratings(folder, {})])


def test_first_reply_is_judged_the_way_the_product_sees_it(tmp_path):
    """專用提示詞會還原色碼寫法；現行提示詞與必用官方術語則照產品規則退回。"""
    samples = [_sample(1, "&aTest"), _sample(2, "Iron Sword")]
    replies = {"&aTest": "§a測試", "Iron Sword": "鐵製長劍"}
    folder = tmp_path / "eval"
    pe.freeze(folder, samples, "chatgpt", 5, seed=1)

    def send(request, meta):
        items = request["payload"]["items"]
        found = [{"id": i["id"], "value": replies[i["value"]]} for i in items]
        return json.dumps({"items": found})

    pe.run(folder, send, max_requests=9)
    pe.blind(folder)
    details = pe.report(folder, [_ratings(folder, {})])["details"]

    assert details["current"]["Q1"]["product_rejected"]
    assert details["dedicated"]["Q1"]["passed"]
    assert "鐵劍" in str(details["dedicated"]["Q2"]["product_rejected"])


def test_quest_samples_carry_the_format_spec_of_the_product(tmp_path):
    folder = tmp_path / "eval"
    sample = _sample(1, "&aTest %s", kind="ftbquests")
    pe.freeze(folder, [sample], "chatgpt", 5, seed=1)
    for request in json.loads((folder / "requests.json").read_text(encoding="utf-8")):
        assert "format_spec" in request["payload"]["items"][0]


def test_a_folder_with_old_results_cannot_be_frozen_again(tmp_path):
    folder = _frozen(tmp_path)
    pe.run(folder, _sender()[0], max_requests=9)
    (folder / "frozen.json").unlink()
    with pytest.raises(SystemExit, match="新的資料夾"):
        pe.freeze(folder, SAMPLES, "gemini", 2, seed=2)


@pytest.mark.parametrize("change", ["ledger", "seal"])
def test_results_must_match_the_ledger_and_the_frozen_samples(tmp_path, change):
    folder = _frozen(tmp_path)
    pe.run(folder, _sender()[0], max_requests=2)
    if change == "ledger":
        (folder / "ledger.jsonl").unlink()
    else:
        path = folder / "results.jsonl"
        rows = [{**row, "seal": "x"} for row in pe._lines(path)]
        path.write_text("\n".join(map(json.dumps, rows)), encoding="utf-8")
    with pytest.raises(SystemExit, match="新的資料夾"):
        pe.run(folder, lambda *_: pytest.fail("不該送出"), max_requests=9)
    with pytest.raises(SystemExit, match="新的資料夾"):
        pe.blind(folder)


def test_an_edited_blind_sheet_is_refused(tmp_path):
    folder = _frozen(tmp_path)
    pe.run(folder, _sender()[0], max_requests=9)
    pe.blind(folder)
    ratings = _ratings(folder, {})
    sheet = pe._read(folder / "blind.json")
    sheet[0]["translations"][0]["text"] = "改過"
    pe._write(folder / "blind.json", sheet)
    with pytest.raises(SystemExit, match="盲評表有變動"):
        pe.report(folder, [ratings])


def test_only_known_text_fields_are_frozen(tmp_path):
    folder = tmp_path / "eval"
    pe.freeze(folder, [{**SAMPLES[0], "api_key": "y"}], "chatgpt", 2, seed=1)
    assert "api_key" not in (folder / "samples.json").read_text(encoding="utf-8")
    with pytest.raises(SystemExit, match="reference 必須是文字"):
        pe.freeze(tmp_path / "x", [{**SAMPLES[0], "reference": 1}], "chatgpt", 2, 1)
    for text in ("AIza" + "x" * 30, f"§a金鑰§aAIza{'x' * 30}已設定"):
        with pytest.raises(SystemExit, match="answer 含有金鑰") as caught:
            pe.freeze(tmp_path / "x", [{**SAMPLES[0], "answer": text}], "chatgpt", 2, 1)
        assert "AIza" not in str(caught.value) and not (tmp_path / "x").exists()


def test_an_unknown_grade_is_refused_without_showing_it(tmp_path):
    folder = _frozen(tmp_path)
    pe.run(folder, _sender()[0], max_requests=9)
    pe.blind(folder)
    ratings = _ratings(folder, {"鉛": "貼錯的內容"})
    with pytest.raises(SystemExit, match="有 1 筆評等") as caught:
        pe.report(folder, [ratings])
    assert "貼錯的內容" not in str(caught.value)


def test_thinking_tokens_are_part_of_the_output(tmp_path):
    folder = _frozen(tmp_path, size=3)
    send, _ = _sender()

    def thinking(request, meta):
        reply = send(request, meta)
        meta.update(thoughts_tokens=7, prompt_tokens=True)  # 布林不是用量
        return reply

    pe.run(folder, thinking, max_requests=9)
    pe.blind(folder)
    variants = pe.report(folder, [_ratings(folder, {})])["variants"]
    usage = variants["current"]["usage"]
    assert (usage["output_tokens"], usage["thinking_tokens_reported"]) == (17, 7)
    assert usage["input_tokens"] is None


def test_line_separators_inside_a_translation_stay_in_one_row(tmp_path):
    path = tmp_path / "rows.jsonl"
    rows = [{"text": "甲\u2028乙\u2029丙\x85丁"}, {"text": "戊"}]
    for row in rows:
        pe._append(path, row)
    assert pe._lines(path) == rows


def test_a_failure_without_a_message_is_still_a_failure(tmp_path, capsys):
    folder = _frozen(tmp_path)

    def timeout(request, meta):
        raise requests.exceptions.ReadTimeout

    pe.run(folder, timeout, max_requests=1)
    assert "ReadTimeout" in capsys.readouterr().out
    send, calls = _sender()
    pe.run(folder, send, max_requests=2)
    assert calls == [pe._lines(folder / "ledger.jsonl")[0]["id"]]


def test_usage_reported_with_a_failed_reply_is_kept(tmp_path):
    folder = _frozen(tmp_path, size=3)

    def refused(request, meta):
        meta.update(prompt_tokens=100, thoughts_tokens=7, model_reported="demo-001")
        raise RuntimeError("refusal")

    pe.run(folder, refused, max_requests=1)
    pe.blind(folder)
    variants = pe.report(folder, [_ratings(folder, {})])["variants"]
    usage = next(v["usage"] for v in variants.values() if v["usage"]["attempts"])
    assert (usage["input_tokens_reported"], usage["output_tokens_reported"]) == (100, 7)
    assert usage["output_tokens"] is None and usage["models_reported"] == ["demo-001"]


def test_report_waits_for_a_running_command(tmp_path):
    folder = _frozen(tmp_path)
    with pe._only_runner(folder):
        for command in (lambda: pe.blind(folder), lambda: pe.report(folder, [])):
            with pytest.raises(SystemExit, match="另一個指令"):
                command()
