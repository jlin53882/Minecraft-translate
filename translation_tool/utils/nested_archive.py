"""受安全限制的巢狀 ZIP/JAR 遞迴走訪工具。

一般翻譯流程與 Mod DB 都會遇到把資源包在 ``META-INF/jarjar`` 或
``META-INF/jars`` 的模組。這個 helper 只負責 archive tree 的生命週期與安全
邊界；資源的分類與輸出位置由呼叫端決定。
"""

from __future__ import annotations

import io
import re
import struct
import zipfile
import zlib
from collections import defaultdict
from collections.abc import Callable, Iterable
from contextlib import ExitStack
from pathlib import Path

from translation_tool.utils.cancellation import raise_if_cancelled
from translation_tool.utils.zip_safety import (
    MAX_FILE_BYTES,
    ArchiveBudgetError,
    ZipReadBudget,
    ZipSizeError,
    read_limited,
)

NESTED_ARCHIVE_DIRS = ("META-INF/jarjar/", "META-INF/jars/")
# 宣告這些載入器服務的 jar 會自行載入放在 META-INF 其他位置的內嵌 jar。
# 介面所在的套件隨載入器版本不同，所以分開比對載入器的命名空間與介面名稱
_LOADER_SERVICE_ROOTS = (
    "META-INF/services/net.minecraftforge.",
    "META-INF/services/net.neoforged.",
)
_LOADER_SERVICE_NAMES = (
    "IModFileReader",
    "IModLocator",
    "IModFileCandidateLocator",
    "IDependencyLocator",
)
MAX_NESTED_ARCHIVE_DEPTH = 3
_UNREADABLE = (zipfile.BadZipFile, ZipSizeError, OSError, RuntimeError, zlib.error)
_MAX_SERVICE_BYTES = 64 * 1024
_MAX_CLASS_BYTES = 1024 * 1024
_MAX_LOADER_CLASSES = 64
# 類別檔常數池各種項目的長度（不含標記；字串另外處理）
_CONSTANT_SIZES = {
    **dict.fromkeys((3, 4, 9, 10, 11, 12, 17, 18), 4),
    **dict.fromkeys((5, 6), 8),
    **dict.fromkeys((7, 8, 16, 19, 20), 2),
    15: 3,
}
_JAR_SUFFIX = re.compile(r"\.jar(?![\w.-])", re.IGNORECASE)

ArchiveBudget = ZipReadBudget
ArchiveVisit = Callable[
    [zipfile.ZipFile, str, int, tuple[str, ...], ArchiveBudget], bool | None
]
NestedErrorHandler = Callable[[str, str, BaseException], None]
NestedNamePredicate = Callable[[str], bool]
NestedTruncationHandler = Callable[[str, int], None]


def _is_allowed_nested_member(
    info: zipfile.ZipInfo, allowed: NestedNamePredicate
) -> bool:
    return not info.is_dir() and allowed(info.filename)


def _report_nested_truncation(
    current: zipfile.ZipFile,
    current_label: str,
    depth: int,
    allowed: NestedNamePredicate,
    on_nested_truncated: NestedTruncationHandler | None,
) -> None:
    if on_nested_truncated is None:
        return
    if any(_is_allowed_nested_member(info, allowed) for info in current.infolist()):
        on_nested_truncated(current_label, depth)


def is_nested_archive_name(name: str) -> bool:
    """回傳名稱是否是一般模組允許遞迴的內嵌 JAR。"""
    normalized = name.replace("\\", "/").lower()
    return normalized.endswith(".jar") and normalized.startswith(
        tuple(prefix.lower() for prefix in NESTED_ARCHIVE_DIRS)
    )


