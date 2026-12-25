"""部署 overlay 與資源包時，遊戲文字會因此改變哪些：取代、排序與停用舊包的影響。

只讀檔案、不做決定。繁中文字的採用順序由低到高是：模組 jar、啟用的資源包、KubeJS。
無法從檔案分辨某個資源包是準備停用的舊翻譯包，還是玩家刻意保留的自訂包，所以逐鍵列出，
由使用者決定；讀不到或沒有檢查的來源標成待查，不當成安全。
"""

from __future__ import annotations

import hashlib
import json
import zipfile
from collections import Counter, defaultdict
from collections.abc import Collection, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, NamedTuple

from translation_tool.core.lang_merge_dict import contains_cjk
from translation_tool.translation_db.mod_provided import (
    MAX_LANG_BYTES,
    read_enabled_resource_packs,
)
from translation_tool.utils.safe_json_loader import loads_game_json

_ZH = "zh_tw"
_EN = "en_us"
_Texts = dict[tuple[str, str], str]  # (命名空間, 鍵) → 文字
# 原版與載入器的語言檔不在模組包資料夾內，沒有檢查
_UNCHECKED_NAMESPACES = frozenset({"minecraft", "realms"})

_ALL = "*"
_READ_ERRORS = (OSError, ValueError, TypeError, RuntimeError, zipfile.BadZipFile)

RISK_CHINESE = "different_chinese"
RISK_KEPT_LATIN = "zh_file_without_chinese"
RISK_ENGLISH = "english"
RISK_MISSING = "missing"
RISK_UNKNOWN = "unknown"
RETIREMENT_NOTICE = (
    "different_chinese：改由其他來源顯示不同的中文。"
    "zh_file_without_chinese：其他繁中語言檔提供不含中文的文字，可能是刻意保留的縮寫或名稱，要人工確認。"
    "english：回到英文。missing：沒有任何來源，遊戲會顯示鍵名。"
    "unknown：原版、內嵌 jar 或讀不到的來源沒有檢查，不可當成安全。"
    "有任何一項時請先保留舊資源包；要停用，先決定每個鍵要補進新的翻譯或接受回退結果。"
)


class ReplacedText(NamedTuple):
    """部署後改變的文字：鍵（``命名空間:鍵``）、現在與部署後；沒有文字時為空字串。"""

    key: str
    before: str
    after: str


class RetiredText(NamedTuple):
    """部署後再停用資源包時改變的一個鍵。"""

    key: str
    pack: str  # 停用前提供文字的資源包
    before: str
    after: str
    source: str  # 停用後提供文字的來源；沒有時為空字串
    risk: str
    # 其他命名空間裡同名、文字不同的鍵；遊戲不分命名空間合併，實際採用哪個要進遊戲確認
    other_namespaces: tuple[str, ...] = ()


@dataclass(frozen=True)
class PackReplacement:
    """``resourcepacks/`` 裡同名但內容不同的檔案，部署會整個換掉。"""

    name: str
    before_sha256: str
    after_sha256: str
    texts: tuple[ReplacedText, ...]  # zh_tw 的增刪改，不論目前是否生效
    files_added: tuple[str, ...]
    files_changed: tuple[str, ...]
    files_removed: tuple[str, ...]
    unreadable: tuple[str, ...] = ()


