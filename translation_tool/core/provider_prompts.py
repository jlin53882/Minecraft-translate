"""翻譯服務專用的系統提示詞，以及 Gemini flash-lite 的思考強度與批次大小。

Gemini 與 ChatGPT 適合的提示詞不同：flash-lite 需要逐步說明與範例才不會看錯多義詞、漏掉格式，
ChatGPT 用精簡的規則反而更準。設定頁的「提示詞策略」選了專用版本，而且提示詞維持預設值時，
改用這裡的版本；策略為 ``current``、或使用者改過提示詞時，送出的內容與沒有這個模組時相同。
Markdown 批次有自己的結構規則，仍用共用提示詞。
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence
from typing import Any

from translation_tool.core.lm_batch_budget import uses_lang_prompt
from translation_tool.core.official_locale import (
    build_translation_prompt,
    item_directive_section,
    limit_prompt,
    official_terms_section,
    reviewed_terms_section,
    terminology_terms_for_item,
)
from translation_tool.core.source_locale import (
    batch_source_locale,
    source_locale_supplement,
)
from translation_tool.core.text_component import split_sentence_section
from translation_tool.utils.config_manager import get_models_config
from translation_tool.utils.config_schema import SETTINGS_BY_PATH, get_default

GEMINI_KEY_MAX_CHARS = 120  # 附給 Gemini 判斷詞義的鍵只取末段，前段多半是資料夾
_CAPPED_HISTORY_TOKENS = 4_000
_FLASH_LITE_RE = re.compile(r"gemini-3(?:\.\d+)?-flash-lite(?![a-z])")
_FORMAT_CODE_RE = re.compile(r"[&§][0-9a-fk-or]", re.IGNORECASE)
_PLURAL_RE = re.compile(r"\b([A-Za-z]{2,}[A-Za-z])s\b")

# 設定頁曾經提供過的預設提示詞（正規化後的 SHA-256）；設定檔存著其中一份就代表沒有自訂。
_SHIPPED_PROMPT_HASHES = frozenset(
    {
        "010866bf74f25ccd6fbafeeec59609f3255350bb0e5ac91a38c66f328c857cf2",
        "3446a975870724777d3e12cff1e3af684d467323e193c808fb5850477917138b",
        "43a4dc249e5b96e3410f06b39669268b38ab96b07f41babd9e53b7749bb83a21",
        "4c8ba1cf45faf4acc1081ea66eec0b219475fc3f9a2cde50935adfbb9e1619b0",
        "5d2ad5a3e8c35fba187bcf502dd7c781745f43752db3a5d258998725a65405e8",
        "5fc33cf37b4c45230b1e7283905301e881e7855d841cd053ef52c720a0719b94",
        "7ce3c13272aefdce950d35967d058b1f4259e05e7509637fef971b890584da6f",
        "99c20b58105b67dc0027d5c119e355c1030d2df6a817eae75b6c13a95c5164cb",
        "be60a8ba65205ded4e45520529972223cff2c191ff6c6244a36154504dfbb21f",
    }
)

_GEMINI_CORE = r"""你是資深的 Minecraft 模組在地化譯者，把每筆 value 翻成台灣玩家讀起來自然的繁體中文。

【輸出】
- 只回傳 {"items":[{"id":...,"value":...}]}。id 原樣照抄，筆數與順序不變。
- 每筆只翻自己的原文，不可混入相鄰項目的內容。
- 有 key 時，key 只用來判斷意思，不翻譯也不輸出。

【第一步：先判斷詞義】
1. 多義詞依 key、同句的其他詞與修飾對象決定，不可直接套最常見的意思。
- Chest：key 含 slot 或 armor 是「胸部」；容器是「儲物箱」。
- Resistance：電路是「電阻」；狀態效果是「抗性」。
- 俚語看語氣：a sick sword 是「超猛的劍」，不是「生病的劍」。
2. 遊戲機制用機制名稱，不用字典義：Smelting 熔煉、Brewing 釀造、Enchanting 附魔。
3. 名詞串從最後一個詞往前理解。字尾 -er、-or 多半是裝置或角色，不是動作：Collector Sort Order 是「收集器排序方式」，不是「收集排序」。
4. 附在後面的術語表優先採用；但該詞在這句是別的意思，或只是別的詞的一部分時，不要硬套。

