"""Java Formatter 對照工具的 Python 端（開發測試用，正式流程不使用）。

編譯 ``FormatOracle.java`` 到暫存目錄，以單一 JVM 批次送出案例並讀回結果。
需要 ``javac`` 與 ``java``（JDK 17 以上）；找不到時 :func:`find_jdk` 回傳 None，
呼叫端（pytest）以明確原因略過，專用的 CI job 則要求一定要找到。
"""

from __future__ import annotations

import base64
import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

_SOURCE = Path(__file__).with_name("FormatOracle.java")
# JVM 資源上限：heap 與整批的執行時間
_JVM_OPTIONS = ("-Xmx256m", "-Xss1m")
_BATCH_TIMEOUT_SECONDS = 300


@dataclass(frozen=True)
class OracleArg:
    """一個有明確 Java 型別的參數。``kind`` 對應協定的型別代碼（S、I、L、BI…）。"""

    kind: str
    value: object = None

    def encode(self) -> str:
        if self.kind == "N":
            return "N"
        if self.kind == "S":
            return "S:" + _b64(str(self.value))
        if self.kind == "B":
            return "B:" + ("true" if self.value else "false")
        return f"{self.kind}:{self.value}"


@dataclass(frozen=True)
class OracleResult:
    status: str  # OK、ERR、SKIP
    output: str = ""
    exception: str = ""

    @property
    def ok(self) -> bool:
        return self.status == "OK"


@dataclass(frozen=True)
class Jdk:
    java: str
    javac: str
    version: str


def _b64(text: str) -> str:
    return base64.b64encode(text.encode("utf-8")).decode("ascii")


def _unb64(text: str) -> str:
    return base64.b64decode(text).decode("utf-8")


def find_jdk() -> Jdk | None:
    """依 ``JAVA_HOME`` 或 PATH 找 JDK；找不到 ``javac`` 時回傳 None。"""
    home = os.environ.get("JAVA_HOME")
    candidates = []
    if home:
        candidates.append(
            (str(Path(home, "bin", "java")), str(Path(home, "bin", "javac")))
        )
    candidates.append((shutil.which("java") or "", shutil.which("javac") or ""))
    for java, javac in candidates:
        if java and javac and shutil.which(javac) and shutil.which(java):
            completed = subprocess.run(
                [java, "-version"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            first = (completed.stderr or completed.stdout).splitlines()
            return Jdk(java, javac, first[0] if first else "unknown")
    return None


class FormatOracle:
    """編譯並執行對照工具；``run`` 一次送出整批案例。"""

    def __init__(self, jdk: Jdk, work_dir: Path) -> None:
        self.jdk = jdk
        self.classes = work_dir / "oracle-classes"
        self.classes.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            [jdk.javac, "-encoding", "UTF-8", "-d", str(self.classes), str(_SOURCE)],
            check=True,
            capture_output=True,
            timeout=_BATCH_TIMEOUT_SECONDS,
        )

    def run(self, cases: list[tuple[str, list[OracleArg]]]) -> list[OracleResult]:
        lines = [
            f"{number}\t{_b64(fmt)}\t{';'.join(arg.encode() for arg in args)}"
            for number, (fmt, args) in enumerate(cases)
        ]
        completed = subprocess.run(
            [self.jdk.java, *_JVM_OPTIONS, "-cp", str(self.classes), "FormatOracle"],
            input="\n".join(lines) + "\n",
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=_BATCH_TIMEOUT_SECONDS,
            check=True,
        )
        results: dict[int, OracleResult] = {}
        for line in completed.stdout.splitlines():
            parts = line.split("\t")
            number, status = int(parts[0]), parts[1]
            if status == "OK":
                results[number] = OracleResult("OK", output=_unb64(parts[2]))
            elif status == "ERR":
                results[number] = OracleResult("ERR", exception=parts[2])
            else:
                results[number] = OracleResult("SKIP", exception=parts[2])
        if len(results) != len(cases):
            raise RuntimeError(
                f"對照工具只回傳 {len(results)}／{len(cases)} 筆結果：{completed.stderr[:500]}"
            )
        return [results[number] for number in range(len(cases))]