@dataclass(frozen=True)
class PackImpact:
    """一次部署對資源包文字的全部影響；資源包依優先序由低到高。"""

    enabled: tuple[tuple[str, str], ...] = ()  # 檔名與內容識別；檔案不存在時識別為空
    inactive_conflicts: tuple[str, ...] = ()
    hidden: Mapping[str, tuple[str, ...]] = field(default_factory=dict)
    replaced: Mapping[str, tuple[ReplacedText, ...]] = field(default_factory=dict)
    replacement: PackReplacement | None = None
    retirement: Mapping[str, tuple[RetiredText, ...]] = field(default_factory=dict)
    # 全部一起停用時，結果和逐一停用不同的鍵
    retirement_combined: tuple[RetiredText, ...] = ()
    unreadable_packs: tuple[str, ...] = ()
    unreadable_mods: tuple[str, ...] = ()

    @property
    def packs_to_confirm(self) -> tuple[str, ...]:
        """文字會被蓋掉、或檔案會被換掉的資源包。"""
        own = {self.replacement.name} if self.replacement else set()
        return tuple(sorted({*self.replaced, *own}))

    def as_dict(self) -> dict[str, Any]:
        replacement = self.replacement
        return {
            "enabled_packs": [name for name, _digest in self.enabled],
            "inactive_conflicts": list(self.inactive_conflicts),
            "hidden_by_higher_packs": {n: list(k) for n, k in self.hidden.items()},
            "replaced_pack_texts": {
                name: [text._asdict() for text in texts]
                for name, texts in self.replaced.items()
            },
            "replaced_pack_file": None
            if replacement is None
            else {
                **vars(replacement),
                "texts": [text._asdict() for text in replacement.texts],
            },
            "retirement_notice": RETIREMENT_NOTICE,
            "retirement": {
                name: _retirement_dict(texts) for name, texts in self.retirement.items()
            },
            "retirement_combined": _retirement_dict(self.retirement_combined),
            "unreadable_packs": list(self.unreadable_packs),
            "unreadable_mods": list(self.unreadable_mods),
        }


def _retirement_dict(texts: tuple[RetiredText, ...]) -> dict[str, Any]:
    return {
        "counts": dict(sorted(Counter(text.risk for text in texts).items())),
        "texts": [text._asdict() for text in texts],
    }


@dataclass(eq=False)
class _Source:
    """一個壓縮檔或資料夾提供的繁中與英文語系檔。"""

    name: str
    zh: _Texts = field(default_factory=dict)
    en: _Texts = field(default_factory=dict)
    zh_files: set[str] = field(default_factory=set)  # 有繁中語系檔的命名空間
    # 讀不到的命名空間 → 原因；整個檔案讀不到時記在 ``_ALL``
    unreadable: dict[str, str] = field(default_factory=dict)


def _lang_members(path: Path) -> Iterator[tuple[str, str, int, Any]]:
    """逐一回傳 ``(命名空間, 語系, 大小, 讀取函式)``。"""
    if path.is_dir():
        for file in sorted(path.glob("assets/*/lang/*.json")):
            if file.stem in (_ZH, _EN):
                size = file.stat().st_size
                yield file.parts[-3], file.stem, size, file.read_bytes
        return
    with zipfile.ZipFile(path) as archive:
        for name in archive.NameToInfo:
            parts = name.split("/")
            if len(parts) != 4 or (parts[0], parts[2]) != ("assets", "lang"):
                continue
            locale = parts[3].removesuffix(".json")
            if parts[3] in (f"{_ZH}.json", f"{_EN}.json"):
                info = archive.NameToInfo[name]

                def read(info: zipfile.ZipInfo = info) -> bytes:
                    return archive.read(info)

                yield parts[1], locale, info.file_size, read


def _load(path: Path) -> _Source:
    """讀取失敗的檔案記在 ``unreadable``，其餘照常讀取。"""
    source = _Source(path.name)
    try:
        for namespace, locale, size, read in _lang_members(path):
            try:
                if size > MAX_LANG_BYTES:
                    raise ValueError("語系檔過大")
                values = loads_game_json(read().decode("utf-8-sig"))
                if not isinstance(values, dict):
                    raise TypeError("不是 JSON 物件")
            except _READ_ERRORS as exc:
                source.unreadable[namespace] = (
                    f"{path.name}: {namespace}/{locale}.json（{exc}）"
                )
                continue
            if locale == _ZH:
                source.zh_files.add(namespace)
            texts = source.zh if locale == _ZH else source.en
            for key, value in values.items():
                if isinstance(value, str):
                    texts[namespace, key] = value
    except _READ_ERRORS as exc:
        source.unreadable[_ALL] = f"{path.name}（{exc}）"
    return source


