"""受安全限制的巢狀 ZIP/JAR 遞迴走訪工具。

一般翻譯流程與 Mod DB 都會遇到把資源包在 ``META-INF/jarjar`` 或
``META-INF/jars`` 的模組。這個 helper 只負責 archive tree 的生命週期與安全
邊界；資源的分類與輸出位置由呼叫端決定。
"""

from __future__ import annotations

import io
import re
import zipfile
import zlib
from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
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
# 宣告這些載入器服務的 jar 會自行載入放在 META-INF 其他位置的內嵌 jar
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
_MAX_JAR_PATH = 512
_JAR_SUFFIX = re.compile(rb"\.jar(?![\w.-])", re.IGNORECASE)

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
            not name.startswith("META-INF/services/")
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


def _mentioned_jars(body: bytes) -> set[str]:
    """類別檔提到的 JAR 檔名或路徑（只掃描內容一次）。

    字串在類別檔裡是 ``0x01``、兩位元組長度、內容。含 ``/`` 的路徑可能是較長字串的一部分；
    沒有 ``/`` 時整個字串必須就是檔名，避免把其他文字的結尾當成檔名。
    """

    def length_at(begin: int) -> int:
        """``begin`` 若是字串開頭，回傳字串長度；否則回傳 0。"""
        prefix = body[max(0, begin - 3) : begin]
        return int.from_bytes(prefix[1:], "big") if prefix[:1] == b"\x01" else 0

    found: set[str] = set()
    for match in _JAR_SUFFIX.finditer(body):
        end = match.end()
        head = body[max(0, end - _MAX_JAR_PATH) : end]
        start = end - len(re.split(rb"[\x00-\x1f]", head)[-1])
        # 長度的低位元組可能是可見字元，會被當成字串的第一個字
        whole = [b for b in (start, start + 1) if length_at(b) == end - b]
        if whole:
            found.add(body[whole[0] : end].decode("utf-8", errors="replace"))
            continue
        begin = start + 1 if length_at(start + 1) > end - start - 1 else start
        path = body[begin:end].decode("utf-8", errors="replace")
        if "/" in path:
            found.add(path)
    return found


def _refers_to(text: str, path: str) -> bool:
    """類別檔裡的文字是否指向 ``path``：只有檔名時比對檔名，含資料夾時每一層都要相符。"""
    text = text.lstrip("/")
    return text == path or text.endswith(f"/{path}") or path.endswith(f"/{text}")


def _named_archives(body: bytes, by_name: Mapping[str, Sequence[str]]) -> set[str]:
    """類別檔提到的內嵌 JAR；符合的 JAR 有好幾個時無法分辨，都不算。"""
    found: set[str] = set()
    for text in _mentioned_jars(body):
        paths = by_name.get(text.rsplit("/", 1)[-1], ())
        matches = [path for path in paths if _refers_to(text, path)]
        if len(matches) == 1:
            found.add(matches[0])
    return found


def _self_loaded_archives(
    archive: zipfile.ZipFile,
    budget: ArchiveBudget,
    on_error: Callable[[str, BaseException], None],
) -> frozenset[str]:
    """模組載入服務自行載入的內嵌 JAR：載入類別的內容寫有該 JAR 檔名的才算。

    ``META-INF`` 其他位置也會放一般函式庫，只憑「有載入服務」無法分辨，所以要求載入類別
    （服務實作及同一資料夾的類別，實作本身優先）直接提到檔名。還有 JAR 沒找到依據、又有
    類別讀不到、不在 archive 內或超過檢查上限時，以 ``on_error`` 回報判斷不完整。
    """
    candidates = [
        name
        for name in archive.namelist()
        if name.upper().startswith("META-INF/")
        and name.lower().endswith(".jar")
        and not is_nested_archive_name(name)
    ]
    if not candidates:
        return frozenset()
    providers = _loader_provider_paths(archive, budget, on_error)
    directories = {path.rpartition("/")[0] for path in providers}
    declared = {f"{path}.class" for path in providers}
    classes = sorted(
        (
            name
            for name in archive.namelist()
            if name.endswith(".class") and name.rpartition("/")[0] in directories
        ),
        key=lambda name: name not in declared,
    )
    by_name: dict[str, list[str]] = defaultdict(list)
    for path in candidates:
        by_name[path.rsplit("/", 1)[-1]].append(path)
    found: set[str] = set()
    unread: list[tuple[str, BaseException]] = [
        (name, FileNotFoundError("宣告的載入類別不在這個 jar 內"))
        for name in sorted(declared.difference(classes))
    ]
    limit = len(declared) + _MAX_LOADER_CLASSES
    if len(classes) > limit:
        skipped = ZipSizeError(f"另有 {len(classes) - limit} 個載入類別未檢查")
        unread.append((classes[limit], skipped))
    for name in classes[:limit]:
        try:
            body = read_limited(
                archive, name, max_bytes=_MAX_CLASS_BYTES, budget=budget
            )
        except ArchiveBudgetError:
            raise
        except _UNREADABLE as exc:
            unread.append((name, exc))
            continue
        found |= _named_archives(body, by_name)
        if len(found) == len(candidates):
            break  # 都找到了，不再占用掃描的讀取額度
    if len(found) < len(candidates):
        for name, exc in unread:
            on_error(name, exc)
    return frozenset(found)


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
            except (zipfile.BadZipFile, ZipSizeError, OSError, zlib.error) as exc:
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
