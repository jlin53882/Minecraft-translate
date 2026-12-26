"""lang_merge_content_copy.py 模組的單元測試。

用途：測試 lang_merge_content_copy 中的內容處理邏輯。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# 確保可以導入 translation_tool
ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from translation_tool.utils import json_bytes  # noqa: E402


class TestProcessContentOrCopyFileImpl:
    """測試 process_content_or_copy_file_impl 函式。"""

    def test_function_signature(self):
        """測試函式簽名包含所有必要參數。"""
        import inspect

        from translation_tool.core.lang_merge_content_copy import (
            process_content_or_copy_file_impl,
        )

        sig = inspect.signature(process_content_or_copy_file_impl)
        params = list(sig.parameters.keys())

        required = ["reader", "input_path", "rules", "output_dir"]
        for req in required:
            assert req in params

    def test_get_patchouli_book_root(self):
        """測試 get_patchouli_book_root 函式邏輯。"""
        from translation_tool.core.lang_merge_content_copy import (
            process_content_or_copy_file_impl,
        )

        # 這個測試驗證函式可以被定義（實際邏輯在內部）
        assert callable(process_content_or_copy_file_impl)


class TestLocalizedPathDetection:
    """測試本地化路徑偵測邏輯。"""

    def test_is_path_localized(self):
        """測試路徑是否包含 zh_cn/（作為目錄）。"""
        # 根據原始碼邏輯：is_path_localized = "zh_cn/" in normalized_path
        # normalized_path = input_path.lower().replace("\\", "/")
        # 這意味著路徑中間包含 /zh_cn/ 才算
        test_cases = [
            ("mods/test/lang/zh_cn/file.json", True),  # /zh_cn/ 在中間
            ("assets/minecraft/lang/zh_cn/lang.json", True),  # /zh_cn/ 在中間
            ("mods/test/lang/zh_cn.json", False),  # 結尾是 zh_cn.json，不是 /zh_cn/
            ("config/settings.json", False),
        ]

        for path, expected in test_cases:
            normalized_path = path.lower().replace("\\", "/")
            result = "zh_cn/" in normalized_path
            assert result == expected, f"Failed for {path}: {normalized_path}"

    def test_is_filename_localized_regex(self):
        """測試檔名是否為本地化檔案（使用正規表達式）。"""
        pattern = re.compile(
            r"zh_cn.*?\.(lang|md|txt|snbt|json|properties|json5|gui|hl)$",
            re.IGNORECASE,
        )

        test_cases = [
            ("zh_cn.lang", True),
            ("zh_cn.json", True),
            ("zh_cn.md", True),
            ("my_zh_cn.properties", True),
            ("en_us.json", False),
            ("zh_tw.json", False),
        ]

        for filename, expected in test_cases:
            result = pattern.search(filename) is not None
            assert result == expected, f"Failed for {filename}"


class TestFileExtensionHandling:
    """測試不同檔案副檔名的處理邏輯。"""

    def test_force_s2tw_extensions(self):
        """測試需要強制 S2TW 轉換的副檔名列表。"""
        force_s2tw_extensions = {
            ".md",
            ".json5",
            ".gui",
            ".lang",
            ".snbt",
            ".txt",
            ".properties",
            ".hl",
        }

        assert ".md" in force_s2tw_extensions
        assert ".lang" in force_s2tw_extensions
        assert ".json" not in force_s2tw_extensions
        assert ".png" not in force_s2tw_extensions


class TestPathNormalization:
    """測試路徑正規化邏輯。"""

    def test_normalize_assets_path(self):
        """測試 /assets/ 路徑正規化。"""
        test_paths = [
            "assets/minecraft/lang/en_us.json",
            "mods/somemod/assets/test/lang/zh_cn.json",
        ]

        for path in test_paths:
            normalized = path.lower().replace("\\", "/")
            assets_idx = normalized.find("/assets/")

            if assets_idx != -1:
                result = normalized[assets_idx + 1 :]
                assert result.startswith("assets/")
            else:
                assert True  # 沒有 assets/ 的路徑

    def test_path_localized_conversion(self):
        """測試本地化路徑轉換（zh_cn -> zh_tw）。"""
        # 根據原始碼邏輯：
        # if is_path_localized:
        #     tw_path = input_path.replace("\\", "/").replace("zh_cn/", "zh_tw/")
        # tw_path = re.sub(r"zh_cn(\..*)$", r"zh_tw\1", tw_path, flags=re.IGNORECASE)

        # 測試路徑包含 /zh_cn/ 的情況
        test_case_input = "mods/test/lang/zh_cn/file.json"
        expected = "mods/test/lang/zh_tw/file.json"

        # 先做路徑替換
        result = test_case_input.replace("\\", "/").replace("zh_cn/", "zh_tw/")
        # 再做正規表達式替換（此時路徑已不包含 zh_cn/）
        assert (
            re.sub(r"zh_cn(\..*)$", r"zh_tw\1", result, flags=re.IGNORECASE) == result
        )

        # 由於 /zh_cn/ 已被替換，正規表達式不會匹配
        assert result == expected

        # 測試只修改檔名的情况
        test_case2 = "config/settings.zh_cn.json"
        # 這個情況需要先被 is_filename_localized 識別
        is_filename = re.search(
            r"zh_cn.*?\.(lang|md|txt|snbt|json|properties|json5|gui|hl)$",
            test_case2,
            re.IGNORECASE,
        )
        assert is_filename is not None


class TestMockZipHandling:
    """測試使用 Mock ZIP 檔案的處理。"""

    def test_non_lang_file_with_only_process_lang_true(self, tmp_path: Path):
        """測試 only_process_lang=True 時非 lang 檔案應被跳過。"""
        from translation_tool.core.lang_merge_content_copy import (
            process_content_or_copy_file_impl,
        )

        # 建立 mock
        mock_reader = MagicMock()

        # 模擬回傳結果
        def mock_load_config():
            return {
                "lang_merger": {"pending_folder_name": "待翻譯"},
                "lm_translator": {"patchouli": {"dir_names": ["patchouli_books"]}},
            }

        result = process_content_or_copy_file_impl(
            mock_reader,
            input_path="assets/test/config.json",
            rules=[],
            output_dir=str(tmp_path / "output"),
            only_process_lang=True,
            all_files_cache=None,
            load_config_fn=mock_load_config,
            recursive_translate_dict_fn=lambda x, rules: x,
            get_text_processor_fn=lambda ext: None,
            write_bytes_atomic_fn=lambda path, data: None,
            write_text_atomic_fn=lambda path, data: None,
            quarantine_copy_fn=lambda **kwargs: None,
            normalize_patchouli_book_root_fn=lambda x: x,
            patch_localized_content_json_fn=lambda *args, **kwargs: {"success": True},
            json_module=MagicMock(),
        )

        assert result.get("success") is True

    def test_patchouli_path_detection(self, tmp_path: Path):
        """測試 Patchouli en_us skip：Ratio 方案（zh_cn 有 CJK 內容時跳過 en_us）。

        新 ratio 邏輯：不再只看目錄是否存在，而是計算 zh_cn/zh_tw 的 CJK 內容比例。
        """
        from translation_tool.core.lang_merge_content_copy import (
            process_content_or_copy_file_impl,
        )

        def mock_load_config():
            return {
                "lang_merger": {
                    "pending_folder_name": "待翻譯",
                    # ratio 方案：threshold=0.5，允許 zh_cn 觸發 skip
                    "patchouli_effective_translation_threshold": 0.5,
                    "patchouli_skip_en_us_when_zh_cn_exists": True,
                },
                "lm_translator": {"patchouli": {"dir_names": ["patchouli_books"]}},
            }

        # _compute_patchouli_lang_effectiveness 直接呼叫 zf.read(name)，
        # 因此 mock zf.read 的回傳值（不經 read_text_from_zip_fn）
        def read_zh_cn(zf_obj, path):
            # 這個 callback 對 ratio 計算無效，因為 ratio 走 zf.read()
            if "zh_cn" in path:
                return "這是中文介紹"
            return "# Intro"

        mock_reader = MagicMock()
        # 關鍵：reader.list_all() → 決定哪些檔案要被掃描
        mock_reader.list_all.return_value = [
            "assets/patchouli_books/test_book/zh_cn/intro.md",
            "assets/patchouli_books/test_book/en_us/intro.md",
        ]

        # 關鍵：reader.read_bytes() → _compute_patchouli_lang_effectiveness 直接呼叫這個
        # .md 副檔名走純文字 CJK ratio 計算，不走 JSON 解析
        def reader_read_text(path):
            if "zh_cn" in path:
                return "這是中文介紹"
            return "# Intro English"

        def reader_read_bytes(path):
            if "zh_cn" in path:
                return "這是中文介紹".encode()
            return b"# Intro English"

        mock_reader.read_text.side_effect = reader_read_text
        mock_reader.read_bytes.side_effect = reader_read_bytes

        result = process_content_or_copy_file_impl(
            mock_reader,
            input_path="assets/patchouli_books/test_book/en_us/intro.md",
            rules=[],
            output_dir=str(tmp_path / "output"),
            only_process_lang=False,
            all_files_cache=None,
            load_config_fn=mock_load_config,
            recursive_translate_dict_fn=lambda x, rules: x,
            get_text_processor_fn=lambda ext: None,
            write_bytes_atomic_fn=lambda path, data: None,
            write_text_atomic_fn=lambda path, data: None,
            quarantine_copy_fn=lambda **kwargs: None,
            normalize_patchouli_book_root_fn=lambda x: x.strip("/"),
            patch_localized_content_json_fn=lambda *args, **kwargs: {"success": True},
            json_module=MagicMock(),
        )

        # zh_cn 含 CJK，ratio=1.0 >= 0.5，且開關允許 zh_cn 觸發 skip → en_us 應被跳過
        assert result.get("success") is True
        assert "跳過已有" in result.get("log", ""), f"預期 skip，但得到：{result}"

    def test_patchouli_effectiveness_cache(self, tmp_path: Path):
        """驗證同一 book_root 第二次處理時直接用快取，不重算。"""
        from translation_tool.core.lang_merge_content_copy import (
            _patchouli_eff_cache,
            process_content_or_copy_file_impl,
        )

        # 先清除 module-level cache，確保從乾淨狀態開始
        _patchouli_eff_cache.clear()

        def mock_load_config():
            return {
                "lang_merger": {
                    "pending_folder_name": "待翻譯",
                    "patchouli_effective_translation_threshold": 0.5,
                    "patchouli_skip_en_us_when_zh_cn_exists": True,
                },
                "lm_translator": {"patchouli": {"dir_names": ["patchouli_books"]}},
            }

        # 建立含 zh_cn 有效譯文的 mock zip
        mock_reader = MagicMock()
        mock_reader.list_all.return_value = [
            "assets/patchouli_books/test_book/zh_cn/intro.md",
            "assets/patchouli_books/test_book/en_us/intro.md",
            "assets/patchouli_books/test_book/en_us/index.md",
        ]
        read_calls = []

        def reader_read_text(path):
            read_calls.append(path)
            if "zh_cn" in path:
                return "這是中文介紹內容"
            return "# English content"

        def reader_read_bytes(path):
            read_calls.append(path)
            if "zh_cn" in path:
                return "這是中文介紹內容".encode()
            return b"# English content"

        mock_reader.read_text.side_effect = reader_read_text
        mock_reader.read_bytes.side_effect = reader_read_bytes

        # 第一次處理 en_us/intro.md → 應寫入並計算 ratio，reader.read_bytes 被呼叫
        result1 = process_content_or_copy_file_impl(
            mock_reader,
            input_path="assets/patchouli_books/test_book/en_us/intro.md",
            rules=[],
            output_dir=str(tmp_path / "output"),
            only_process_lang=False,
            all_files_cache=None,
            load_config_fn=mock_load_config,
            recursive_translate_dict_fn=lambda x, rules: x,
            get_text_processor_fn=lambda ext: None,
            write_bytes_atomic_fn=lambda path, data: None,
            write_text_atomic_fn=lambda path, data: None,
            quarantine_copy_fn=lambda **kwargs: None,
            normalize_patchouli_book_root_fn=lambda x: x.strip("/"),
            patch_localized_content_json_fn=lambda *args, **kwargs: {"success": True},
            json_module=MagicMock(),
        )

        # 第一次應成功（未 skip，因為 zh_cn ratio >= 0.5 且 allow_zh_cn=True）
        assert result1.get("success") is True
        # reader.read_bytes 應被呼叫若干次（用於 ratio 計算）
        # 重置 call tracker，準備第二次處理
        read_calls.clear()
        # mock already configured with reader_read_bytes, no need to restore

        # 第二次處理同一 book_root 的另一個 en_us 檔 → 應 SKIP（命中快取）
        result2 = process_content_or_copy_file_impl(
            mock_reader,
            input_path="assets/patchouli_books/test_book/en_us/index.md",
            rules=[],
            output_dir=str(tmp_path / "output"),
            only_process_lang=False,
            all_files_cache=None,
            load_config_fn=mock_load_config,
            recursive_translate_dict_fn=lambda x, rules: x,
            get_text_processor_fn=lambda ext: None,
            write_bytes_atomic_fn=lambda path, data: None,
            write_text_atomic_fn=lambda path, data: None,
            quarantine_copy_fn=lambda **kwargs: None,
            normalize_patchouli_book_root_fn=lambda x: x.strip("/"),
            patch_localized_content_json_fn=lambda *args, **kwargs: {"success": True},
            json_module=MagicMock(),
        )

        # 第二次應 skip（命中快取）
        assert result2.get("success") is True
        assert "跳過已有" in result2.get("log", ""), (
            f"預期 SKIP 快取命中，但得到：{result2}"
        )
        # reader.read_bytes 不應再被呼叫（因為快取已命中，不再重新計算 ratio）
        assert len(read_calls) == 0, (
            f"reader.read_bytes 被呼叫了 {len(read_calls)} 次，預期 0 次（快取應命中）"
        )


class TestJsonModuleHandling:
    """測試 JSON 模組處理。"""

    def test_json_loads_with_fallback(self):
        """測試 JSON 解析失敗時的 fallback 行為。"""
        from translation_tool.utils import json_bytes

        valid_json = '{"key": "value"}'
        invalid_json = "not valid json"

        # 有效的 JSON
        result = json_bytes.loads(valid_json.encode("utf-8"))
        assert result == {"key": "value"}

        # 無效的 JSON 會拋出異常
        with pytest.raises(json_bytes.JSONDecodeError):
            json_bytes.loads(invalid_json.encode("utf-8"))


class TestPatchouliIncrementalOutput:
    """Patchouli 輸出只在內容變更時寫入，且快取不跨 reader 共用。"""

    def test_unchanged_patchouli_content_is_not_written_again(self, tmp_path: Path):
        from translation_tool.core.lang_merge_content_copy import (
            _patchouli_eff_cache,
            process_content_or_copy_file_impl,
        )

        _patchouli_eff_cache.clear()
        reader = MagicMock()
        input_path = "assets/patchouli_books/test_book/en_us/intro.md"
        reader.list_all.return_value = [input_path]
        reader.read_text.return_value = "Hello"
        writes: list[tuple[str, str]] = []

        def write_text(path: str, content: str) -> None:
            writes.append((path, content))
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(content, encoding="utf-8")

        def config():
            return {
                "lang_merger": {"pending_folder_name": "待翻譯"},
                "lm_translator": {"patchouli": {"dir_names": ["patchouli_books"]}},
            }

        kwargs = {
            "reader": reader,
            "input_path": input_path,
            "rules": [],
            "output_dir": str(tmp_path / "output"),
            "all_files_cache": [input_path],
            "load_config_fn": config,
            "recursive_translate_dict_fn": lambda content, rules: content,
            "get_text_processor_fn": lambda ext: None,
            "write_bytes_atomic_fn": lambda path, data: Path(path).write_bytes(data),
            "write_text_atomic_fn": write_text,
            "quarantine_copy_fn": lambda **kwargs: None,
            "normalize_patchouli_book_root_fn": lambda value: value,
            "patch_localized_content_json_fn": lambda *args, **kwargs: {
                "success": True
            },
            "json_module": MagicMock(),
            "patchouli_output_dir": str(tmp_path / "patchouli"),
        }

        assert process_content_or_copy_file_impl(**kwargs)["success"]
        assert process_content_or_copy_file_impl(**kwargs)["success"]
        assert len(writes) == 1

    def test_config_is_loaded_once_per_file(self, tmp_path: Path):
        """load_config 每次都深拷貝整份設定；一個檔案不該為了同一份設定讀好幾次。"""
        from translation_tool.core.lang_merge_content_copy import (
            _patchouli_eff_cache,
            process_content_or_copy_file_impl,
        )

        _patchouli_eff_cache.clear()
        reader = MagicMock()
        input_path = "assets/patchouli_books/test_book/en_us/intro.md"
        reader.list_all.return_value = [input_path]
        reader.read_text.return_value = "Hello"
        loads: list[int] = []

        def config():
            loads.append(1)
            return {
                "lang_merger": {"pending_folder_name": "待翻譯"},
                "lm_translator": {"patchouli": {"dir_names": ["patchouli_books"]}},
            }

        def write_text(path: str, content: str) -> None:
            Path(path).parent.mkdir(parents=True, exist_ok=True)
            Path(path).write_text(content, encoding="utf-8")

        result = process_content_or_copy_file_impl(
            reader=reader,
            input_path=input_path,
            rules=[],
            output_dir=str(tmp_path / "output"),
            all_files_cache=[input_path],
            load_config_fn=config,
            recursive_translate_dict_fn=lambda content, rules: content,
            get_text_processor_fn=lambda ext: None,
            write_bytes_atomic_fn=lambda path, data: Path(path).write_bytes(data),
            write_text_atomic_fn=write_text,
            quarantine_copy_fn=lambda **kwargs: None,
            normalize_patchouli_book_root_fn=lambda value: value,
            patch_localized_content_json_fn=lambda *args, **kwargs: {"success": True},
            json_module=MagicMock(),
            patchouli_output_dir=str(tmp_path / "patchouli"),
        )

        assert result["success"]
        assert len(loads) == 1

    def test_patchouli_effectiveness_cache_is_per_merge_run(self):
        from translation_tool.core.lang_merge_content_copy import (
            _compute_patchouli_lang_effectiveness,
        )

        names = ["assets/patchouli_books/test_book/zh_cn/intro.md"]
        reader_a = MagicMock()
        reader_a.read_text.return_value = "這是中文"
        reader_b = MagicMock()
        reader_b.read_text.return_value = "English text"

        result_a = _compute_patchouli_lang_effectiveness(
            reader_a,
            "assets/patchouli_books/test_book/",
            json_module=MagicMock(),
            all_names=names,
            cache_store={},
        )
        result_b = _compute_patchouli_lang_effectiveness(
            reader_b,
            "assets/patchouli_books/test_book/",
            json_module=MagicMock(),
            all_names=names,
            cache_store={},
        )

        assert result_a["zh_cn"] is True
        assert result_b["zh_cn"] is False

    def test_patchouli_effectiveness_is_single_flight_per_run(self):
        from concurrent.futures import ThreadPoolExecutor

        from translation_tool.core.lang_merge_content_copy import (
            _compute_patchouli_lang_effectiveness,
        )

        names = ["assets/patchouli_books/test_book/zh_cn/intro.md"]
        reader = MagicMock()
        reader.read_text.return_value = "這是中文"
        cache = {}

        def compute():
            return _compute_patchouli_lang_effectiveness(
                reader,
                "assets/patchouli_books/test_book/",
                json_module=MagicMock(),
                all_names=names,
                cache_store=cache,
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: compute(), range(2)))

        assert all(result["zh_cn"] for result in results)
        assert reader.read_text.call_count == 1

    def test_different_books_can_compute_in_parallel(self):
        """single-flight 只應合併同一 cache key，不應鎖住所有 books。"""
        import threading
        from concurrent.futures import ThreadPoolExecutor

        from translation_tool.core.lang_merge_content_copy import (
            _compute_patchouli_lang_effectiveness,
        )

        names = [
            "assets/patchouli_books/book_a/zh_cn/intro.md",
            "assets/patchouli_books/book_b/zh_cn/intro.md",
        ]
        barrier = threading.Barrier(2)
        reader = MagicMock()

        def read_text(_name):
            barrier.wait(timeout=2)
            return "這是中文"

        reader.read_text.side_effect = read_text

        def compute(book):
            return _compute_patchouli_lang_effectiveness(
                reader,
                f"assets/patchouli_books/{book}/",
                json_module=MagicMock(),
                all_names=names,
                cache_store={},
            )

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(compute, ("book_a", "book_b")))

        assert all(result["zh_cn"] for result in results)

    def test_patchouli_effectiveness_cache_isolated_by_reader(self):
        from translation_tool.core.lang_merge_content_copy import (
            _compute_patchouli_lang_effectiveness,
            _patchouli_eff_cache,
        )

        _patchouli_eff_cache.clear()
        names = ["assets/patchouli_books/test_book/zh_cn/intro.md"]
        reader_zh = MagicMock()
        reader_zh.read_text.return_value = "這是中文"
        reader_en = MagicMock()
        reader_en.read_text.return_value = "English text"

        result_zh = _compute_patchouli_lang_effectiveness(
            reader_zh,
            "assets/patchouli_books/test_book/",
            threshold=0.5,
            json_module=MagicMock(),
            all_names=names,
            cache_namespace=id(reader_zh),
        )
        result_en = _compute_patchouli_lang_effectiveness(
            reader_en,
            "assets/patchouli_books/test_book/",
            threshold=0.5,
            json_module=MagicMock(),
            all_names=names,
            cache_namespace=id(reader_en),
        )

        assert result_zh["zh_cn"] is True
        assert result_en["zh_cn"] is False


class TestAllFilesCacheOptimization:
    """2026-08-04 性能優化: reader.list_all() 改用 all_files_cache 的單元測試。"""

    def test_uses_all_files_cache_when_provided(self, tmp_path):
        """驗證 process_content_or_copy_file_impl 有 all_files_cache 時，不呼叫 reader.list_all()。"""
        from unittest.mock import MagicMock

        from translation_tool.core.lang_merge_content_copy import (
            process_content_or_copy_file_impl,
        )

        mock_reader = MagicMock()
        mock_reader.list_all.return_value = ["assets/test/config.json"]

        def mock_load_config():
            return {
                "lang_merger": {"pending_folder_name": "待翻譯"},
                "lm_translator": {"patchouli": {"dir_names": ["patchouli_books"]}},
            }

        # 傳入 all_files_cache
        result = process_content_or_copy_file_impl(
            mock_reader,
            input_path="assets/test/config.json",
            rules=[],
            output_dir=str(tmp_path / "output"),
            only_process_lang=False,
            all_files_cache=["assets/test/config.json"],
            load_config_fn=mock_load_config,
            recursive_translate_dict_fn=lambda x, rules: x,
            get_text_processor_fn=lambda ext: None,
            write_bytes_atomic_fn=lambda path, data: None,
            write_text_atomic_fn=lambda path, data: None,
            quarantine_copy_fn=lambda **kwargs: None,
            normalize_patchouli_book_root_fn=lambda x: x,
            patch_localized_content_json_fn=lambda *args, **kwargs: {"success": True},
            json_module=MagicMock(),
        )

        # reader.list_all() 不應被呼叫
        mock_reader.list_all.assert_not_called()
        assert result.get("success") is True

    def test_falls_back_to_list_all_when_cache_is_none(self, tmp_path):
        """驗證 all_files_cache=None 時，仍走 reader.list_all()。"""
        from unittest.mock import MagicMock

        from translation_tool.core.lang_merge_content_copy import (
            process_content_or_copy_file_impl,
        )

        mock_reader = MagicMock()
        mock_reader.list_all.return_value = ["assets/test/config.json"]

        def mock_load_config():
            return {
                "lang_merger": {"pending_folder_name": "待翻譯"},
                "lm_translator": {"patchouli": {"dir_names": ["patchouli_books"]}},
            }

        result = process_content_or_copy_file_impl(
            mock_reader,
            input_path="assets/test/config.json",
            rules=[],
            output_dir=str(tmp_path / "output"),
            only_process_lang=False,
            all_files_cache=None,  # ← None，應 fallback 到 list_all()
            load_config_fn=mock_load_config,
            recursive_translate_dict_fn=lambda x, rules: x,
            get_text_processor_fn=lambda ext: None,
            write_bytes_atomic_fn=lambda path, data: None,
            write_text_atomic_fn=lambda path, data: None,
            quarantine_copy_fn=lambda **kwargs: None,
            normalize_patchouli_book_root_fn=lambda x: x,
            patch_localized_content_json_fn=lambda *args, **kwargs: {"success": True},
            json_module=MagicMock(),
        )

        # reader.list_all() 應被呼叫
        mock_reader.list_all.assert_called_once()
        assert result.get("success") is True

    def test_all_files_cache_identity_with_list_all(self, tmp_path):
        """驗證 all_files_cache 與 reader.list_all() 對 ZIP wrapper 偵測行為一致。"""
        from unittest.mock import MagicMock

        from translation_tool.core.lang_merge_content_copy import (
            process_content_or_copy_file_impl,
        )

        # ZIP 場景: 所有檔案共享一個 wrapper prefix
        wrapper_files = [
            "modpack/assets/modid/lang/zh_cn.json",
            "modpack/assets/modid/lang/en_us.json",
        ]

        def mock_load_config():
            return {
                "lang_merger": {"pending_folder_name": "待翻譯"},
                "lm_translator": {"patchouli": {"dir_names": ["patchouli_books"]}},
            }

        # 用 all_files_cache
        mock1 = MagicMock()
        mock1.list_all.return_value = wrapper_files
        result1 = process_content_or_copy_file_impl(
            mock1,
            input_path="modpack/assets/modid/textures/icon.png",
            rules=[],
            output_dir=str(tmp_path / "output1"),
            only_process_lang=False,
            all_files_cache=wrapper_files,
            load_config_fn=mock_load_config,
            recursive_translate_dict_fn=lambda x, rules: x,
            get_text_processor_fn=lambda ext: None,
            write_bytes_atomic_fn=lambda path, data: None,
            write_text_atomic_fn=lambda path, data: None,
            quarantine_copy_fn=lambda **kwargs: None,
            normalize_patchouli_book_root_fn=lambda x: x,
            patch_localized_content_json_fn=lambda *args, **kwargs: {"success": True},
            json_module=MagicMock(),
        )
        # 用 reader.list_all()
        mock2 = MagicMock()
        mock2.list_all.return_value = wrapper_files
        result2 = process_content_or_copy_file_impl(
            mock2,
            input_path="modpack/assets/modid/textures/icon.png",
            rules=[],
            output_dir=str(tmp_path / "output2"),
            only_process_lang=False,
            all_files_cache=None,
            load_config_fn=mock_load_config,
            recursive_translate_dict_fn=lambda x, rules: x,
            get_text_processor_fn=lambda ext: None,
            write_bytes_atomic_fn=lambda path, data: None,
            write_text_atomic_fn=lambda path, data: None,
            quarantine_copy_fn=lambda **kwargs: None,
            normalize_patchouli_book_root_fn=lambda x: x,
            patch_localized_content_json_fn=lambda *args, **kwargs: {"success": True},
            json_module=MagicMock(),
        )

        # 兩種方式的結果應該一致
        assert result1.get("success") == result2.get("success")


class TestPatchouliEffectivenessAllNames:
    """2026-08-04: _compute_patchouli_lang_effectiveness 接受 all_names 參數。"""

    def test_all_names_avoids_list_all(self):
        """驗證傳入 all_names 時，不呼叫 reader.list_all()。"""
        from unittest.mock import MagicMock

        from translation_tool.core.lang_merge_content_copy import (
            _compute_patchouli_lang_effectiveness,
            _patchouli_eff_cache,
        )

        _patchouli_eff_cache.clear()

        mock_reader = MagicMock()
        mock_reader.list_all.return_value = [
            "assets/patchouli_books/test_book/zh_cn/category.json",
            "assets/patchouli_books/test_book/en_us/category.json",
        ]
        mock_reader.read_text.return_value = "這是中文內容"

        # 傳入 all_names
        result = _compute_patchouli_lang_effectiveness(
            mock_reader,
            book_root="assets/patchouli_books/test_book/",
            threshold=0.5,
            json_module=json_bytes,
            all_names=[
                "assets/patchouli_books/test_book/zh_cn/category.json",
                "assets/patchouli_books/test_book/en_us/category.json",
            ],
        )

        # reader.list_all() 不應被呼叫
        mock_reader.list_all.assert_not_called()
        assert "zh_tw" in result
        assert "zh_cn" in result

    def test_no_all_names_falls_back_to_list_all(self):
        """驗證不傳 all_names 時，仍呼叫 reader.list_all() (向後相容)。"""
        from unittest.mock import MagicMock

        from translation_tool.core.lang_merge_content_copy import (
            _compute_patchouli_lang_effectiveness,
            _patchouli_eff_cache,
        )

        _patchouli_eff_cache.clear()

        mock_reader = MagicMock()
        mock_reader.list_all.return_value = [
            "assets/patchouli_books/test_book/zh_cn/category.json",
        ]
        mock_reader.read_text.return_value = "這是中文內容"

        result = _compute_patchouli_lang_effectiveness(
            mock_reader,
            book_root="assets/patchouli_books/test_book/",
            threshold=0.5,
            json_module=json_bytes,
        )

        # reader.list_all() 應被呼叫 (zh_tw 和 zh_cn 各一次)
        assert mock_reader.list_all.call_count == 2
        assert "zh_tw" in result


class TestBytesHandling:
    """2026-08-05: reader.read_bytes() 回傳 bytes 時，process_content_or_copy_file_impl 必須 decode。"""

    def test_read_bytes_is_decoded_before_str_replace(self, tmp_path):
        """模擬 reader.read_bytes() 回傳 bytes，確認不拋 TypeError。"""
        from unittest.mock import MagicMock

        from translation_tool.core.lang_merge_content_copy import (
            process_content_or_copy_file_impl,
        )

        mock_reader = MagicMock()
        mock_reader.list_all.return_value = ["LICENSE_Test"]
        # read_bytes 回傳 bytes（模擬 LICENSE 檔案）
        mock_reader.read_bytes.return_value = b"License text\nwith newlines\n"

        def mock_load_config():
            return {
                "lang_merger": {"pending_folder_name": "待翻譯"},
                "lm_translator": {"patchouli": {"dir_names": ["patchouli_books"]}},
            }

        output_dir = str(tmp_path / "output")
        result = process_content_or_copy_file_impl(
            mock_reader,
            input_path="LICENSE_Test",
            rules=[],
            output_dir=output_dir,
            only_process_lang=False,
            all_files_cache=["LICENSE_Test"],
            load_config_fn=mock_load_config,
            recursive_translate_dict_fn=lambda x, rules: x,
            get_text_processor_fn=lambda ext: None,
            write_bytes_atomic_fn=lambda path, data: None,
            write_text_atomic_fn=lambda path, data: None,
            quarantine_copy_fn=lambda **kwargs: None,
            normalize_patchouli_book_root_fn=lambda x: x,
            patch_localized_content_json_fn=lambda *args, **kwargs: {"success": True},
            json_module=MagicMock(),
        )

        # 不應拋 TypeError
        assert result.get("success") is True

    def test_read_bytes_with_processor_handles_bytes(self, tmp_path):
        """模擬 processor 路徑：read_bytes 回傳 bytes → decode 後傳給 processor。"""
        from unittest.mock import MagicMock

        from translation_tool.core.lang_merge_content_copy import (
            process_content_or_copy_file_impl,
        )

        processed_content = []

        def mock_processor(raw, translate_fn, rules, path):
            processed_content.append(raw)
            return f"processed: {raw}"

        mock_reader = MagicMock()
        mock_reader.list_all.return_value = ["assets/test/data.txt"]
        mock_reader.read_bytes.return_value = "中文\r\n內容\r\n".encode()

        def mock_load_config():
            return {
                "lang_merger": {"pending_folder_name": "待翻譯"},
                "lm_translator": {"patchouli": {"dir_names": ["patchouli_books"]}},
            }

        output_dir = str(tmp_path / "output")
        result = process_content_or_copy_file_impl(
            mock_reader,
            input_path="assets/test/data.txt",
            rules=[],
            output_dir=output_dir,
            only_process_lang=False,
            all_files_cache=["assets/test/data.txt"],
            load_config_fn=mock_load_config,
            recursive_translate_dict_fn=lambda x, rules: x,
            get_text_processor_fn=lambda ext: mock_processor,
            write_bytes_atomic_fn=lambda path, data: None,
            write_text_atomic_fn=lambda path, data: None,
            quarantine_copy_fn=lambda **kwargs: None,
            normalize_patchouli_book_root_fn=lambda x: x,
            patch_localized_content_json_fn=lambda *args, **kwargs: {"success": True},
            json_module=MagicMock(),
        )

        assert result.get("success") is True
        # processor 應該收到 decode 後的 str
        assert len(processed_content) > 0
        assert isinstance(processed_content[0], str), (
            f"Expected str, got {type(processed_content[0])}"
        )