def assess_resource_packs(
    pack_root: Path, overlay: Path, resource_pack: Path | None = None
) -> PackImpact:
    """比對「目前」「部署後」與「部署後再停用其他資源包」三個狀態。

    ``options.txt`` 存在卻讀不出啟用清單時拋出 ``ValueError``；``resource_pack`` 還沒啟用時
    視為之後放在最上層。
    """
    names = read_enabled_resource_packs(pack_root)
    folder = pack_root / "resourcepacks"
    enabled = [_load(folder / name) for name in names if (folder / name).exists()]
    own = _load(resource_pack) if resource_pack is not None else None
    if own is not None and own.unreadable:
        raise ValueError("、".join(own.unreadable.values()))
    deployed = _deployed_packs(names, enabled, own)
    mods = [_load(jar) for jar in sorted((pack_root / "mods").glob("*.jar"))]
    kubejs = _load(pack_root / "kubejs")
    state = _DeployedState.build(mods, deployed, kubejs, _load(overlay / "kubejs"))
    retirement, combined = _retirements(
        state, [source.name for source in deployed if source is not own]
    )
    replacement = _replacement(folder, resource_pack)
    replaced = _replaced_texts(enabled, kubejs, state)
    if own is not None and replacement is None:
        # 已安裝的就是這次要部署的內容，不是別人的資源包
        replaced.pop(own.name, None)
    return PackImpact(
        enabled=tuple((name, _fingerprint(folder / name)) for name in names),
        inactive_conflicts=_inactive_conflicts(own, names, enabled),
        hidden=_hidden_texts(own, deployed),
        replaced=replaced,
        replacement=replacement,
        retirement=retirement,
        retirement_combined=combined,
        unreadable_packs=_unreadable(enabled),
        unreadable_mods=_unreadable([*mods, kubejs]),
    )


def _unreadable(sources: list[_Source]) -> tuple[str, ...]:
    return tuple(reason for source in sources for reason in source.unreadable.values())


def _deployed_packs(
    names: list[str], enabled: list[_Source], own: _Source | None
) -> list[_Source]:
    """部署後的資源包，由低到高：同名檔案換成 ``own``。

    ``own`` 已列在啟用清單、檔案卻還沒放進去時依清單順序插入；未啟用時視為放在最上層。
    """
    if own is None:
        return list(enabled)
    others = [source for source in enabled if source.name != own.name]
    if own.name not in names:
        return [*others, own]
    below = set(names[: names.index(own.name)])
    position = sum(source.name in below for source in others)
    return [*others[:position], own, *others[position:]]


def _retirements(
    state: _DeployedState, names: list[str]
) -> tuple[dict[str, tuple[RetiredText, ...]], tuple[RetiredText, ...]]:
    """逐一停用的影響，以及全部一起停用時才出現的差異。"""
    single = {name: state.retired({name}) for name in names}
    known = {text for texts in single.values() for text in texts}
    together = state.retired(set(names)) if len(names) > 1 else ()
    return (
        {name: texts for name, texts in single.items() if texts},
        tuple(text for text in together if text not in known),
    )


def _inactive_conflicts(
    own: _Source | None, names: Collection[str], enabled: list[_Source]
) -> tuple[str, ...]:
    """新資源包尚未啟用時，和已啟用資源包文字不同的鍵；顯示哪個取決於之後的順序。"""
    if own is None or own.name in names:
        return ()
    return tuple(
        sorted(
            {
                ":".join(key)
                for source in enabled
                for key, value in source.zh.items()
                if own.zh.get(key, value) != value
            }
        )
    )


