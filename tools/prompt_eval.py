"""比較現行與專用提示詞的翻譯品質：凍結題目、逐批送出、盲評、統計成本。

題目檔是 JSON 陣列，每題要有文字欄位 ``id``、``group``（題組）、``type``（題型）、``kind``
（``lang``／``patchouli``／``ftbquests``／``kubejs``）、``key`` 與 ``source``；可另外提供
``answer``（評分依據）與 ``reference``（既有譯文，會混入盲評）。其他欄位不保存。

    python -m tools.prompt_eval freeze 工作夾 --samples 題目.json --provider chatgpt
    python -m tools.prompt_eval run 工作夾 --config config.json --max-requests 20 --live
    python -m tools.prompt_eval blind 工作夾
    python -m tools.prompt_eval report 工作夾 評分甲.json 評分乙.json

只有 ``run`` 加上 ``--live`` 才會送出真實請求。工作夾含模組原文與模型回覆，不要提交到 Git。
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import statistics
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from requests.adapters import HTTPAdapter

from translation_tool.core import lm_api_client, openai_codex_client
from translation_tool.core.lm_batch_budget import (
    estimate_prompt_tokens,
    profile_for_cache_type,
    uses_lang_prompt,
)
from translation_tool.core.lm_config_schema import chatgpt_model_reasoning_effort
from translation_tool.core.lm_format_policy import (
    build_translation_payload,
    restore_marker_style,
    with_fragment_edges,
)
from translation_tool.core.lm_format_retry import quality_issues
from translation_tool.core.lm_translator_main import (
    _is_truncated_response,
    _parse_batch_reply,
)
from translation_tool.core.meaning_conflicts import can_compare, meaning_conflicts
from translation_tool.core.official_locale import terminology_issues
from translation_tool.core.provider_prompts import (
    add_item_keys,
    build_batch_prompt,
    gemini_thinking_level,
    required_terms,
)
from translation_tool.utils.config_manager import (
    CONFIG_OK,
    config_file_status,
    get_models_config,
    load_config,
)
from translation_tool.utils.config_schema import (
    LEGACY_API_KEY_PLACEHOLDERS,
    SETTINGS_BY_PATH,
    get_default,
)
from translation_tool.utils.redaction import redact_secrets, redact_text

VARIANTS = ("current", "dedicated")
PASSING = ("正確", "可接受")
GRADES = (*PASSING, "輕微問題", "無法判定", "重大錯誤")  # 由好到壞；較嚴評等取後者
NOT_TESTED = "未測"
FROZEN_FILES = ("samples.json", "requests.json")
_ARTIFACTS = (
    *("frozen.json", *FROZEN_FILES, "ledger.jsonl", "results.jsonl"),
    *("blind.json", "blind_key.json", "report.json"),
)
PUBLIC_FIELDS = ("id", "group", "type", "kind", "key", "source", "answer")
_REQUIRED = ("id", "group", "type", "kind", "key", "source")
_OPTIONAL = ("answer", "reference")
# 題目的種類對應產品條目的種類；決定附給模型的格式規格
_KINDS = {
    "lang": "lang",
    "patchouli": "patchouli",
    "ftbquests": "ftb_quests",
    "kubejs": "kubejs_lang",
}
_USAGE_FIELDS = ("prompt_tokens", "candidates_tokens", "thoughts_tokens")

Sender = Callable[[dict[str, Any], dict[str, Any]], str]


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, value: Any) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=1)
    path.write_text(text + "\n", encoding="utf-8", newline="\n")


def _lines(path: Path) -> list[dict[str, Any]]:
    """逐行讀取；寫到一半被中斷的殘缺行以空物件代表，帳本仍算一次。"""
    if not path.is_file():
        return []
    rows = []
    # 只按實體換行分隔：譯文可能含 U+2028 這類 splitlines 也會切開的字元
    for line in path.read_bytes().split(b"\n"):
        if not line.strip():
            continue
        try:
            rows.append(json.loads(line.decode("utf-8", "replace")))
        except ValueError:
            rows.append({})
    return rows


def _append(path: Path, value: dict[str, Any]) -> None:
    line = json.dumps(value, ensure_ascii=False) + "\n"
    with path.open("a+b") as file:
        if file.seek(0, os.SEEK_END):
            file.seek(-1, os.SEEK_END)
            if file.read(1) != b"\n":
                line = "\n" + line  # 上次寫到一半：另起一行，不和殘缺內容黏在一起
        file.write(line.encode("utf-8"))


@contextmanager
def _only_runner(folder: Path) -> Iterator[None]:
    """同一個工作夾一次只能有一個指令：避免重複計次，或統計到一半資料又變了。"""
    with (folder / "run.lock").open("a+b") as handle:
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise SystemExit("這個工作夾正由另一個指令使用") from None
        try:
            yield
        finally:
            if os.name == "nt":
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _item(sample: dict[str, Any]) -> dict[str, Any]:
    source = sample["source"]
    return {
        "text": source,
        "source_text": source,
        "path": sample["key"],
        "cache_type": sample["kind"],
        "_kind": _KINDS[sample["kind"]],
    }


def _batches(samples: list[dict[str, Any]], size: int, seed: int) -> list[list[dict]]:
    """同題組、同格式的題目固定順序切批；兩種提示詞共用同一份切法。"""
    groups: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for sample in samples:
        groups[sample["group"], sample["kind"]].append(sample)
    rng = random.Random(seed)
    batches = []
    for key in sorted(groups):
        rng.shuffle(groups[key])
        batches += [
            groups[key][at : at + size] for at in range(0, len(groups[key]), size)
        ]
    rng.shuffle(batches)
    return batches


def _check_samples(samples: list[dict[str, Any]]) -> None:
    if not samples:
        raise SystemExit("題目檔是空的")
    for number, sample in enumerate(samples, 1):
        for name in _REQUIRED:
            value = sample.get(name)
            if not isinstance(value, str) or not value.strip():
                raise SystemExit(f"第 {number} 題的 {name} 必須是有內容的文字")
        for name in _OPTIONAL:
            if not isinstance(sample.get(name, ""), str):
                raise SystemExit(f"第 {number} 題的 {name} 必須是文字")
        for name in (*_REQUIRED, *_OPTIONAL):
            if redact_secrets(sample.get(name, "")) != sample.get(name, ""):
                raise SystemExit(f"第 {number} 題的 {name} 含有金鑰，請先移除")
        if sample["kind"] not in _KINDS:
            raise SystemExit(f"第 {number} 題的 kind 必須是 {'、'.join(_KINDS)}")
    if len({sample["id"] for sample in samples}) != len(samples):
        raise SystemExit("題號重複")


def freeze(
    folder: Path, samples: list[dict[str, Any]], provider: str, size: int, seed: int
) -> list[dict[str, Any]]:
    """用產品的組裝程式產生兩種提示詞的請求，並記下 SHA-256；已凍結的資料夾不覆寫。"""
    _check_samples(samples)
    folder.mkdir(parents=True, exist_ok=True)
    with _only_runner(folder):
        return _freeze(folder, samples, provider, size, seed)


def _freeze(
    folder: Path, samples: list[dict[str, Any]], provider: str, size: int, seed: int
) -> list[dict[str, Any]]:
    if any((folder / name).exists() for name in _ARTIFACTS):
        raise SystemExit("這個工作夾已經凍結過或留有評測檔案；請換新的資料夾")
    fields = (*_REQUIRED, *_OPTIONAL)
    samples = [{f: sample[f] for f in fields if f in sample} for sample in samples]
    requests = []
    for number, batch in enumerate(_batches(samples, size, seed), 1):
        items = [_item(sample) for sample in batch]
        profile = profile_for_cache_type(batch[0]["kind"])
        name = "lang" if uses_lang_prompt(profile) else "patchouli"
        prompt = get_default(f"lm_translator.{name}_system_prompt")
        order = VARIANTS if number % 2 else VARIANTS[::-1]
        for variant in order:
            dedicated = provider if variant == "dedicated" else None
            payload = build_translation_payload(items)
            if dedicated == "gemini":
                add_item_keys(payload, items)
            system = build_batch_prompt(
                prompt,
                items,
                provider=dedicated,
                profile=profile,
                include_moddb_reviewed=False,
            )
            requests.append(
                {
                    "id": f"{number:03}-{variant}",
                    "variant": variant,
                    "samples": [sample["id"] for sample in batch],
                    "system": system,
                    "payload": payload,
                    "prompt_tokens_estimated": estimate_prompt_tokens(system),
                }
            )
    _write(folder / "samples.json", samples)
    _write(folder / "requests.json", requests)
    frozen = {
        "provider": provider,
        "seed": seed,
        "sha256": {name: _digest(folder / name) for name in FROZEN_FILES},
    }
    _write(folder / "frozen.json", {**frozen, "seal": _seal(frozen)})
    return requests


def _seal(frozen: dict[str, Any]) -> str:
    """凍結紀錄本身的摘要；任何欄位事後改過或多出來就對不上。"""
    fields = {name: value for name, value in frozen.items() if name != "seal"}
    text = json.dumps(fields, ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _check_frozen(folder: Path) -> dict[str, Any]:
    frozen = _read(folder / "frozen.json")
    if (
        frozen.get("seal") != _seal(frozen)
        or tuple(frozen["sha256"]) != FROZEN_FILES
        or frozen["provider"] not in ("gemini", "chatgpt")
    ):
        raise SystemExit("frozen.json 在凍結之後被改過")
    for name in FROZEN_FILES:
        if _digest(folder / name) != frozen["sha256"][name]:
            raise SystemExit(f"{name} 在凍結之後被改過")
    return frozen


def _history(
    folder: Path, frozen: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """讀取帳本與結果，確認都屬於這次凍結的題目，而且每筆結果都有對應的記帳。"""
    ledger = _lines(folder / "ledger.jsonl")
    results = [row for row in _lines(folder / "results.jsonl") if row]
    rows = [*filter(None, ledger), *results]
    if any(row.get("seal") != frozen["seal"] for row in rows):
        raise SystemExit("帳本或結果屬於另一次凍結的題目；請換新的資料夾")
    sent = {(row.get("attempt"), row.get("id")) for row in ledger}
    if not all((row.get("attempt"), row.get("id")) in sent for row in results):
        raise SystemExit("帳本缺少部分結果的紀錄，無法確認已用次數；請換新的資料夾")
    return ledger, results


def _parse_reply(
    raw: str | None, payload: dict[str, Any]
) -> tuple[dict[str, str], str]:
    """用產品的解析方式取出各 id 的譯文；題號對不上或全部空白時整批不採用。"""
    if not isinstance(raw, str):
        return {}, "回覆不是文字"
    if _is_truncated_response(raw):
        return {}, "回覆不是完整的 JSON"
    parsed, problem = _parse_batch_reply(raw, False)
    if problem:
        return {}, problem
    values = {item["id"]: item["value"] for item in parsed["items"]}
    if values.keys() != {item["id"] for item in payload["items"]}:
        return {}, "回覆的題號和請求不同"
    if not any(value.strip() for value in values.values()):
        return {}, "回覆的譯文全部空白"
    return values, ""


def run(folder: Path, send: Sender, max_requests: int) -> None:
    """逐批送出還沒有結果的請求；送出前先記帳，中斷後不會重算已用次數。"""
    with _only_runner(folder):
        _run(folder, send, max_requests)


def _run(folder: Path, send: Sender, max_requests: int) -> None:
    frozen = _check_frozen(folder)
    ledger, results = _history(folder, frozen)
    done = {row["id"] for row in results if not row["problem"]}
    used = len(ledger)
    for request in _read(folder / "requests.json"):
        if request["id"] in done:
            continue
        if used >= max_requests:
            print(f"已達請求上限 {max_requests} 次，其餘批次未測")
            return
        if _check_frozen(folder) != frozen:
            raise SystemExit("凍結的內容在執行途中改變，已停止")
        used += 1
        mark = {"id": request["id"], "attempt": used, "seal": frozen["seal"]}
        _append(folder / "ledger.jsonl", {**mark, "at": time.strftime("%F %T")})
        meta: dict[str, Any] = {}
        started = time.monotonic()
        try:
            raw, failed = send(request, meta), False
        except (RuntimeError, OSError, ValueError, TypeError) as exc:
            values, failed = {}, True
            problem = f"{type(exc).__name__}：{redact_text(str(exc))[:300]}"
        else:
            values, problem = _parse_reply(raw, request["payload"])
            problem = redact_text(problem)[:300]
        _append(
            folder / "results.jsonl",
            {
                **mark,
                "values": {
                    sample: _safe_value(values.get(str(index)))
                    for index, sample in enumerate(request["samples"])
                },
                "problem": problem,
                "seconds": round(time.monotonic() - started, 2),
                "usage": {name: _count(meta.get(name)) for name in _USAGE_FIELDS},
                "model_requested": redact_secrets(meta.get("model_requested") or ""),
                "model_reported": redact_secrets(meta.get("model_reported") or ""),
            },
        )
        print(request["id"], problem or "完成")
        if failed:
            print("供應商回報錯誤，先停止；排除後重跑會從這一批繼續")
            return


def _count(value: Any) -> int | None:
    """供應商回報的用量；不是非負整數就當成沒有回報。"""
    return value if type(value) is int and value >= 0 else None


def _safe_value(text: str | None) -> str | None:
    """空白譯文等於沒有回覆；回覆裡若夾帶金鑰就遮蔽。"""
    return redact_secrets(text) if text is not None and text.strip() else None


@contextmanager
def single_transport() -> Iterator[None]:
    """一次送出只准一個 HTTP 請求：重試、重新導向、換登入與之後的重送都會被擋下。

    這些請求不經過帳本；不擋下來，實際次數會超過 ``--max-requests``。
    """
    attempts = lm_api_client.NETWORK_RETRY_ATTEMPTS
    send = HTTPAdapter.send
    used = False

    def once(*args: Any, **kwargs: Any) -> Any:
        nonlocal used
        if used:
            raise RuntimeError(
                "這一次還需要第二個請求（登入更新、重新導向或重送），已擋下；"
                "登入過期時請先在程式裡重新整理帳號，再重跑"
            )
        used = True
        return send(*args, **kwargs)

    lm_api_client.NETWORK_RETRY_ATTEMPTS = 1
    HTTPAdapter.send = once
    try:
        yield
    finally:
        lm_api_client.NETWORK_RETRY_ATTEMPTS = attempts
        HTTPAdapter.send = send


def _load_live_config(path: Path) -> dict[str, Any]:
    """讀取設定檔；錯誤訊息可能含有填錯位置的金鑰，只回報種類。

    產品讀不到設定檔時會改用預設值；評測不行，否則送出的不是使用者指定的設定。
    """
    path = path.resolve()
    if (status := config_file_status(path)) != CONFIG_OK:
        raise SystemExit(f"設定檔無法使用（{status}）：{path.name}")
    try:
        return load_config(path)
    except (OSError, ValueError, TypeError, RuntimeError, AttributeError) as exc:
        kind = type(exc).__name__
        raise SystemExit(f"設定檔無法使用（{kind}），請先用程式的設定頁檢查") from None


def live_sender(config: dict[str, Any], provider: str) -> Sender:
    """用設定檔裡的登入或金鑰送出請求；每次最多一個 HTTP 請求，不會超過帳本次數。"""
    lm_cfg = {
        **config.get("lm_translator", {}),
        "provider": provider,
        f"{provider}_prompt_strategy": SETTINGS_BY_PATH[
            f"lm_translator.{provider}_prompt_strategy"
        ].choices[-1],
    }
    if provider == "chatgpt":
        model = str(lm_cfg.get("chatgpt_model") or "").strip()
    else:
        models = get_models_config({"lm_translator": lm_cfg})
        model = next((name for name, item in models.items() if item["enabled"]), "")
    if not model:
        raise SystemExit("設定檔沒有選擇模型")
    keys = lm_cfg.get("keys") if isinstance(lm_cfg.get("keys"), list) else []
    keys = [k.strip() for k in keys or [] if isinstance(k, str)]
    keys = [k for k in keys if k and k not in LEGACY_API_KEY_PLACEHOLDERS]
    if provider == "gemini" and not keys:
        raise SystemExit("設定檔沒有 Gemini 金鑰")
    try:
        temperature = float(lm_cfg.get("temperature", 0.3))
        timeout = lm_api_client._request_timeout(lm_cfg)
    except (TypeError, ValueError, AttributeError):
        raise SystemExit(
            "設定檔的 temperature 或 rate_limit.timeout 不是數字"
        ) from None
    if timeout <= 0 or not math.isfinite(temperature):
        raise SystemExit("設定檔的 temperature 或 rate_limit.timeout 超出可用範圍")
    profile_id = lm_cfg.get("chatgpt_model_profile_id")
    if provider == "chatgpt":
        try:  # 開始記帳之前先確認登入；快過期的登入在這裡更新，不占請求次數
            openai_codex_client.get_chatgpt_access_token(profile_id=profile_id)
        except (RuntimeError, OSError, ValueError) as exc:
            raise SystemExit(f"ChatGPT 登入無法使用：{redact_text(str(exc))}") from None

    def send(request: dict[str, Any], meta: dict[str, Any]) -> str:
        effort = None
        if provider == "chatgpt":
            effort = chatgpt_model_reasoning_effort(lm_cfg, model)
        elif request["variant"] == "dedicated":
            effort = gemini_thinking_level(lm_cfg, model)
        meta["model_requested"] = model
        with single_transport():
            return lm_api_client.call_gemini_requests(
                model_name=model,
                system_prompt=request["system"],
                payload=request["payload"],
                api_key=keys[0] if provider == "gemini" else "",
                temperature=temperature,
                max_output_tokens=lm_cfg.get("max_output_tokens"),
                meta_out=meta,
                reasoning_effort=effort,
                profile_id=profile_id,
                provider=provider,
                lm_config=lm_cfg,
            )

    return send


def _first_reply(sample: dict[str, Any], variant: str, text: str) -> str:
    """套用產品收到第一次回覆後的整理：專用提示詞還原格式記號、補回片段空白。"""
    if variant == "dedicated":
        text = restore_marker_style(sample["source"], text)
    return with_fragment_edges(_item(sample), text)


def _outputs(folder: Path, frozen: dict[str, Any]) -> dict[tuple[str, str], str | None]:
    """每個（提示詞, 題號）的譯文；送出過但沒有有效譯文的是 ``None``，沒送出的不列。"""
    samples = {sample["id"]: sample for sample in _read(folder / "samples.json")}
    requests = {row["id"]: row for row in _read(folder / "requests.json")}
    found: dict[tuple[str, str], str | None] = {}
    ledger, results = _history(folder, frozen)
    for row in ledger:
        if request := requests.get(row.get("id")):
            for sample in request["samples"]:
                found[request["variant"], sample] = None
    for row in results:
        variant = requests[row["id"]]["variant"]
        for sample, text in row["values"].items():
            if text is not None:
                found[variant, sample] = _first_reply(samples[sample], variant, text)
    for name, sample in samples.items():
        reference = sample.get("reference")
        if isinstance(reference, str) and reference.strip():
            found["reference", name] = reference
    return found


def _blind_key(
    frozen: dict[str, Any], outputs: dict[tuple[str, str], str | None]
) -> dict[str, dict[str, Any]]:
    """代碼由題號與譯文內容算出：譯文變了代碼就不同，舊的評分不會套到新的譯文。"""
    key: dict[str, dict[str, Any]] = {}
    for (variant, sample), text in outputs.items():
        if text is None:
            continue
        seed = json.dumps([frozen["seal"], sample, text], ensure_ascii=False)
        code = "V" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:12]
        row = key.setdefault(code, {"sample": sample, "text": text, "variants": []})
        row["variants"].append(variant)
    return key


def _blind_sheet(folder: Path, key: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    """給評審看的內容；同一題相同的譯文只列一次，不寫來源。"""
    shown: dict[str, list[dict[str, str]]] = defaultdict(list)
    for code in sorted(key):  # 依代碼排序，順序和來源無關
        row = key[code]
        shown[row["sample"]].append({"code": code, "text": row["text"]})
    return [
        {
            **{name: sample[name] for name in PUBLIC_FIELDS if name in sample},
            "translations": shown[sample["id"]],
        }
        for sample in _read(folder / "samples.json")
    ]


def blind(folder: Path) -> int:
    """產生盲評表與對照表。"""
    with _only_runner(folder):
        return _blind(folder)


def _blind(folder: Path) -> int:
    frozen = _check_frozen(folder)
    key = _blind_key(frozen, _outputs(folder, frozen))
    _write(folder / "blind.json", _blind_sheet(folder, key))
    _write(folder / "blind_key.json", key)
    return len(key)


def reversal_check(source: str, text: str) -> str | list[str]:
    """數字、單位與方向的檢查結果；原文沒有可檢查的內容時是「未測」，不是 0。"""
    issues = meaning_conflicts(source, text)
    return issues if issues or can_compare(source, text) else NOT_TESTED


def _product_rejections(
    sample: dict[str, Any], variant: str, provider: str, text: str
) -> list[str]:
    """產品收到第一次回覆後會要求重送的格式、數字方向與術語問題。"""
    item = _item(sample)
    optional = variant == "dedicated" and provider == "gemini"
    terms = required_terms(
        item, official_required=not optional, include_moddb_reviewed=False
    )
    return [*quality_issues(item, text), *terminology_issues(item, text, terms=terms)]


def _score(
    sample: dict[str, Any],
    text: str | None,
    ratings: list[dict[str, Any]],
    rejected: list[str],
) -> dict[str, Any]:
    """一筆譯文的三個獨立面向：產品會不會退回、語意評等、人工判定能不能用。"""
    if text is None:
        return {"grade": "未回覆", "passed": False}
    grades = [rating["grade"] for rating in ratings]
    grade = max(grades, key=GRADES.index)
    unusable = any(rating.get("unusable") for rating in ratings)
    return {
        "grade": grade,
        "grades": grades,
        "product_rejected": rejected,
        "unusable": unusable,
        "reversal": reversal_check(sample["source"], text),
        "passed": grade in PASSING and not rejected and not unusable,
    }


def _usage(folder: Path, frozen: dict[str, Any], variant: str) -> dict[str, Any]:
    """實際送出的每一次都算，含失敗與重送；有任何一次沒有回報用量，總數就填 None。"""
    requests = {
        row["id"]: row["prompt_tokens_estimated"]
        for row in _read(folder / "requests.json")
        if row["variant"] == variant
    }
    ledger, results = _history(folder, frozen)
    sent = [row["id"] for row in ledger if row.get("id") in requests]
    rows = [row for row in results if row["id"] in requests]
    usage: dict[str, Any] = {
        **{
            f"models_{kind}": sorted(
                {row[f"model_{kind}"] for row in rows if row[f"model_{kind}"]}
            )
            for kind in ("requested", "reported")
        },
        "attempts": len(sent),
        "failed_attempts": len(sent) - sum(not row["problem"] for row in rows),
        "system_tokens_estimated_sent": sum(requests[name] for name in sent),
        "system_tokens_estimated_unsent": sum(
            tokens for name, tokens in requests.items() if name not in sent
        ),
    }
    # 產品把思考用量從譯文用量拆開；輸出總量是兩者相加
    usage["thinking_tokens_reported"] = sum(
        row["usage"]["thoughts_tokens"] or 0 for row in rows
    )
    for name, label in (
        ("prompt_tokens", "input_tokens"),
        ("candidates_tokens", "output_tokens"),
    ):
        values = [row["usage"][name] for row in rows]
        known = [value for value in values if value is not None]
        missing = len(sent) - len(known)
        total = sum(known)
        if label == "output_tokens":
            total += usage["thinking_tokens_reported"]
        usage[label] = total if sent and not missing else None
        usage[f"{label}_reported"] = total
        usage[f"{label}_missing_attempts"] = missing
    seconds = sorted(row["seconds"] for row in rows if not row["problem"])
    usage["seconds_p50"] = statistics.median(seconds) if seconds else None
    usage["seconds_p95"] = (
        seconds[math.ceil(0.95 * len(seconds)) - 1] if seconds else None
    )
    return usage


def _check_ratings(
    ratings: list[dict[str, dict[str, Any]]], key: dict[str, dict[str, Any]]
) -> None:
    for rating in ratings:
        if rating.keys() != key.keys():
            raise SystemExit(
                "評分檔的代碼和目前的盲評表不同：可能漏評，或是別一輪的評分"
            )
        unknown = sum(row.get("grade") not in GRADES for row in rating.values())
        if unknown:  # 不印出內容：填錯位置的可能是金鑰
            raise SystemExit(f"有 {unknown} 筆評等不是：{'、'.join(GRADES)}")
        if any(type(row.get("unusable", False)) is not bool for row in rating.values()):
            raise SystemExit("unusable 必須是 true 或 false")


def _summarize(
    samples: dict[str, dict[str, Any]], rows: dict[str, dict[str, Any]]
) -> dict[str, Any]:
    by_type: dict[str, Counter[str]] = defaultdict(Counter)
    for sample, row in rows.items():
        by_type[samples[sample]["type"]]["passed" if row["passed"] else "failed"] += 1
    checks = [row.get("reversal", NOT_TESTED) for row in rows.values()]
    unanswered = sum(row["grade"] == "未回覆" for row in rows.values())
    return {
        "answered": len(rows) - unanswered,
        "unanswered": unanswered,
        "untested": len(samples) - len(rows),
        "passed": sum(row["passed"] for row in rows.values()),
        "grades": dict(Counter(row["grade"] for row in rows.values())),
        "product_rejected": sum(bool(r.get("product_rejected")) for r in rows.values()),
        "unusable": sum(bool(r.get("unusable")) for r in rows.values()),
        "reversal_checked": sum(check != NOT_TESTED for check in checks),
        "reversal_found": sum(isinstance(c, list) and bool(c) for c in checks),
        "by_type": {name: dict(count) for name, count in by_type.items()},
    }


def report(folder: Path, ratings: list[dict[str, dict[str, Any]]]) -> dict[str, Any]:
    """合併各評審的評分；兩種提示詞都有有效譯文的題目才列入成對比較。"""
    with _only_runner(folder):
        return _report(folder, ratings)


def _report(folder: Path, ratings: list[dict[str, dict[str, Any]]]) -> dict[str, Any]:
    frozen = _check_frozen(folder)
    samples = {sample["id"]: sample for sample in _read(folder / "samples.json")}
    outputs = _outputs(folder, frozen)
    key = _blind_key(frozen, outputs)
    shown = _read(folder / "blind.json"), _read(folder / "blind_key.json")
    if shown != (_blind_sheet(folder, key), key):
        raise SystemExit(
            "產生盲評表之後結果或盲評表有變動，請重新執行 blind 並補評新的代碼"
        )
    _check_ratings(ratings, key)
    codes = {
        (v, row["sample"]): code for code, row in key.items() for v in row["variants"]
    }
    scores: dict[str, dict[str, dict]] = {name: {} for name in (*VARIANTS, "reference")}
    for (variant, name), text in outputs.items():
        rejected, given = [], []
        if text is not None:
            rejected = _product_rejections(
                samples[name], variant, frozen["provider"], text
            )
            given = [rating[codes[variant, name]] for rating in ratings]
        scores[variant][name] = _score(samples[name], text, given, rejected)
    variants = {name: _summarize(samples, rows) for name, rows in scores.items()}
    for name in VARIANTS:
        variants[name]["usage"] = _usage(folder, frozen, name)
    old, new = (scores[name] for name in VARIANTS)
    both = [
        name
        for name in samples
        if outputs.get(("current", name)) and outputs.get(("dedicated", name))
    ]
    summary = {
        "judges": len(ratings),
        "variants": variants,
        "paired": {
            "samples": len(both),
            "improved": [s for s in both if new[s]["passed"] > old[s]["passed"]],
            "regressed": [s for s in both if new[s]["passed"] < old[s]["passed"]],
        },
        "requests_attempted": len(_history(folder, frozen)[0]),
        "after_product_retry": NOT_TESTED,  # 這裡只評第一次回覆
        "details": scores,
    }
    _write(folder / "report.json", summary)
    return summary


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    commands = parser.add_subparsers(dest="command", required=True)
    freezing = commands.add_parser("freeze", help="產生並凍結請求")
    freezing.add_argument("folder", type=Path)
    freezing.add_argument("--samples", type=Path, required=True)
    freezing.add_argument("--provider", choices=("gemini", "chatgpt"), required=True)
    freezing.add_argument("--batch-size", type=int, default=10)
    freezing.add_argument("--seed", type=int, default=1)
    running = commands.add_parser(
        "run", help="送出請求，可中斷後續跑", allow_abbrev=False
    )
    running.add_argument("folder", type=Path)
    running.add_argument("--config", type=Path, required=True)
    running.add_argument("--max-requests", type=int, required=True)
    running.add_argument("--live", action="store_true", help="確認要送出真實請求")
    commands.add_parser("blind", help="產生盲評表").add_argument("folder", type=Path)
    reporting = commands.add_parser("report", help="合併評分並統計")
    reporting.add_argument("folder", type=Path)
    reporting.add_argument("ratings", type=Path, nargs="+")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    if args.command == "freeze":
        if args.batch_size < 1:
            raise SystemExit("--batch-size 必須大於 0")
        requests = freeze(
            args.folder, _read(args.samples), args.provider, args.batch_size, args.seed
        )
        print(f"已凍結 {len(requests)} 個請求")
    elif args.command == "run":
        frozen = _check_frozen(args.folder)
        if not args.live:
            left = len(_read(args.folder / "requests.json"))
            print(f"共 {left} 個請求；沒有加 --live，不會送出")
            return 0
        sender = live_sender(_load_live_config(args.config), frozen["provider"])
        run(args.folder, sender, args.max_requests)
    elif args.command == "blind":
        print(
            f"盲評表共 {blind(args.folder)} 筆不同譯文；評分完成前不要看 blind_key.json"
        )
    else:
        summary = report(args.folder, [_read(path) for path in args.ratings])
        summary.pop("details")
        print(json.dumps(summary, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())