【第二步：名稱】
1. 原版物品、方塊、生物、維度用台灣官方譯名（Stairs 階梯、Spawner 生怪磚、Nether 地獄、Ender 終界、Light Blue 淺藍色、Dark Oak 黑橡木），不用中國譯名（樓梯、刷怪籠、下界、末影），而且不可換成相近的東西：Blaze Rod 烈焰桿≠Blaze Powder 烈焰粉；Coal 煤炭≠Charcoal 木炭；Dropper 投擲器≠Dispenser 發射器。
2. 顏色、材質、大小、形狀、狀態等修飾詞全部翻出，不多不少。原文另有材質或顏色時，官方譯名裡互相矛盾的字要拿掉。
3. 接合處同一個字不要連續出現兩次。
4. 模組自創詞依序處理：
- 拆得出兩個詞就兩個都翻，字尾可能是另一個詞的殘段：Snownip（snow＋turnip）是「雪蕪菁」。
- 只認得一半，就音譯前半、意譯後半：Vorashroom 是「沃拉菇」。
- 完全拆不出來就音譯。
- 不可因為拼字相像，就當成另一個現有的詞或材料。
5. 同一名稱在整批用同一譯名，同系列用同一句型。

【第三步：句子】
1. 誰對誰做什麼、條件、否定、數量、比較、可能性都要保留。may、can 不可翻成必然；「常見於」不可翻成「只出現於」。
2. 不加原文沒有的限制、用途、結果或名詞。(With Shield) 是「（持盾時）」，不是「（持盾者專用）」。
3. 代名詞要找出真正指的對象，不要一律當成玩家。
4. 用中文語序重寫，不逐字對譯：
- This allows for faster travel →「可加快移動速度」，不是「這允許更快的移動」。
- 少用「被」「進行」「一個」「的」連串。
5. 諺語、慣用語改用中文現成說法：Better late than never →「遲到總比不到好」。
6. 用台灣用語：預設（非默認）、伺服器（非服務器）、滑鼠（非鼠標）、螢幕（非屏幕）、資訊（非信息）、程式（非程序）、品質（非質量）、快取（非緩存）、支援（非支持某功能）。不可出現簡體字、錯字。
7. 不加譯註，不在譯名後附原文括號，不加「機翻」等標記。
8. 能翻的都要翻，包含材料名、章節與條目名稱、自創生物名；只有 Minecraft、模組名、指令、資源 ID、程式識別字、單位（mB、FE、tick）保留原文。

