"""translation_tool/utils/safe_json_loader.py 模組。

用途：提供本檔案定義的功能與流程，供專案其他模組呼叫。
維護注意：本檔案的函式 docstring 用於維護說明，不代表行為變更。
"""

import json
import re
from pathlib import Path
from typing import Any

_CANDIDATE_ENCODINGS = [
    "utf-8",
    "utf-8-sig",  # 處理 BOM
    "cp1252",  # 常見 Windows 編碼
    "latin-1",  # 最後保底
]

# 字串與要移除的內容一起比對：字串先被字串分支吃掉，裡面的 ``//``（網址）與逗號不會被動到
# 字串與區塊註解沒有結尾時一次比對到檔尾，不會從後面每個起點重新掃描整份內容
_JSON_STRING = r'"(?:[^"\\]|\\.)*(?:"|\Z|\\\Z)'
_STRING_OR_COMMENT = re.compile(_JSON_STRING + r"|//[^\n]*|/\*(?:.*?\*/|.*)", re.DOTALL)
_STRING_OR_TRAILING_COMMA = re.compile(_JSON_STRING + r"|,(?=\s*[}\]])", re.DOTALL)


def _comments_to_space(match: re.Match[str]) -> str:
    # 註解是分隔符號：換成空白，前後的內容才不會黏成另一個值（``1/*x*/2`` 不是 12）
    text = match.group()
    if text.startswith("/*") and (len(text) < 4 or not text.endswith("*/")):
        raise json.JSONDecodeError("區塊註解沒有結尾", match.string, match.start())
    return text if text.startswith('"') else " "


def _drop_commas(match: re.Match[str]) -> str:
    text = match.group()
    return text if text.startswith('"') else ""


def loads_game_json(text: str) -> Any:
    """解析模組的語言檔：容許字串內未跳脫的控制字元、``//``／``/* */`` 註解與結尾逗號。

    嚴格解析會因為這些寫法整份讀不到。物件裡的註解遊戲本身就接受；結尾逗號與最外層
    物件之後的註解遊戲不一定接受，但內容完整可讀，仍要取得文字來翻譯。圖示索引、
    Mod DB 掃描與語系合併共用這一個函式，同一個檔案在三處的結果才會一致。

    嚴格解析失敗才走寬鬆路徑；區塊註解沒有結尾代表檔案不完整，與其他仍解析不了的內容
    一樣拋出 ``json.JSONDecodeError``。
    """
    try:
        return json.loads(text, strict=False)
    except json.JSONDecodeError:
        relaxed = _STRING_OR_COMMENT.sub(_comments_to_space, text)
        relaxed = _STRING_OR_TRAILING_COMMA.sub(_drop_commas, relaxed)
        return json.loads(relaxed, strict=False)


def load_json_auto_encoding(path: Path) -> dict[str, Any] | None:
    """
    嘗試用多種編碼讀取 JSON。
    成功 → dict
    失敗 → None（不中斷流程）
    """
    for enc in _CANDIDATE_ENCODINGS:
        try:
            text = path.read_text(encoding=enc).strip()
            if not text:
                return None
            # 字串裡未跳脫的 tab／換行遊戲照樣讀得到，與 Mod DB 掃描器一樣容許
            data = loads_game_json(text)
            if isinstance(data, dict):
                return data
        except Exception:  # noqa: BLE001, S112 - 逐一嘗試編碼；全部失敗才回傳 None
            continue
    return None
