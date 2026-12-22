"""安全開啟模組 JAR 內的貼圖。

JAR 來源不可信：限制格式可避免 Pillow 依內容改用其他解碼器，先檢查尺寸再解碼可避免
幾 KB 的檔案解壓成數百 MB。圖示預覽的所有入口共用這一個函式。
"""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO

from PIL import Image

MAX_TEXTURE_PIXELS = 16_777_216
"""單張貼圖的像素上限（等同 4096x4096，RGBA 解碼後 64 MiB）；動畫長條貼圖也遠低於此值。"""


def open_texture(source: Path | BinaryIO) -> Image.Image:
    """開啟 PNG 貼圖並轉成 RGBA。

    不是 PNG 時拋出 ``UnidentifiedImageError``，尺寸超過上限時拋出 ``ValueError``；
    呼叫端改顯示佔位圖。
    """
    try:
        with Image.open(source, formats=("PNG",)) as image:
            width, height = image.size
            if width * height > MAX_TEXTURE_PIXELS:
                raise ValueError(f"貼圖尺寸過大：{width}x{height}")
            return image.convert("RGBA")
    except Image.DecompressionBombError as exc:
        # Pillow 自己的上限在 open 時就會觸發，且不是 ValueError／OSError 的子類別
        raise ValueError(f"貼圖尺寸過大：{exc}") from exc


__all__ = ["MAX_TEXTURE_PIXELS", "open_texture"]
