// 開發測試用的 java.util.Formatter 對照工具（不是正式執行的依賴）。
//
// 從 stdin 逐行讀取案例，單一 JVM 批次執行 String.format(Locale.ROOT, ...)，結果寫到 stdout。
// 協定（每個欄位以 Tab 分隔，文字一律 Base64(UTF-8) 編碼，不執行任何輸入內容）：
//
//   輸入：<id> TAB <base64 格式字串> TAB <參數清單>
//   參數清單以 ';' 分隔，每個參數是「型別:值」：
//     S:<base64>  String           I:<int>        L:<long>       BI:<整數>  BigInteger
//     D:<double>  Double           BD:<小數> BigDecimal         C:<碼位>   Character
//     B:true|false Boolean         N  null        T:<epoch 秒>  ZonedDateTime（UTC）
//   輸出：<id> TAB OK TAB <base64 結果>
//         <id> TAB ERR TAB <例外類別簡名> TAB <base64 訊息>
//         <id> TAB SKIP TAB <原因>          （超出資源上限，未執行）
//
// 資源上限：格式字串最長 4096 字元、連續數字最多 4 位（寬度、精度、編號都不會超過 9999）、
// 結果最長 1,000,000 字元；呼叫端另外限制 JVM heap 與 subprocess timeout。
import java.io.BufferedReader;
import java.io.BufferedWriter;
import java.io.InputStreamReader;
import java.io.OutputStreamWriter;
import java.math.BigDecimal;
import java.math.BigInteger;
import java.nio.charset.StandardCharsets;
import java.time.Instant;
import java.time.ZoneOffset;
import java.time.ZonedDateTime;
import java.util.ArrayList;
import java.util.Base64;
import java.util.List;
import java.util.Locale;

public final class FormatOracle {
    private static final int MAX_FORMAT = 4096;
    private static final int MAX_DIGIT_RUN = 4;
    private static final int MAX_OUTPUT = 1_000_000;

    private FormatOracle() {}

    public static void main(String[] argv) throws Exception {
        BufferedReader in = new BufferedReader(new InputStreamReader(System.in, StandardCharsets.UTF_8));
        BufferedWriter out = new BufferedWriter(new OutputStreamWriter(System.out, StandardCharsets.UTF_8));
        String line;
        while ((line = in.readLine()) != null) {
            if (line.isEmpty()) {
                continue;
            }
            out.write(handle(line));
            out.write('\n');
        }
        out.flush();
    }

    private static String handle(String line) {
        String[] parts = line.split("\t", -1);
        String id = parts[0];
        if (parts.length != 3) {
            return id + "\tSKIP\tbad-line";
        }
        String format = decode(parts[1]);
        if (format.length() > MAX_FORMAT) {
            return id + "\tSKIP\tformat-too-long";
        }
        if (longestDigitRun(format) > MAX_DIGIT_RUN) {
            return id + "\tSKIP\tdigit-run";
        }
        Object[] args;
        try {
            args = parseArgs(parts[2]);
        } catch (RuntimeException e) {
            return id + "\tSKIP\tbad-args";
        }
        try {
            String result = String.format(Locale.ROOT, format, args);
            if (result.length() > MAX_OUTPUT) {
                return id + "\tSKIP\toutput-too-long";
            }
            return id + "\tOK\t" + encode(result);
        } catch (RuntimeException e) {
            String message = e.getMessage() == null ? "" : e.getMessage();
            return id + "\tERR\t" + e.getClass().getSimpleName() + "\t" + encode(message);
        }
    }

    private static int longestDigitRun(String text) {
        int longest = 0;
        int run = 0;
        for (int i = 0; i < text.length(); i++) {
            char c = text.charAt(i);
            run = (c >= '0' && c <= '9') ? run + 1 : 0;
            longest = Math.max(longest, run);
        }
        return longest;
    }

    private static Object[] parseArgs(String field) {
        List<Object> values = new ArrayList<>();
        if (field.isEmpty()) {
            return values.toArray();
        }
        for (String item : field.split(";", -1)) {
            int colon = item.indexOf(':');
            String type = colon < 0 ? item : item.substring(0, colon);
            String value = colon < 0 ? "" : item.substring(colon + 1);
            switch (type) {
                case "S" -> values.add(decode(value));
                case "I" -> values.add(Integer.valueOf(value));
                case "L" -> values.add(Long.valueOf(value));
                case "BI" -> values.add(new BigInteger(value));
                case "D" -> values.add(Double.valueOf(value));
                case "BD" -> values.add(new BigDecimal(value));
                case "C" -> values.add(Character.valueOf((char) Integer.parseInt(value)));
                case "B" -> values.add(Boolean.valueOf(value));
                case "N" -> values.add(null);
                case "T" -> values.add(ZonedDateTime.ofInstant(Instant.ofEpochSecond(Long.parseLong(value)), ZoneOffset.UTC));
                default -> throw new IllegalArgumentException("unknown type " + type);
            }
        }
        return values.toArray();
    }

    private static String decode(String value) {
        return new String(Base64.getDecoder().decode(value), StandardCharsets.UTF_8);
    }

    private static String encode(String value) {
        return Base64.getEncoder().encodeToString(value.getBytes(StandardCharsets.UTF_8));
    }
}
