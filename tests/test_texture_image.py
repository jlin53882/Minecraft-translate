"""JAR 貼圖的安全開啟：只收 PNG、先檢查尺寸，且所有圖示預覽入口都受同一上限保護。"""

import io
import struct
import zlib

import pytest
from PIL import Image, UnidentifiedImageError

from app import icon_render
from translation_tool.core.icon_preview_cache import generate_icon_preview
from translation_tool.utils.texture_image import MAX_TEXTURE_PIXELS, open_texture


def _png_header(width: int, height: int) -> bytes:
    """只有檔頭的 PNG：宣告尺寸很大、實際只有幾十位元組。"""

    def chunk(tag: bytes, body: bytes) -> bytes:
        crc = zlib.crc32(tag + body)
        return struct.pack(">I", len(body)) + tag + body + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", ihdr)
        + chunk(b"IDAT", zlib.compress(b""))
        + chunk(b"IEND", b"")
    )


def _encoded(fmt: str) -> bytes:
    out = io.BytesIO()
    Image.new("RGB", (16, 16), (255, 0, 0)).save(out, format=fmt)
    return out.getvalue()


def test_normal_png_is_decoded_as_rgba():
    image = open_texture(io.BytesIO(_encoded("PNG")))
    assert image.mode == "RGBA"
    assert image.size == (16, 16)


@pytest.mark.parametrize("fmt", ["TIFF", "GIF", "BMP"])
def test_other_formats_disguised_as_png_are_rejected(fmt):
    with pytest.raises(UnidentifiedImageError):
        open_texture(io.BytesIO(_encoded(fmt)))


@pytest.mark.parametrize(
    ("width", "height"),
    [(4096, MAX_TEXTURE_PIXELS // 4096 + 1), (30_000, 30_000)],
)
def test_oversized_png_is_rejected_before_decoding(width, height):
    with pytest.raises(ValueError, match="貼圖尺寸過大"):
        open_texture(io.BytesIO(_png_header(width, height)))


def test_every_preview_entry_uses_the_limit(tmp_path):
    bomb = _png_header(30_000, 30_000)
    with pytest.raises(ValueError, match="貼圖尺寸過大"):
        icon_render.render_flat(bomb)
    with pytest.raises(ValueError, match="貼圖尺寸過大"):
        icon_render.render_isometric(bomb, bomb, bomb)
    icon = tmp_path / "bomb.png"
    icon.write_bytes(bomb)
    assert generate_icon_preview(icon, tmp_path / "preview") is None