def _hidden_texts(
    own: _Source | None, deployed: list[_Source]
) -> dict[str, tuple[str, ...]]:
    """新資源包的文字被上層資源包以不同文字蓋住的鍵。"""
    if own is None:
        return {}
    hidden = {
        source.name: tuple(
            sorted(
                ":".join(key)
                for key, value in source.zh.items()
                if own.zh.get(key, value) != value
            )
        )
        for source in deployed[deployed.index(own) + 1 :]
    }
    return {name: keys for name, keys in hidden.items() if keys}


def _replaced_texts(
    enabled: list[_Source], kubejs: _Source, state: _DeployedState
) -> dict[str, tuple[ReplacedText, ...]]:
    """部署後不再採用的資源包文字；KubeJS 已經蓋過的鍵不算。"""
    current = {
        key: (source.name, value)
        for source in enabled
        for key, value in source.zh.items()
    }
    out: dict[str, list[ReplacedText]] = defaultdict(list)
    for key, (name, before) in sorted(current.items()):
        after = state.adopted.get(key, "")
        if before and key not in kubejs.zh and after != before:
            out[name].append(ReplacedText(":".join(key), before, after))
    return {name: tuple(texts) for name, texts in out.items()}


@dataclass(frozen=True)
class _DeployedState:
    """部署完成後各來源提供的文字。"""

    layers: tuple[_Source, ...]  # 由低到高：模組 jar、資源包
    pack_names: frozenset[str]
    kubejs_zh: _Texts
    kubejs_en: _Texts
    adopted: _Texts
    by_key: Mapping[str, tuple[str, ...]]  # 鍵 → 提供它的命名空間

    @classmethod
    def build(
        cls,
        mods: list[_Source],
        packs: list[_Source],
        kubejs: _Source,
        overlay: _Source,
    ) -> _DeployedState:
        # overlay 以整個檔案取代同一命名空間的語系檔；清空的檔案同樣會移除既有的鍵
        kept = {k: v for k, v in kubejs.zh.items() if k[0] not in overlay.zh_files}
        zh = kept | overlay.zh
        layers = (*mods, *packs)
        adopted: _Texts = {}
        for source in layers:
            adopted.update(source.zh)
        adopted.update(zh)
        by_key: dict[str, list[str]] = defaultdict(list)
        for namespace, key in adopted:
            by_key[key].append(namespace)
        return cls(
            layers,
            frozenset(source.name for source in packs),
            zh,
            kubejs.en | overlay.en,
            adopted,
            {key: tuple(sorted(found)) for key, found in by_key.items()},
        )

    def retired(self, names: set[str]) -> tuple[RetiredText, ...]:
        """停用 ``names`` 之後文字會改變的鍵；鍵集合取自被停用的資源包本身。"""
        gone = [
            source
            for source in self.layers
            if source.name in names and source.name in self.pack_names
        ]
        kept = [source for source in self.layers if source not in gone]
        fallback: dict[tuple[str, str], tuple[str, str]] = {}
        english: _Texts = {}
        for source in kept:
            fallback.update((k, (v, source.name)) for k, v in source.zh.items())
            english.update(source.en)
        english.update(self.kubejs_en)
        winners = {
            key: source for source in self.layers for key in source.zh if source in gone
        }
        above = self._covered(gone)
        changes: dict[tuple[str, str], tuple[str, str, str]] = {}
        for key, source in winners.items():
            if key in self.kubejs_zh or key in above:
                continue
            value, origin = fallback.get(key, ("", ""))
            before = source.zh[key]
            unchanged = before == (value if origin else english.get(key))
            if not unchanged:
                changes[key] = (source.name, value, origin)
        unread = {namespace for source in kept for namespace in source.unreadable}
        namespaces = {key[0] for key in (*fallback, *english)}
        return tuple(
            self._retired_text(key, changes, english, namespaces, unread)
            for key in sorted(changes)
        )

    def _covered(self, gone: list[_Source]) -> set[tuple[str, str]]:
        """優先序高於所有被停用資源包的其他來源已經蓋住的鍵。"""
        covered: dict[tuple[str, str], bool] = {}
        for source in self.layers:
            covered.update(dict.fromkeys(source.zh, source not in gone))
        return {key for key, value in covered.items() if value}

    def _retired_text(
        self,
        key: tuple[str, str],
        changes: Mapping[tuple[str, str], tuple[str, str, str]],
        english: _Texts,
        namespaces: Collection[str],
        unread: Collection[str],
    ) -> RetiredText:
        pack, after, origin = changes[key]
        if origin:
            risk = RISK_CHINESE if contains_cjk(after) else RISK_KEPT_LATIN
        elif (
            key[0] in _UNCHECKED_NAMESPACES
            or key[0] not in namespaces
            or not {key[0], _ALL}.isdisjoint(unread)
        ):
            risk = RISK_UNKNOWN
            after = english.get(key, "")
        else:
            after = english.get(key, "")
            risk = RISK_ENGLISH if key in english else RISK_MISSING
        others = tuple(
            namespace
            for namespace in self.by_key.get(key[1], ())
            if namespace != key[0]
            and self._text_after((namespace, key[1]), changes) != after
        )
        return RetiredText(
            ":".join(key), pack, self.adopted[key], after, origin, risk, others
        )

    def _text_after(
        self,
        key: tuple[str, str],
        changes: Mapping[tuple[str, str], tuple[str, str, str]],
    ) -> str:
        return changes[key][1] if key in changes else self.adopted[key]


