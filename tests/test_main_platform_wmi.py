"""啟動時不可經 WMI 查詢系統資訊：WMI 忙碌時會讓視窗晚數秒到二十幾秒才出現。"""

import os
import platform
import subprocess
import sys
from pathlib import Path

import pytest

import main

ROOT = Path(main.__file__).resolve().parent

# 以腳本方式執行 main.py，只把 ft.run 換成查詢系統資訊；期間任何 WMI 查詢都算失敗。
_RUN_ENTRY = """
import platform, runpy, sys

def forbidden(*keys):
    print("WMI-QUERIED", keys)
    raise OSError("unexpected WMI query")

platform._wmi_query = forbidden
import flet as ft

platform._uname_cache = None
ft.run = lambda *a, **k: print("SYSTEM", platform.system(), bool(platform.machine()))
runpy.run_path(sys.argv[1], run_name="__main__")
"""


def test_disabled_queries_fall_back_without_wmi(monkeypatch):
    calls = []
    monkeypatch.setattr(
        platform, "_wmi_query", lambda *keys: calls.append(keys), raising=False
    )
    monkeypatch.setattr(platform, "_uname_cache", None)
    monkeypatch.setattr(platform, "_platform_cache", {})
    expected = {"win32": "Windows", "linux": "Linux", "darwin": "Darwin"}

    main.disable_platform_wmi_queries()

    with pytest.raises(OSError, match="WMI query disabled"):
        platform._wmi_query("CPU", "Architecture")
    assert platform.system() == expected.get(sys.platform, platform.system())
    assert platform.machine()
    assert platform.release()
    assert platform.platform()
    assert calls == []


def test_python_without_wmi_helper_is_left_alone(monkeypatch):
    monkeypatch.delattr(platform, "_wmi_query", raising=False)

    main.disable_platform_wmi_queries()

    assert not hasattr(platform, "_wmi_query")


@pytest.mark.skipif(sys.platform != "win32", reason="只有 Windows 會查詢 WMI")
def test_entry_point_disables_wmi_before_flet_runs(tmp_path):
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _RUN_ENTRY, str(ROOT / "main.py")],
        cwd=ROOT,
        env={
            **os.environ,
            "MCT_DATA_DIR": str(tmp_path),
            "PYTHONPATH": str(ROOT),
            "FLET_FORCE_WEB_SERVER": "",
        },
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert "SYSTEM Windows True" in result.stdout
    assert "WMI-QUERIED" not in result.stdout