def _loader_provider_paths(
    archive: zipfile.ZipFile,
    budget: ArchiveBudget,
    on_error: Callable[[str, BaseException], None],
) -> list[str]:
    """archive 宣告的 Forge／NeoForge 模組載入服務，其實作類別的路徑（不含副檔名）。

    單一服務檔讀不到時以 ``on_error`` 回報，其他服務檔照常使用。
    """
    providers: list[str] = []
    for name in archive.namelist():
        if (
            not name.startswith(_LOADER_SERVICE_ROOTS)
            or name.rsplit(".", 1)[-1] not in _LOADER_SERVICE_NAMES
        ):
            continue
        try:
            body = read_limited(
                archive, name, max_bytes=_MAX_SERVICE_BYTES, budget=budget
            )
        except ArchiveBudgetError:
            raise
        except _UNREADABLE as exc:
            on_error(name, exc)
            continue
        for line in body.decode("utf-8", errors="replace").splitlines():
            provider = line.split("#", 1)[0].strip()
            if provider:
                providers.append(provider.replace(".", "/"))
    return providers


def _class_constants(body: bytes) -> tuple[list[str], set[str]]:
    """類別檔常數池的所有字串，以及它引用的類別（``a/b/C`` 形式）。

    格式見 JVM 規格 4.4；內容不是完整的類別檔時拋出 ``ValueError``。
    """
    if body[:4] != b"\xca\xfe\xba\xbe":
        raise ValueError("不是類別檔")
    strings: dict[int, str] = {}
    class_indexes: list[int] = []
    offset, index = 10, 1
    try:
        (count,) = struct.unpack_from(">H", body, 8)
        while index < count:
            tag = body[offset]
            if tag == 1:
                (size,) = struct.unpack_from(">H", body, offset + 1)
                offset += 3 + size
                strings[index] = body[offset - size : offset].decode(
                    "utf-8", errors="replace"
                )
            else:
                if tag == 7:
                    class_indexes += struct.unpack_from(">H", body, offset + 1)
                offset += 1 + _CONSTANT_SIZES[tag]
            index += 2 if tag in {5, 6} else 1  # long 與 double 占兩個編號
    except (IndexError, KeyError, struct.error) as exc:
        raise ValueError("類別檔的常數池不完整") from exc
    if offset > len(body):
        raise ValueError("類別檔的常數池不完整")
    return list(strings.values()), {strings.get(i, "") for i in class_indexes}


def _mentioned_jars(strings: Iterable[str]) -> set[str]:
    """字串提到的 JAR 檔名或路徑。

    含 ``/`` 的路徑可以是較長字串的一部分；沒有 ``/`` 時整個字串必須就是檔名，
    避免把其他文字的結尾當成檔名。
    """
    found: set[str] = set()
    for text in strings:
        for match in _JAR_SUFFIX.finditer(text):
            # 字串串接的樣板以控制字元代表要填入的值
            path = re.split(r"[\x00-\x1f]", text[: match.end()])[-1]
            if path == text or "/" in path:
                found.add(path)
    return found


def _refers_to(text: str, path: str) -> bool:
    """類別檔裡的文字是否指向 ``path``：只有檔名時比對檔名，含資料夾時每一層都要相符。"""
    text = text.lstrip("/")
    return text == path or text.endswith(f"/{path}") or path.endswith(f"/{text}")


class _LoaderReferences:
    """從載入服務的實作類別出發，收集它們提到的內嵌 JAR 與無法判斷的部分。"""

    def __init__(self, candidates: Iterable[str]) -> None:
        self.found: set[str] = set()
        self.unread: list[tuple[str, BaseException]] = []
        self._ambiguous: list[tuple[str, str, list[str]]] = []
        self._by_name: dict[str, list[str]] = defaultdict(list)
        for path in candidates:
            self._by_name[path.rsplit("/", 1)[-1]].append(path)

    def add(self, class_name: str, strings: Iterable[str]) -> None:
        """記錄一個類別提到的 JAR；符合的 JAR 有好幾個時無法分辨，都不算。"""
        for text in _mentioned_jars(strings):
            paths = self._by_name.get(text.rsplit("/", 1)[-1], ())
            matches = [path for path in paths if _refers_to(text, path)]
            if len(matches) == 1:
                self.found.add(matches[0])
            elif matches:
                self._ambiguous.append((class_name, text, matches))

    def problems(self) -> list[tuple[str, BaseException]]:
        """讀不到的檔案，以及提到了卻無法分辨、仍有未走訪對象的同名 JAR。"""
        return self.unread + [
            (name, ValueError(f"{text} 對應到 {len(matches)} 個同名的內嵌 jar"))
            for name, text, matches in self._ambiguous
            if not self.found.issuperset(matches)
        ]


