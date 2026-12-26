"""translation_tool/plugins/ftbquests/ftbquests_snbt_extractor.py 模組。

用途：提供本檔案定義的功能與流程，供專案其他模組呼叫。
維護注意：本檔案的函式 docstring 用於維護說明，不代表行為變更。
"""

# ftbquests_snbt_extractor.py
# FTB Quests SNBT 抽取工具
import json
import os
import re
from itertools import islice
from typing import Any

import ftb_snbt_lib as snbt
from ftb_snbt_lib.tag import Compound, List

from translation_tool.utils.log_unit import (
    log_error,
    log_info,
    log_warning,
)

# =========================
# 語系設定
# =========================
LANG_WHITELIST = ["en_us", "zh_cn", "zh_tw"]
LANG_PRIORITY = {lang: i for i, lang in enumerate(LANG_WHITELIST)}

# 只解析語言字串 key
LANG_KEY_SUFFIX = (".title", ".quest_desc", ".quest_subtitle", ".chapter_subtitle")


def is_lang_key_ref(val: str):
    """判斷是否為 FTB 語系參考（{ftbquests.xxx} 格式）。"""
    return bool(re.match(r"^\{ftbquests\.", val))


def is_lang_key_ref_like(val: str) -> bool:
    """
    過濾純引用格式：
    - {atm9.quest.create.desc.belts.1}
    - {atm9.quest.create.desc.belts.1}\n{atm9.quest.create.desc.belts.2}
    """
    if not isinstance(val, str):
        return False
    s = val.strip()
    if not s:
        return False
    return bool(re.fullmatch(r"\{[^{}]+\}(?:\n\{[^{}]+\})*", s))


def is_extractable_line(s: str) -> bool:
    """清單內的一行是否要送去翻譯。

    空行、語系鍵引用（``{atm9.quest.x}``）與 ``{image:...}``／``{@pagebreak}`` 這類純標記行
    不抽取；寫回時這些行必須留在原位（見 ``merge_translated_lines``）。
    """
    return bool(s) and not is_lang_key_ref(s) and not is_lang_key_ref_like(s)


def merge_translated_lines(template: list[Any], parts: list[str]) -> list[str]:
    """把翻譯後的各行放回模板清單中「可抽取」的位置，其餘行（空行、圖片、換頁、引用）原樣保留。

    清單的一格本身可以含換行；抽取時各格以換行接成一段，這裡依每格原本的行數分回去。
    ``parts`` 行數必須與可抽取行數相同；不一致時保留原模板，避免翻譯服務的
    換行差異意外刪除空白、圖片或頁面結構。
    """
    slots = [
        i
        for i, e in enumerate(template)
        if isinstance(e, snbt.String) and is_extractable_line(str(e))
    ]
    merged: list[str] = [str(e) for e in template]
    if not slots:
        return merged
    heights = [merged[slot].count("\n") + 1 for slot in slots]
    lines = "\n".join(parts).split("\n")
    if len(lines) == sum(heights):
        rest = iter(lines)
        parts = ["\n".join(islice(rest, height)) for height in heights]
    elif len(parts) != len(slots) or len(lines) == len(parts):
        return merged
    for slot, part in zip(slots, parts):
        merged[slot] = part
    return merged


TAG_CONDITION_PATTERN = re.compile(
    r"^\s*(any\s+of|any|all|no)\s*#",
    re.IGNORECASE,
)


def is_tag_condition_text(s: str) -> bool:
    """
    判斷是否為 FTB tag 條件文字，例如：
    - Any #minecraft:logs
    - Any#forge:ingots/iron
    - All #forge:ores
    """
    return bool(TAG_CONDITION_PATTERN.match(s))


def walk_snbt_file(path: str) -> Compound | None:
    """讀取 SNBT 檔案（嚴格解析；失敗回傳 None）。"""
    try:
        with open(path, "r", encoding="utf-8") as f:
            return snbt.load(f)
    except Exception as e:  # noqa: BLE001 - 錯誤已記錄或回報給呼叫端，不中斷整批流程
        log_error(f"❌ SNBT 解析失敗: {path} -> {e!r}")
        return None


MAX_TRAILING_BRACES_DROPPED = 3


def _loads_or_none(text: str) -> Compound | None:
    try:
        return snbt.loads(text)
    except Exception:  # noqa: BLE001 - 容錯嘗試：解析失敗代表這個候選不成立
        return None


