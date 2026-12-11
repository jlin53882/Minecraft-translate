"""測試啟動的 Python 子程序自動載入 SQLite 隔離（``conftest`` 把這個資料夾加進 ``PYTHONPATH``）。"""

import mt_sqlite_guard

mt_sqlite_guard.install_from_env()