def _self_loaded_archives(
    archive: zipfile.ZipFile,
    budget: ArchiveBudget,
    on_error: Callable[[str, BaseException], None],
) -> frozenset[str]:
    """模組載入服務自行載入的內嵌 JAR：載入類別的內容寫有該 JAR 檔名的才算。

    ``META-INF`` 其他位置也會放一般函式庫，只憑「有載入服務」無法分辨，所以要求載入類別
    直接提到檔名。載入類別是服務的實作，以及從實作開始逐層引用到、也在這個 archive 內
    的類別（由近到遠）；只是放在同一資料夾的類別不算。還有 JAR 沒找到依據、又有類別讀不到、不在 archive 內、超過檢查
    上限或同名 JAR 無法分辨時，以 ``on_error`` 回報判斷不完整。
    """
    names = archive.namelist()
    candidates = [
        name
        for name in names
        if name.upper().startswith("META-INF/")
        and name.lower().endswith(".jar")
        and not is_nested_archive_name(name)
    ]
    if not candidates:
        return frozenset()
    providers = _loader_provider_paths(archive, budget, on_error)
    members = set(names)
    pending = list(dict.fromkeys(providers))
    seen = set(pending)
    limit = len(pending) + _MAX_LOADER_CLASSES
    references = _LoaderReferences(candidates)
    for position, path in enumerate(pending):  # 走訪時會繼續加入引用到的類別
        if position == limit:
            skipped = ZipSizeError(f"另有 {len(pending) - limit} 個載入類別未檢查")
            references.unread.append((f"{path}.class", skipped))
            break
        name = f"{path}.class"
        if name not in members:
            missing = FileNotFoundError("宣告的載入類別不在這個 jar 內")
            references.unread.append((name, missing))
            continue
        try:
            body = read_limited(
                archive, name, max_bytes=_MAX_CLASS_BYTES, budget=budget
            )
            strings, used = _class_constants(body)
        except ArchiveBudgetError:
            raise
        except (*_UNREADABLE, ValueError) as exc:
            references.unread.append((name, exc))
            continue
        references.add(name, strings)
        if len(references.found) == len(candidates):
            break  # 都找到了，不再占用掃描的讀取額度
        for other in sorted(used - seen):
            if f"{other}.class" in members:
                seen.add(other)
                pending.append(other)
    if len(references.found) < len(candidates):
        for name, exc in references.problems():
            on_error(name, exc)
    return frozenset(references.found)


def discover_nested_archives(
    archive: zipfile.ZipFile,
    budget: ArchiveBudget,
    on_error: Callable[[str, BaseException], None] = lambda _name, _exc: None,
) -> NestedNamePredicate:
    """決定 archive 內哪些內嵌 JAR 屬於遊戲會載入的模組。

    標準位置（``NESTED_ARCHIVE_DIRS``）一律允許，另外允許由 archive 自己的載入服務載入的
    JAR；一般函式庫不會被走訪。判斷所需的讀取計入 ``budget``，讀不到的檔案以 ``on_error(成員, 例外)`` 回報。
    """
    self_loaded = _self_loaded_archives(archive, budget, on_error)
    return lambda name: is_nested_archive_name(name) or name in self_loaded