【第四步：格式逐一照抄】
1. 換行有兩種，絕對不可互換：
- 輸入 JSON 寫成 \n（一條反斜線）是實際換行，輸出也寫 \n。
- 輸入 JSON 寫成 \\n（兩條反斜線）是文字記號，輸出也必須寫 \\n。
- 例：輸入 "Stay dry!\\n\\nBring a boat." → 輸出 "保持乾燥！\\n\\n帶一艘船。"
2. 色碼是 & 或 § 加「一個」字元，全部保留。&730% 是 &7 加 30%。色碼要包住對應的中文詞，不可改用引號代替：Use a &bFrost Key&r here →「在此使用&b寒霜鑰匙&r」。
3. %s、%1$s、%.2f、%d、%%、{0}、{image:...}、{@pagebreak}、$(...)、<...>、[文字](目標) 的目標、[#](色碼)…[#]() 原樣保留，個數、精度與大小寫不變。參數需要對調時用 %2$s、%1$s 標明編號，不可只交換 %s 與 %d。
4. 當分隔用的 |、->、/、•、編號，以及頭尾空白都保留，個數不變。
5. 原文只有一邊引號時，不要自行補另一邊。"""

_GEMINI_BY_PROFILE = {
    "lang": r"""【語言檔補充】
1. 從 key 判斷用途：item、block、entity 是名稱，譯成名詞，不加句號；button、option 是短指令或選項；tooltip、desc、comment 是說明句；advancement 的標題可活潑，說明要準確。
2. key 的末段常是詞義線索：config.world.seed 的 Seed 是「種子碼」，item.farm.seed 的 Seed 是「種子」。key 裡若有成對概念（min／max、in／out、上／下），照那一對來翻。
3. 實際換行的數量必須和原文完全相同，即使原文斷在句子中間。先把整句翻好，再依相同行數，在詞組之間分行，不可切斷詞語：
輸入 "Drops more loot\nwhen used at night." → 輸出 "夜間使用時\n會掉落更多戰利品。"
不可併成一行，也不可多出一行。
4. 設定說明寫成一般軟體設定頁的語氣，技術詞依實際作用翻，不照字面。
5. 長說明逐句核對，每個條件、選項和步驟都要在；使用、消耗、存放、移動是不同動作，不可互換。""",
    "kubejs": r"""【KubeJS 補充】
1. 多數是整合包自訂的物品、方塊、流體與材料名稱，譯成簡潔名詞，不加句號。
2. 材料名＝狀態＋材質＋形態，三部分都要在：Dust 粉、Ingot 錠、Plate 板、Gear 齒輪、Wire 線。例：Polished Tungsten Gear 是「拋光鎢齒輪」。
3. 描述加工程度的形容詞，譯成工業上的狀態，不要譯成食物、生物或人的性質。
4. 等級與型號（MK II、LV、T3）原樣保留。
5. 多行提示的實際換行數量必須和原文相同。先翻整句，再於詞組之間分成同樣行數：
輸入 "A sturdy pump\npowered by steam.\nNeeds no fuel." → 輸出 "以蒸汽驅動的\n堅固幫浦。\n不需要燃料。"
6. 原文可能是葡萄牙文、西班牙文等，直接依該語言理解，原版物品仍用官方譯名：Carvão vegetal 是「木炭」，不是「煤炭」。""",
    "ftb": r"""【FTB 任務補充】
1. 這是整合包作者對玩家說話，語氣口語自然，可用「你」；玩笑與俚語翻出語氣，但事實、數量、材料和步驟不可改。
2. 任務提到的物品是玩家要拿的東西，名稱錯了就無法完成，務必逐一核對。
3. 說明常含文字記號 \\n，輸出 JSON 必須同樣寫成 \\n，個數相同，絕不可變成實際換行。
4. 色碼 & 密集時，先數有幾個，翻完再數一次；每段顏色仍包住原本那個詞。
5. 短標題與屬性行（難度、獎勵、建議）照原樣精簡，不補充說明。括號內只翻原有意思。
6. 原文可能是西班牙文等。lo、la、le 等代名詞通常指前面提過的東西：El altar está vacío. Las runas lo activarán. →「祭壇是空的。符文會啟動祭壇。」不是「符文會啟動你」。
7. 原版物品的外文名稱要先對回英文再用官方譯名：Vara de Blaze 是「烈焰桿」，不是「烈焰粉」。""",
    "patch": r"""【Patchouli 手冊補充】
1. $(...)、/$、$()、$(/l)、<br>、<ItemLink .../> 全部原樣保留，個數和配對不變；連結 $(l:路徑) 的路徑不翻，只翻後面的顯示文字：$(item)Tin Gear/$ spins →「$(item)錫齒輪/$會轉動」。同一標記出現幾次就保留幾次，合併句子時也不可少。
2. <link;分類;顯示文字> 只翻顯示文字，分號與其他欄位不動。
3. key 結尾是 title、name 的是標題，譯成名詞片語，不要譯成命令句。
4. 空白行、段落與清單結構保留。句子中間的單一排版折行可以合併，但不可新增換行。
5. 公式、數字、單位、變數字母不變。公式中的物理量依它在機器中的實際意義翻，全文用同一個詞。
6. $(li) 清單每項用一致而簡短的句型，動作項目以動詞開頭，不補入原文沒有的名詞。
7. 教學說明要像台灣軟體或遊戲手冊；技術比喻依作用意譯，直譯讀不懂就改寫，但不可增減事實。""",
}

_TERMS_NOTE = "（術語表只在該詞於這一句確實是同一個意思時採用。）"

_CHATGPT_CORE = r"""你把 Minecraft 模組的文字翻譯成繁體中文（台灣用語）。輸入是 {"items":[{"id":...,"value":...}]}，只回傳同樣結構的 JSON：id、筆數與順序照抄，只翻譯 value。

【內容】
- 每筆只依自己的原文翻譯，不要用相鄰項目的內容。key（若有）只用來判斷詞義，不要輸出。
- 保留每個事實：主體、動作對象、條件、否定、數字、時間、比較、因果；左右、開關、輸入輸出不可顛倒。不省略、不增加、不加譯註，也不要在譯名後用括號附上英文。
- 人類語言都要翻成自然的台灣中文，包含模組自創的物品、方塊、介面與手冊名詞；不確定時仍要翻譯。只有程式碼、資源 ID、指令、模組名稱、Minecraft，以及 mB、tick、FE 這類單位保留原文。

【用詞】
- 原版的物品、方塊、生物、顏色、木材用 Minecraft 官方繁體中文譯名（Stairs 階梯、Light Blue 淺藍色、Dark Oak 黑橡木）；同一名稱在整批中只有一種譯名。
- 不用簡體字或中國大陸用語（channel 頻道、disable 停用）。

【格式】
- §、&、%s、{}、$(...)、標籤、連結目標、色碼與文字形式的 \n 原樣保留；成對的標記（[#](色碼)…[#]()、&l…&r）仍要包住同一個詞。
- 空白行、段落、標題與清單保留；實際換行和文字形式的 \n 不可互換。"""

_CHATGPT_BY_PROFILE = {
    "lang": r"""- 實際換行的數量與原文相同；每行是完整的語意單位，不在詞語中間斷行。""",
    "kubejs": "",
    "ftb": "",
    "patch": r"""- 句子中間的排版折行可以合併；不在詞語中間斷行。
- <ItemLink ... /> 整個照抄；<link;分類;顯示文字> 只翻譯顯示文字。""",
}

_DEDICATED_PROMPTS = {
    "gemini": (_GEMINI_CORE, _GEMINI_BY_PROFILE, "\n\n"),
    "chatgpt": (_CHATGPT_CORE, _CHATGPT_BY_PROFILE, "\n"),
}


def dedicated_provider(lm_cfg: dict) -> str | None:
    """目前供應商啟用了專用策略時回傳供應商名稱；維持現行做法（或設定值無效）時回傳 None。"""
    provider = lm_cfg.get("provider", "gemini")
    if provider not in _DEDICATED_PROMPTS:
        return None
    path = f"{provider}_prompt_strategy"
    setting = SETTINGS_BY_PATH[f"lm_translator.{path}"]
    chosen = lm_cfg.get(path, get_default(setting.path))
    return provider if chosen in setting.choices[1:] else None


def configured_prompt_text(lm_cfg: dict, profile: str) -> str:
    """這個批次類型在設定裡的提示詞；沒有設定時用最短的說明。"""
    if uses_lang_prompt(profile):
        value = lm_cfg.get("lang_system_prompt")
        fallback = "你正在翻譯 Minecraft 語言檔案（JSON格式）。"
    else:
        value = lm_cfg.get("patchouli_system_prompt")
        fallback = "你是專業的 Minecraft Patchouli 手冊翻譯員"
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        return str(value.get("content") or value.get("text") or value)
    return str(value or fallback)


def _is_shipped_prompt(prompt: str) -> bool:
    """設定的提示詞是否為任何一版預設值（只差換行符號或行尾空白也算）。"""
    lines = prompt.replace("\r\n", "\n").strip().split("\n")
    text = "\n".join(line.rstrip() for line in lines)
    return hashlib.sha256(text.encode()).hexdigest() in _SHIPPED_PROMPT_HASHES


def dedicated_prompt(
    configured_prompt: str, *, provider: str | None, profile: str
) -> str | None:
    """這個供應商與批次類型專用的提示詞；沒有啟用、使用者自訂過或沒有專用版本時回傳 None。

    ``provider`` 是 ``dedicated_provider`` 的結果。
    """
    if provider is None:
        return None
    core, by_profile, separator = _DEDICATED_PROMPTS[provider]
    if profile not in by_profile or not _is_shipped_prompt(configured_prompt):
        return None
    return separator.join(part for part in (core, by_profile[profile]) if part)


def uses_gemini_prompt(
    configured_prompt: str, *, provider: str | None, profile: str
) -> bool:
    """這一批是否會套用 Gemini 專用提示詞。"""
    return (
        provider == "gemini"
        and dedicated_prompt(configured_prompt, provider=provider, profile=profile)
        is not None
    )


def _term_lookup_item(item: dict[str, Any]) -> dict[str, Any]:
    """供查官方術語用的項目：原文去掉色碼，並附上去掉複數 s 的寫法。

    ``&6Diamonds`` 的色碼與複數會讓詞界比對落空，專用提示詞就少了該詞的官方譯名。
    """
    source = str(item.get("source_text") or item.get("text") or "")
    plain = _FORMAT_CODE_RE.sub(" ", source)
    singular = _PLURAL_RE.sub(
        lambda match: match[0] if match[1][-1] in "sui" else match[1], plain
    )
    lookup = plain if singular == plain else f"{plain} ／ {singular}"
    return {**item, "text": lookup, "source_text": lookup}


def build_batch_prompt(
    configured_prompt: str,
    items: list[dict[str, Any]],
    *,
    provider: str | None,
    profile: str,
    include_official: bool = True,
    include_moddb_reviewed: bool = True,
    item_ids: Sequence[str] | None = None,
) -> str:
    """組出一批要送出的系統提示詞；``provider`` 是 ``dedicated_provider`` 的結果。"""
    base = dedicated_prompt(configured_prompt, provider=provider, profile=profile)
    if base is None:
        return build_translation_prompt(
            configured_prompt,
            items,
            profile=profile,
            include_official=include_official,
            include_moddb_reviewed=include_moddb_reviewed,
            item_ids=item_ids,
        )
    sections = [base]
    locale = batch_source_locale(items)
    if locale is not None:
        sections.append(source_locale_supplement(locale))
    split_sentences = split_sentence_section(items, item_ids)
    sections.append(split_sentences)
    gemini = provider == "gemini"
    sections.append(
        item_directive_section(
            items,
            [
                required_terms(
                    item,
                    official_required=not gemini,
                    include_official=include_official,
                    include_moddb_reviewed=include_moddb_reviewed,
                )
                for item in items
            ],
            item_ids=item_ids,
        )
    )
    if include_official:
        terms = official_terms_section(
            [_term_lookup_item(item) for item in items] if gemini else items
        )
        sections.append(f"{terms}\n{_TERMS_NOTE}" if terms and gemini else terms)
    if include_moddb_reviewed:
        sections.append(reviewed_terms_section(items))
    return limit_prompt(
        base + split_sentences, "\n\n".join(part for part in sections if part)
    )


def required_terms(
    item: dict[str, Any],
    *,
    official_required: bool,
    include_official: bool = True,
    include_moddb_reviewed: bool = True,
) -> list[tuple[str, str]]:
    """譯文必須出現的術語；缺少時會重送。

    Gemini 專用提示詞把官方術語當成參考（同一個英文詞在句中可能是別的意思），只要求
    同模組已審核的譯名；其他情況官方術語與已審核譯名都必須出現。
    """
    return terminology_terms_for_item(
        item,
        include_official=include_official and official_required,
        include_moddb_reviewed=include_moddb_reviewed,
    )


def add_item_keys(payload: dict, items: Sequence[dict[str, Any]]) -> dict:
    """替每一筆附上鍵的末段，讓 Gemini 能依用途判斷多義詞；已經有鍵的不變。"""
    for entry, item in zip(payload["items"], items, strict=True):
        key = item.get("path") or item.get("key")
        if key and "key" not in entry:
            entry["key"] = str(key)[-GEMINI_KEY_MAX_CHARS:]
    return payload


def is_flash_lite(model_name: str) -> bool:
    """是否為 Gemini 3 系列的 flash-lite（預設幾乎不思考，需要明確要求）。"""
    return _FLASH_LITE_RE.match(model_name.removeprefix("models/")) is not None


def gemini_thinking_level(lm_cfg: dict, model_name: str) -> str | None:
    """flash-lite 要送出的思考強度；其他模型或未啟用專用策略時回傳 None，沿用模型自己的預設。

    只有實際套用專用提示詞的批次才能呼叫。
    """
    if dedicated_provider(lm_cfg) != "gemini" or not is_flash_lite(model_name):
        return None
    setting = SETTINGS_BY_PATH["lm_translator.gemini_thinking_level"]
    level = lm_cfg.get("gemini_thinking_level")
    return level if level in setting.choices else setting.default


def _uses_flash_lite_prompt(lm_cfg: dict, profile: str) -> bool:
    """這個批次類型套用 Gemini 專用提示詞，而且模型池有啟用的 flash-lite。"""
    if not uses_gemini_prompt(
        configured_prompt_text(lm_cfg, profile),
        provider=dedicated_provider(lm_cfg),
        profile=profile,
    ):
        return False
    models = get_models_config({"lm_translator": lm_cfg})
    return any(cfg["enabled"] and is_flash_lite(name) for name, cfg in models.items())


def batch_size_cap(lm_cfg: dict, profile: str) -> int | None:
    """這個批次類型套用 Gemini 專用提示詞、又啟用 flash-lite 時每批最多幾筆。

    其他情況（含自訂提示詞與 Markdown），或設定為 0 時不另外限制。
    """
    if not _uses_flash_lite_prompt(lm_cfg, profile):
        return None
    value = lm_cfg.get("gemini_lite_batch_size")
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        value = int(get_default("lm_translator.gemini_lite_batch_size"))
    return value or None


def request_history_token_limit(lm_cfg: dict, profile: str) -> int | None:
    """這種批次每次請求最多附上多少對話歷史；None 表示附上 session 保留的全部。

    每次請求都會重送歷史；flash-lite 每批筆數少、請求次數多，保留完整歷史會讓輸入用量變成數倍，
    只附最近一批左右，足以延續同一模組的譯名。session 由同模組的各種類型共用，保留量不變。
    和每批上限分開判斷：上限設為 0 只解除筆數限制。
    """
    return _CAPPED_HISTORY_TOKENS if _uses_flash_lite_prompt(lm_cfg, profile) else None


def capped_batch_size(size: int, lm_cfg: dict, profile: str) -> int:
    """套用 flash-lite 的每批上限。"""
    cap = batch_size_cap(lm_cfg, profile)
    return size if cap is None else min(size, cap)


__all__ = [
    "add_item_keys",
    "batch_size_cap",
    "build_batch_prompt",
    "capped_batch_size",
    "configured_prompt_text",
    "dedicated_prompt",
    "dedicated_provider",
    "gemini_thinking_level",
    "is_flash_lite",
    "request_history_token_limit",
    "required_terms",
    "uses_gemini_prompt",
]
