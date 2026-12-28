"""條目身分：編號在刪除後會被重複使用，跨越等待時間的操作要連同身分一起核對。"""

from __future__ import annotations

import sqlite3

IDENTITY = ("kind", "mc_version", "mod_id", "key")


class EntryIdentityChanged(ValueError):
    """編號已經沒有條目，或給了其他條目使用；訊息可直接顯示給使用者。"""


def check_identity(
    conn: sqlite3.Connection,
    entry_id: int,
    identity: tuple[str, ...],
    en_us: str | None = None,
) -> None:
    """``identity`` 依 :data:`IDENTITY` 的順序；不符就丟出 :class:`EntryIdentityChanged`。

    有給 ``en_us`` 時原文也要相同：同一個鍵刪除後重建，或重新掃描，都可能換成別的原文。
    """
    row = conn.execute(
        f"SELECT {', '.join(IDENTITY)}, en_us FROM entry WHERE id=?", (entry_id,)
    ).fetchone()
    if row is None or tuple(row[:-1]) != tuple(identity):
        raise EntryIdentityChanged(
            "這個條目已經刪除，或編號已經給其他條目使用，沒有繼續。請重新整理後再選取"
        )
    if en_us is not None and row[-1] != en_us:
        raise EntryIdentityChanged(
            "這個條目的原文已經改變，沒有繼續。請重新整理，對照新的原文後再處理"
        )


__all__ = ["IDENTITY", "EntryIdentityChanged", "check_identity"]
