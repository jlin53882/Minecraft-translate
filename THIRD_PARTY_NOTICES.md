# 第三方資料與授權

本檔只說明 printf 格式驗證（`translation_tool/core/java_format.py`、`translation_tool/core/format_tokens.py`、`translation_tool/core/printf_contract.py`）與其測試工具所使用或參考過的第三方資料。專案本身的授權見 [`LICENSE`](LICENSE)（MIT）；執行時相依套件的授權請見各套件。

## 使用中

| 項目 | 授權 | 用途 |
| --- | --- | --- |
| Hypothesis | MPL-2.0 | 僅開發與測試相依（`tests/test_format_properties.py`），不隨程式發佈 |
| OpenJDK `java.util.Formatter` | 規格與 Javadoc | 格式語法的規格依據；JDK 只在測試與 CI 中執行（`tools/java_format_validator/`、`tests/test_java_format_oracle.py`），沒有複製任何 OpenJDK（GPL）程式碼；Python 解析器是依 Java 規格獨立實作 |

## 僅參考規則，未複製程式碼

| 項目 | 授權 | 說明 |
| --- | --- | --- |
| FormatJS `formatjs_java_printf_parser` 0.2.0（github.com/formatjs/formatjs，commit `cd9daefa867152a0cc51ce737a509edb88dcdea9`） | `Cargo.toml` 宣告 BSD-3-Clause；該 commit 的儲存庫根目錄沒有 LICENSE 檔 | 只作為規則參考，沒有複製程式碼 |

## 評估後未採用

| 項目 | 授權 | 說明 |
| --- | --- | --- |
| markdown-it-py 4.3.0 | MIT | 評估後未採用 |
| Checker Framework 4.5.0 | 見該專案 | 評估後未採用 |
| GNU gettext `java-printf-format` | 見該專案 | 評估後未採用 |