def walk_snbt_file_tolerant(path: str) -> tuple[Compound | None, int]:
    """讀取 SNBT；只在「結尾多餘的 ``}``」時於記憶體容錯，回傳 ``(資料, 去掉的 } 數)``。

    先嚴格解析；失敗時逐一去掉結尾的 ``}``（最多 ``MAX_TRAILING_BRACES_DROPPED`` 個），
    只接受去掉後確實能解析的結果，不猜測其他損壞。檔案本身不會被修改。
    都失敗時與 :func:`walk_snbt_file` 一樣記錄錯誤並回傳 ``(None, 0)``。
    """
    try:
        with open(path, "r", encoding="utf-8") as f:
            text = f.read()
        first_error: Exception | None = None
        try:
            return snbt.loads(text), 0
        except Exception as e:  # noqa: BLE001 - 先嚴格解析，失敗才嘗試容錯
            first_error = e
        stripped = text.rstrip()
        for dropped in range(1, MAX_TRAILING_BRACES_DROPPED + 1):
            if not stripped.endswith("}"):
                break
            stripped = stripped[:-1].rstrip()
            data = _loads_or_none(stripped)
            if data is None:
                continue
            log_warning(
                f"⚠️ SNBT 結尾多了 {dropped} 個 }}，已自動容錯，不影響匯入；"
                f"輸出時會產生括號平衡的檔案（原檔未修改）: {path}"
            )
            return data, dropped
        raise first_error
    except Exception as e:  # noqa: BLE001 - 錯誤已記錄或回報給呼叫端，不中斷整批流程
        log_error(f"❌ SNBT 解析失敗: {path} -> {e!r}")
        return None, 0


# =========================
# lang/*.snbt 抽取
# =========================
def extract_lang_file(filename: str, root: Compound) -> dict:
    """從 SNBT 檔案抽取語系翻譯項目。"""
    out = {}

    for key, val in root.items():
        if any(key.endswith(s) for s in LANG_KEY_SUFFIX):
            if isinstance(val, snbt.String):
                raw = str(val)
                if (
                    raw
                    and not is_lang_key_ref(raw)
                    and not is_lang_key_ref_like(raw)
                    and not is_tag_condition_text(raw)
                ):
                    out[f"{filename}|{key}"] = raw

            elif isinstance(val, List):
                texts = []
                for e in val:
                    if isinstance(e, snbt.String):
                        s = str(e)
                        if is_extractable_line(s):
                            texts.append(s)

                if texts:
                    out[f"{filename}|{key}"] = "\n".join(texts)

    return out


# =========================
# quest 本體抽取（title）
# =========================
def extract_quest_file(filename: str, root: Compound) -> dict:
    """從 Quest 檔案抽取任務翻譯項目。"""
    out = {}

    def _emit(obj: Compound, field: str, kind: str):
        """發射翻譯項目。"""
        val = obj.get(field)
        if val is None:
            return

        text = None

        # String
        if isinstance(val, snbt.String):
            s = str(val)
            if s and not is_lang_key_ref(s) and not is_lang_key_ref_like(s):
                text = s

        # List[String]
        elif isinstance(val, List):
            # 描述陣列的每一個 slot 都是獨立的回寫單位。舊版把可翻譯
            # 行 join 成一段，翻譯後只要換行數不同就可能錯位；新格式由
            # ``_emit_list_slots`` 以原始 index 輸出，注入器可精確更新。
            id_val = obj.get("id")
            id_prefix = f"id:{id_val!s}|" if isinstance(id_val, snbt.String) else ""
            for index, element in enumerate(val):
                if not isinstance(element, snbt.String):
                    continue
                slot = str(element)
                if (
                    not is_extractable_line(slot)
                    or is_tag_condition_text(slot)
                    or is_lang_key_ref(slot)
                    or is_lang_key_ref_like(slot)
                ):
                    continue
                out[f"{filename}|{id_prefix}{field}[{index}]"] = slot
            return

        if not text:
            return

        # ✅ 新增：Tag 條件字串不抽取（避免翻譯破壞）
        if is_tag_condition_text(text):
            return

        id_val = obj.get("id")
        if isinstance(id_val, snbt.String):
            key = f"{filename}|id:{id_val!s}|{kind}"
        else:
            key = f"{filename}|{kind}"

        out[key] = text

    def recurse(obj, path):
        """遞迴遍歷物件提取翻譯。"""
        if isinstance(obj, Compound):
            # ✅ 抽三種欄位
            _emit(obj, "title", "title")
            _emit(obj, "subtitle", "subtitle")
            _emit(obj, "description", "description")

            for sub_key, sub_val in obj.items():
                if isinstance(sub_val, (Compound, List)):
                    recurse(sub_val, f"{path}.{sub_key}")

        elif isinstance(obj, List):
            for idx, item in enumerate(obj):
                if isinstance(item, (Compound, List)):
                    recurse(item, f"{path}[{idx}]")

    recurse(root, "root")
    return out


def ensure_lang(store: dict, lang: str):
    """確保語系存在於儲存區。"""
    if lang not in store:
        store[lang] = {"lang": {}, "quests": {}}


