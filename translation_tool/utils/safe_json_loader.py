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
_JSON_STRING = r'"(?:[^"\\]|\\.)*"'
_STRING_OR_COMMENT = re.compile(_JSON_STRING + r"|//[^\n]*|/\*.*?(?:\*/|\Z)", re.DOTALL)
_STRING_OR_TRAILING_COMMA = re.compile(_JSON_STRING + r"|,(?=\s*[}\]])", re.DOTALL)


def _keep_strings(match: re.Match[str]) -> str:
    text = match.group()
    return text if text.startswith('"') else ""


def loads_game_json(text: str) -> Any:
    """解析模組的語言檔：容許字串內未跳脫的控制字元、``//``／``/* */`` 註解與結尾逗號。

    這些寫法在遊戲中照常顯示，嚴格解析卻會整份讀不到。圖示索引、Mod DB 掃描與語系合併
    共用這一個函式，同一個檔案在三處的結果才會一致。嚴格解析失敗才走寬鬆路徑；
    仍失敗時拋出 ``json.JSONDecodeError``。
    """
    try:
        return json.loads(text, strict=False)
    except json.JSONDecodeError:
        relaxed = _STRING_OR_COMMENT.sub(_keep_strings, text)
        relaxed = _STRING_OR_TRAILING_COMMA.sub(_keep_strings, relaxed)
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