def walk_nested_archives(
    zf: zipfile.ZipFile,
    label: str,
    budget: ArchiveBudget,
    visit: ArchiveVisit,
    *,
    budget_factory: Callable[[str], ArchiveBudget] | None = None,
    should_cancel: Callable[[], bool] | None = None,
    max_depth: int = MAX_NESTED_ARCHIVE_DEPTH,
    on_nested_error: NestedErrorHandler | None = None,
    on_nested_truncated: NestedTruncationHandler | None = None,
    on_loader_error: NestedErrorHandler | None = None,
    archive_max_bytes: int | None = None,
    nested_name_predicate: NestedNamePredicate | None = None,
    scan_nested: bool = True,
) -> None:
    """以 bounded read 遞迴走訪外層 archive 與允許的內嵌 JAR。

    ``visit`` 會先收到目前 archive；回傳 ``False`` 時不再往該 archive 的
    下一層走訪。每一層可以用 ``budget_factory`` 取得自己的 archive budget，
    而外層讀取內嵌 JAR 的 bytes 仍使用父層 budget。這保留 Mod DB 原本的
    「每個 archive + 整棵 tree」安全模型；一般翻譯流程則可以傳入同一份
    budget，讓預掃描與抽取共用累計上限。

    ``nested_name_predicate`` 未指定時，每一層依 ``discover_nested_archives`` 決定要走訪的內嵌 JAR。

    判斷內嵌 JAR 時讀不到的服務檔或載入類別交給 ``on_loader_error``：沒有略過任何 JAR，
    只是可能有內嵌模組沒被找到。

    損毀或過大的單一內嵌 JAR 會交給 ``on_nested_error`` 後略過；整棵 tree
    的 ``ArchiveBudgetError`` 會往外拋出，讓呼叫端把該 outer JAR 標記為失敗。
    """

    if archive_max_bytes is None:
        archive_max_bytes = MAX_FILE_BYTES

    if should_cancel is not None and should_cancel():
        raise_if_cancelled()

    if visit(zf, label, 0, (), budget) is False:
        return
    if not scan_nested:
        return

    def walk_children(
        current: zipfile.ZipFile,
        current_label: str,
        depth: int,
        archive_chain: tuple[str, ...],
        current_budget: ArchiveBudget,
    ) -> None:
        # 每一層 archive 各自判斷，內嵌模組自己宣告的載入服務同樣有效
        allowed = nested_name_predicate or discover_nested_archives(
            current,
            current_budget,
            lambda name, exc: (
                on_loader_error is not None
                and on_loader_error(f"{current_label}!{name}", name, exc)
            ),
        )
        if depth >= max_depth:
            _report_nested_truncation(
                current,
                current_label,
                depth,
                allowed,
                on_nested_truncated,
            )
            return
        for info in current.infolist():
            if not _is_allowed_nested_member(info, allowed):
                continue
            if should_cancel is not None and should_cancel():
                raise_if_cancelled()
            name = info.filename.replace("\\", "/")
            nested_label = f"{current_label}!{name}"
            try:
                data = read_limited(
                    current,
                    info,
                    max_bytes=archive_max_bytes,
                    budget=current_budget,
                )
                with zipfile.ZipFile(io.BytesIO(data)) as nested:
                    child_budget = (
                        budget_factory(nested_label)
                        if budget_factory is not None
                        else current_budget
                    )
                    if (
                        visit(
                            nested,
                            nested_label,
                            depth + 1,
                            archive_chain + (name,),
                            child_budget,
                        )
                        is False
                    ):
                        continue
                    walk_children(
                        nested,
                        nested_label,
                        depth + 1,
                        archive_chain + (name,),
                        child_budget,
                    )
            except ArchiveBudgetError:
                raise
            except _UNREADABLE as exc:
                if on_nested_error is not None:
                    on_nested_error(nested_label, name, exc)

    walk_children(zf, label, 0, (), budget)


def read_archive_member_chain(
    archive_path: str | Path,
    member_chain: tuple[str, ...],
    budget: ArchiveBudget,
    *,
    max_bytes: int = MAX_FILE_BYTES,
) -> bytes:
    """以同一套限制讀取 outer JAR 內某個 direct/nested 成員。"""
    if not member_chain:
        raise ValueError("member_chain 不可為空")

    with ExitStack() as stack:
        current = stack.enter_context(zipfile.ZipFile(archive_path, "r"))
        data = b""
        for index, member in enumerate(member_chain):
            data = read_limited(current, member, max_bytes=max_bytes, budget=budget)
            if index + 1 < len(member_chain):
                current = stack.enter_context(zipfile.ZipFile(io.BytesIO(data), "r"))
        return data


__all__ = [
    "MAX_NESTED_ARCHIVE_DEPTH",
    "NESTED_ARCHIVE_DIRS",
    "discover_nested_archives",
    "is_nested_archive_name",
    "read_archive_member_chain",
    "walk_nested_archives",
]