# =========================
# 主流程
# =========================
def process_quest_folder(quests_root: str) -> dict:
    """處理任務資料夾並提取翻譯。"""
    final_output = {}
    final_output = {}
    lang_dir = os.path.join(quests_root, "lang")

    # ---------
    # 掃描可用語系
    # ---------
    available_langs = set()

    if os.path.isdir(lang_dir):
        for entry in os.listdir(lang_dir):
            p = os.path.join(lang_dir, entry)

            if os.path.isdir(p):
                available_langs.add(entry)
            elif entry.lower().endswith(".snbt"):
                available_langs.add(entry.replace(".snbt", ""))

    # ---------
    # 決定實際處理語系
    # ---------
    hit_whitelist = [lang for lang in LANG_WHITELIST if lang in available_langs]

    if hit_whitelist:
        target_langs = hit_whitelist
        # ✅ 命中白名單：只處理 en_us/zh_cn/zh_tw（若存在）
        log_info(f"🎯 命中語系白名單: {target_langs}")
    else:
        target_langs = sorted(available_langs)
        if not target_langs:
            # ✅ lang 目錄不存在或掃不到任何語系：仍需至少用 en_us 承載 quest 本體抽取結果
            target_langs = ["en_us"]
            log_warning(
                f"⚠️ 未掃到任何語系（lang 目錄不存在或為空），fallback 使用: {target_langs}"
            )
        else:
            # ✅ 沒命中白名單：改為處理全部掃到的語系（可能包含 ru_ru、ja_jp 等）
            log_warning(f"⚠️ 未命中白名單，使用全部語系: {target_langs}")

    # ---------
    # 1. 解析 lang/*.snbt
    # ---------
    if os.path.isdir(lang_dir):
        for entry in os.listdir(lang_dir):
            path = os.path.join(lang_dir, entry)

            # lang/en_us/
            if os.path.isdir(path):
                lang_code = entry
                if lang_code not in target_langs:
                    continue

                ensure_lang(final_output, lang_code)

                for subdir, _, files in os.walk(path):
                    for file in files:
                        if file.lower().endswith(".snbt"):
                            fp = os.path.join(subdir, file)
                            data = walk_snbt_file(fp)
                            if data:
                                relative = os.path.relpath(fp, path).replace("\\", "/")
                                final_output[lang_code]["lang"].update(
                                    extract_lang_file(relative, data)
                                )

            # lang/en_us.snbt
            elif entry.lower().endswith(".snbt"):
                lang_code = entry.replace(".snbt", "")
                if lang_code not in target_langs:
                    continue

                ensure_lang(final_output, lang_code)

                data = walk_snbt_file(path)
                if data:
                    final_output[lang_code]["lang"].update(
                        extract_lang_file(entry, data)
                    )

    # ---------
    # 2. 解析 quest 本體（套用到所有 target_langs）
    # ---------
    for root_, _, files in os.walk(quests_root):
        for file in files:
            if not file.lower().endswith(".snbt"):
                continue

            fp = os.path.join(root_, file)

            # 跳過 lang 目錄
            if os.path.commonpath([fp, lang_dir]) == lang_dir:
                continue

            data = walk_snbt_file(fp)
            if not data:
                continue

            rel_path = os.path.relpath(fp, quests_root).replace("\\", "/")
            extracted = extract_quest_file(rel_path, data)

            for lang in target_langs:
                ensure_lang(final_output, lang)
                final_output[lang]["quests"].update(extracted)

    return final_output


# =========================
# CLI 入口
# =========================
if __name__ == "__main__":
    # ✅ CLI 提示資訊：用 log_info，方便統一進 logs
    log_info("請輸入 FTB Quests config 路徑")
    log_info(r"例如：C:\Users\...\All the Mods 10\config")

    # ✅ input 屬於互動輸入，不屬於 log（保留）
    base_config = input("路徑: ").strip().strip('"')

    if not os.path.isdir(base_config):
        # ✅ 致命錯誤：用 log_error 後退出
        log_error("❌ 路徑不存在")
        raise SystemExit(1)

    quests_root = os.path.join(base_config, "ftbquests", "quests")

    if not os.path.isdir(quests_root):
        log_error("❌ 找不到 ftbquests\\quests")
        raise SystemExit(1)

    # ✅ 顯示解析到的 quests_root
    log_info(f"📂 使用 quests 路徑: {quests_root}")

    result = process_quest_folder(quests_root)

    # ===== 輸出集中在 quests/Output =====
    lang_root = os.path.join(quests_root, "lang")
    relative_lang_path = os.path.relpath(lang_root, base_config)
    output_root = os.path.join(base_config, "Output", relative_lang_path)
    os.makedirs(output_root, exist_ok=True)

    for lang, data in result.items():
        lang_dir = os.path.join(output_root, lang)
        os.makedirs(lang_dir, exist_ok=True)

        with open(os.path.join(lang_dir, "ftb_lang.json"), "w", encoding="utf-8") as f:
            json.dump(data["lang"], f, indent=2, ensure_ascii=False)

        with open(
            os.path.join(lang_dir, "ftb_quests.json"), "w", encoding="utf-8"
        ) as f:
            json.dump(data["quests"], f, indent=2, ensure_ascii=False)

    # ✅ 成功訊息：info
    log_info("✅ 抽取完成")
    log_info(f"📤 輸出位置: {output_root}")