def _replacement(folder: Path, resource_pack: Path | None) -> PackReplacement | None:
    """同名檔案的整檔差異；成員內容全部相同（只有壓縮時間不同）時不算取代。"""
    if resource_pack is None or not (folder / resource_pack.name).is_file():
        return None
    installed = folder / resource_pack.name
    before, after = _fingerprint(installed), _fingerprint(resource_pack)
    if before == after:
        return None
    old, new = _members(installed), _members(resource_pack)
    if old is not None and old == new:
        return None
    old, new = old or {}, new or {}
    old_source, new_zh = _load(installed), _load(resource_pack).zh
    old_zh = old_source.zh
    return PackReplacement(
        resource_pack.name,
        before,
        after,
        tuple(
            ReplacedText(":".join(key), old_zh.get(key, ""), new_zh.get(key, ""))
            for key in sorted(old_zh.keys() | new_zh.keys())
            if old_zh.get(key) != new_zh.get(key)
        ),
        tuple(sorted(new.keys() - old.keys())),
        tuple(
            sorted(name for name in new.keys() & old.keys() if new[name] != old[name])
        ),
        tuple(sorted(old.keys() - new.keys())),
        tuple(old_source.unreadable.values()),
    )


def _members(path: Path) -> dict[str, tuple[int, int]] | None:
    try:
        with zipfile.ZipFile(path) as archive:
            return {
                info.filename: (info.CRC, info.file_size) for info in archive.infolist()
            }
    except (OSError, ValueError, zipfile.BadZipFile):
        return None


def _fingerprint(path: Path) -> str:
    """檔案的雜湊；資料夾型資源包以檔案清單、大小與修改時間代表。"""
    if path.is_dir():
        files = sorted(file for file in path.rglob("*") if file.is_file())
        stats = [(f.relative_to(path).as_posix(), f.stat()) for f in files]
        listed = [[name, stat.st_size, stat.st_mtime_ns] for name, stat in stats]
        return hashlib.sha256(json.dumps(listed).encode("ascii")).hexdigest()
    if not path.is_file():
        return ""
    with path.open("rb") as handle:
        return hashlib.file_digest(handle, "sha256").hexdigest()


__all__ = [
    "PackImpact",
    "PackReplacement",
    "ReplacedText",
    "RetiredText",
    "assess_resource_packs",
]
