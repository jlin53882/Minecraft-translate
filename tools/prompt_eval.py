"""比較現行與專用提示詞的翻譯品質：凍結題目、逐批送出、盲評、統計成本。

題目檔是 JSON 陣列，每題要有 ``id``、``group``（題組）、``type``（題型）、``kind``
（``lang``／``patchouli``／``ftbquests``／``kubejs``）、``key`` 與 ``source``；可另外提供
``answer``（評分依據）與 ``reference``（既有譯文，會混入盲評）。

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
import random
import re
import statistics
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable
from pathlib import Path
from typing import Any

from translation_tool.core import lm_api_client
from translation_tool.core.lm_batch_budget import (
    estimate_prompt_tokens,
    profile_for_cache_type,
    uses_lang_prompt,
)
from translation_tool.core.lm_config_schema import chatgpt_model_reasoning_effort
from translation_tool.core.lm_format_policy import build_translation_payload
from translation_tool.core.lm_format_retry import quality_issues
from translation_tool.core.lm_translator_main import _structured_response_shape_error
from translation_tool.core.meaning_conflicts import meaning_conflicts
from translation_tool.core.provider_prompts import (
    add_item_keys,
    build_batch_prompt,
    gemini_thinking_level,
)
from translation_tool.utils.config_manager import get_models_config, load_config
from translation_tool.utils.config_schema import SETTINGS_BY_PATH, get_default
from translation_tool.utils.redaction import redact_text

VARIANTS = ("current", "dedicated")
PASSING = ("正確", "可接受")
GRADES = (*PASSING, "輕微問題", "無法判定", "重大錯誤")  # 由好到壞；較嚴評等取後者
NOT_TESTED = "未測"
_CHECKABLE = re.compile(
    r"\d|\b(?:one|two|three|half|double|twice|left|right|north|south|east|west|up|down"
    r"|min(?:imum)?|max(?:imum)?|enable[sd]?|disable[sd]?|increase[sd]?|decrease[sd]?"
    r"|faster|slower|more|less|not|no|unless|without)\b",
    re.IGNORECASE,
)

Sender = Callable[[dict[str, Any], dict[str, Any]], str]


def _read(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _write(path: Path, value: Any) -> None:
    text = json.dumps(value, ensure_ascii=False, indent=1)
    path.write_text(text + "\n", encoding="utf-8", newline="\n")


def _lines(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _append(path: Path, value: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8", newline="\n") as file:
        file.write(json.dumps(value, ensure_ascii=False) + "\n")


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _item(sample: dict[str, Any]) -> dict[str, Any]:
    source = sample["source"]
    return {
        "text": source,
        "source_text": source,
        "path": sample["key"],
        "cache_type": sample["kind"],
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


def freeze(
    folder: Path, samples: list[dict[str, Any]], provider: str, size: int, seed: int
) -> list[dict[str, Any]]:
    """用產品的組裝程式產生兩種提示詞的請求，並記下 SHA-256；已凍結的資料夾不覆寫。"""
    ids = [sample["id"] for sample in samples]
    if not samples or len(set(ids)) != len(ids):
        raise SystemExit("題目檔是空的，或題號重複")
    if (folder / "frozen.json").exists():
        raise SystemExit("這個工作夾已經凍結過；要改題目請換新的資料夾")
    folder.mkdir(parents=True, exist_ok=True)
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
    names = ("samples.json", "requests.json")
    _write(
        folder / "frozen.json",
        {
            "provider": provider,
            "seed": seed,
            "sha256": {name: _digest(folder / name) for name in names},
        },
    )
    return requests


def _check_frozen(folder: Path) -> dict[str, Any]:
    frozen = _read(folder / "frozen.json")
    for name, digest in frozen["sha256"].items():
        if _digest(folder / name) != digest:
            raise SystemExit(f"{name} 在凍結之後被改過")
    return frozen


def _parse_reply(raw: str, payload: dict[str, Any]) -> tuple[dict[str, str], str]:
    """回傳各 id 的譯文與格式問題；題號對不上時整批不採用。"""
    try:
        parsed = json.loads(raw)
    except ValueError:
        return {}, "回覆不是有效的 JSON"
    if problem := _structured_response_shape_error(parsed):
        return {}, problem
    values = {item["id"]: item["value"] for item in parsed["items"]}
    if values.keys() != {item["id"] for item in payload["items"]}:
        return {}, "回覆的題號和請求不同"
    return values, ""


def run(folder: Path, send: Sender, max_requests: int) -> None:
    """逐批送出還沒有結果的請求；送出前先記帳，中斷後不會重算已用次數。"""
    _check_frozen(folder)
    ledger, results = folder / "ledger.jsonl", folder / "results.jsonl"
    done = {row["id"] for row in _lines(results) if not row["problem"]}
    for request in _read(folder / "requests.json"):
        if request["id"] in done:
            continue
        used = len(_lines(ledger))
        if used >= max_requests:
            print(f"已達請求上限 {max_requests} 次，其餘批次未測")
            return
        _append(ledger, {"id": request["id"], "at": time.strftime("%F %T")})
        meta: dict[str, Any] = {}
        started = time.monotonic()
        try:
            values, problem = _parse_reply(send(request, meta), request["payload"])
            failed = False
        except (RuntimeError, OSError, ValueError) as exc:
            values, problem, failed = {}, redact_text(str(exc))[:300], True
        _append(
            results,
            {
                "id": request["id"],
                "values": {
                    sample: values.get(str(index))
                    for index, sample in enumerate(request["samples"])
                },
                "problem": problem,
                "seconds": round(time.monotonic() - started, 2),
                "usage": meta,
            },
        )
        print(request["id"], problem or "完成")
        if failed:
            print("供應商回報錯誤，先停止；排除後重跑會從這一批繼續")
            return


def live_sender(config: dict[str, Any], provider: str) -> Sender:
    """用設定檔裡的登入或金鑰送出請求；關閉連線階段的自動重送，讓帳本次數等於實際次數。"""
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
    keys = [key for key in lm_cfg.get("keys") or [] if str(key).strip()]
    lm_api_client.NETWORK_RETRY_ATTEMPTS = 1

    def send(request: dict[str, Any], meta: dict[str, Any]) -> str:
        effort = None
        if provider == "chatgpt":
            effort = chatgpt_model_reasoning_effort(lm_cfg, model)
        elif request["variant"] == "dedicated":
            effort = gemini_thinking_level(lm_cfg, model)
        meta["model_requested"] = model
        return lm_api_client.call_gemini_requests(
            model_name=model,
            system_prompt=request["system"],
            payload=request["payload"],
            api_key=str(keys[0]) if provider == "gemini" and keys else "",
            temperature=float(lm_cfg.get("temperature", 0.3)),
            max_output_tokens=lm_cfg.get("max_output_tokens"),
            meta_out=meta,
            reasoning_effort=effort,
            profile_id=lm_cfg.get("chatgpt_model_profile_id"),
            provider=provider,
            lm_config=lm_cfg,
        )

    return send


def _outputs(folder: Path) -> dict[tuple[str, str], str | None]:
    """每個（提示詞, 題號）的原始譯文；重跑時以最後一次有效結果為準。"""
    variants = {row["id"]: row["variant"] for row in _read(folder / "requests.json")}
    found: dict[tuple[str, str], str | None] = {}
    for row in _lines(folder / "results.jsonl"):
        for sample, text in row["values"].items():
            if text is not None or (variants[row["id"]], sample) not in found:
                found[variants[row["id"]], sample] = text
    for sample in _read(folder / "samples.json"):
        if sample.get("reference"):
            found["reference", sample["id"]] = sample["reference"]
    return found


def blind(folder: Path) -> int:
    """產生盲評表與對照表；同一題相同的譯文只評一次，表裡不寫來源。"""
    frozen = _check_frozen(folder)
    texts: dict[str, dict[str, list[str]]] = defaultdict(lambda: defaultdict(list))
    for (variant, sample), text in _outputs(folder).items():
        if text is not None:
            texts[sample][text].append(variant)
    rng = random.Random(frozen["seed"] + 1)
    sheet, key = [], {}
    for sample in _read(folder / "samples.json"):
        choices = sorted(texts[sample["id"]])
        rng.shuffle(choices)
        shown = []
        for text in choices:
            code = f"V{len(key) + 1:04}"
            key[code] = {"sample": sample["id"], "variants": texts[sample["id"]][text]}
            shown.append({"code": code, "text": text})
        public = {k: v for k, v in sample.items() if k != "reference"}
        sheet.append({**public, "translations": shown})
    _write(folder / "blind.json", sheet)
    _write(folder / "blind_key.json", key)
    return len(key)


def reversal_check(source: str, text: str) -> str | list[str]:
    """數字、單位與方向的檢查結果；原文沒有可檢查的內容時是「未測」，不是 0。"""
    issues = meaning_conflicts(source, text)
    return issues if issues or _CHECKABLE.search(source) else NOT_TESTED


def _score(
    sample: dict[str, Any], text: str | None, ratings: list[dict[str, Any]]
) -> dict[str, Any]:
    """一筆譯文的三個獨立面向：產品會不會退回、語意評等、人工判定能不能用。"""
    if text is None:
        return {"grade": "未回覆", "passed": False}
    grades = [rating["grade"] for rating in ratings]
    if unknown := set(grades) - set(GRADES):
        raise SystemExit(f"不認得的評等：{'、'.join(sorted(unknown))}")
    rejected = quality_issues(_item(sample), text)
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


def _usage(rows: list[dict[str, Any]], requests: list[dict[str, Any]]) -> dict:
    """回傳的用量加總；任何一批沒有回報就填 None，不用估計值頂替。"""

    def total(name: str) -> int | None:
        values = [row["usage"].get(name) for row in rows]
        return sum(values) if values and None not in values else None

    seconds = sorted(row["seconds"] for row in rows)
    return {
        "batches": len(rows),
        "prompt_tokens_estimated": sum(r["prompt_tokens_estimated"] for r in requests),
        "input_tokens": total("prompt_tokens"),
        "output_tokens": total("candidates_tokens"),
        "seconds_p50": statistics.median(seconds) if seconds else None,
        "seconds_p95": seconds[int(0.95 * (len(seconds) - 1))] if seconds else None,
    }


def report(folder: Path, ratings: list[dict[str, dict[str, Any]]]) -> dict[str, Any]:
    """合併各評審的評分；同題只要有一種提示詞沒有結果，就不列入成對比較。"""
    _check_frozen(folder)
    samples = {sample["id"]: sample for sample in _read(folder / "samples.json")}
    outputs, key = _outputs(folder), _read(folder / "blind_key.json")
    if any(rating.keys() != key.keys() for rating in ratings):
        raise SystemExit("評分檔的代碼和盲評表不同，請確認每一筆都有評")
    codes = {
        (v, row["sample"]): code for code, row in key.items() for v in row["variants"]
    }
    requests, results = (
        _read(folder / "requests.json"),
        _lines(folder / "results.jsonl"),
    )
    scores: dict[str, dict[str, dict]] = {}
    summary: dict[str, Any] = {"judges": len(ratings), "variants": {}}
    for variant in (*VARIANTS, "reference"):
        tested = [s for s in samples if (variant, s) in outputs]
        scores[variant] = {
            s: _score(
                samples[s],
                outputs[variant, s],
                [rating[codes[variant, s]] for rating in ratings]
                if (variant, s) in codes
                else [],
            )
            for s in tested
        }
        rows = scores[variant]
        by_type = defaultdict(Counter)
        for sample, row in rows.items():
            by_type[samples[sample]["type"]][
                "passed" if row["passed"] else "failed"
            ] += 1
        checks = [row.get("reversal", NOT_TESTED) for row in rows.values()]
        ids = {r["id"] for r in requests if r["variant"] == variant}
        summary["variants"][variant] = {
            "tested": len(tested),
            "untested": len(samples) - len(tested),
            "passed": sum(row["passed"] for row in rows.values()),
            "grades": dict(Counter(row["grade"] for row in rows.values())),
            "product_rejected": sum(
                bool(r.get("product_rejected")) for r in rows.values()
            ),
            "unusable": sum(bool(r.get("unusable")) for r in rows.values()),
            "reversal_checked": sum(check != NOT_TESTED for check in checks),
            "reversal_found": sum(isinstance(c, list) and bool(c) for c in checks),
            "by_type": {name: dict(count) for name, count in by_type.items()},
            "usage": _usage(
                [r for r in results if r["id"] in ids and not r["problem"]],
                [r for r in requests if r["id"] in ids],
            ),
        }
    both = scores["current"].keys() & scores["dedicated"].keys()
    old, new = scores["current"], scores["dedicated"]
    summary["paired"] = {
        "samples": len(both),
        "improved": sorted(s for s in both if new[s]["passed"] > old[s]["passed"]),
        "regressed": sorted(s for s in both if new[s]["passed"] < old[s]["passed"]),
    }
    summary["requests_sent"] = len(_lines(folder / "ledger.jsonl"))
    summary["after_product_retry"] = NOT_TESTED  # 這裡只評第一次回覆
    summary["details"] = scores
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
    running = commands.add_parser("run", help="送出請求，可中斷後續跑")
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
        sender = live_sender(load_config(args.config), frozen["provider"])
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
