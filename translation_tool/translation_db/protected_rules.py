"""保護清單的共用檢查規則：清單檔（連線暫存觸發器）與資料庫內清單（永久觸發器）使用同一組。"""

from __future__ import annotations

# 觸發器的錯誤訊息；都以 BLOCKED 開頭，較舊的同結構程式也能辨識
BLOCKED = "protected_entry_blocked"
EFFECTIVE_BLOCKED = f"{BLOCKED}:effective"
PRIORITY_BLOCKED = f"{BLOCKED}:priority"
SOURCE_BLOCKED = f"{BLOCKED}:source"
LIST_LOCKED = f"{BLOCKED}:list"

# 事件 -> (資料表, 條件, 取得條目編號的運算式)；內容沒有變動的 UPDATE 不算改寫
_TRANSLATION_CHANGED = (
    "(OLD.zh_tw IS NOT NEW.zh_tw OR OLD.zh_cn IS NOT NEW.zh_cn "
    "OR OLD.checker IS NOT NEW.checker "
    "OR OLD.review_status IS NOT NEW.review_status OR OLD.source IS NOT NEW.source "
    "OR OLD.{owner} IS NOT NEW.{owner})"
)
_VARIANT_ENTRY = "(SELECT entry_id FROM main.entry_variant WHERE id={row}.variant_id)"
RULES = (
    ("translation", "AFTER INSERT", "1", "NEW.entry_id"),
    (
        "translation",
        "BEFORE UPDATE",
        _TRANSLATION_CHANGED.format(owner="entry_id"),
        "OLD.entry_id",
    ),
    ("translation", "BEFORE DELETE", "1", "OLD.entry_id"),
    ("variant_translation", "AFTER INSERT", "1", _VARIANT_ENTRY.format(row="NEW")),
    (
        "variant_translation",
        "BEFORE UPDATE",
        _TRANSLATION_CHANGED.format(owner="variant_id"),
        _VARIANT_ENTRY.format(row="OLD"),
    ),
    ("variant_translation", "BEFORE DELETE", "1", _VARIANT_ENTRY.format(row="OLD")),
    ("entry_variant", "AFTER INSERT", "1", "NEW.entry_id"),
    ("entry_variant", "BEFORE DELETE", "1", "OLD.entry_id"),
    (
        "entry_variant",
        "BEFORE UPDATE",
        "(OLD.entry_id IS NOT NEW.entry_id OR OLD.en_us IS NOT NEW.en_us)",
        "OLD.entry_id",
    ),
    # 改掛到清單條目底下也算改寫；上面的更新規則只看原本的擁有者
    (
        "entry_variant",
        "AFTER UPDATE",
        "OLD.entry_id IS NOT NEW.entry_id",
        "NEW.entry_id",
    ),
    (
        "translation",
        "AFTER UPDATE",
        "OLD.entry_id IS NOT NEW.entry_id",
        "NEW.entry_id",
    ),
    (
        "variant_translation",
        "AFTER UPDATE",
        "OLD.variant_id IS NOT NEW.variant_id",
        _VARIANT_ENTRY.format(row="NEW"),
    ),
    (
        "entry",
        "BEFORE UPDATE",
        (
            "(OLD.id IS NOT NEW.id OR OLD.kind IS NOT NEW.kind "
            "OR OLD.mc_version IS NOT NEW.mc_version OR OLD.mod_id IS NOT NEW.mod_id "
            "OR OLD.key IS NOT NEW.key OR OLD.en_us IS NOT NEW.en_us)"
        ),
        "OLD.id",
    ),
    ("entry", "BEFORE DELETE", "1", "OLD.id"),
)

__all__ = [
    "BLOCKED",
    "EFFECTIVE_BLOCKED",
    "LIST_LOCKED",
    "PRIORITY_BLOCKED",
    "RULES",
    "SOURCE_BLOCKED",
]
