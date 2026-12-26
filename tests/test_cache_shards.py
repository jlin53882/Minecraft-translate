import re
from pathlib import Path

import pytest

from translation_tool.utils import cache_shards, json_bytes


def test_get_active_shard_path_backfills_latest_shard_id(tmp_path: Path):
    type_dir = tmp_path / "lang"
    type_dir.mkdir(parents=True, exist_ok=True)

    (type_dir / "lang_00001.json").write_bytes(json_bytes.dumps({"a": 1}))
    (type_dir / "lang_00003.json").write_bytes(json_bytes.dumps({"b": 2}))

    target = cache_shards._get_active_shard_path(
        type_dir=type_dir,
        cache_type="lang",
        active_shard_file=".active",
    )

    assert target.name == "lang_00003.json"
    assert (type_dir / ".active").read_text(encoding="utf-8").strip() == "00003"


def test_rotate_shard_if_needed_when_full(tmp_path: Path):
    type_dir = tmp_path / "lang"
    type_dir.mkdir(parents=True, exist_ok=True)
    (type_dir / ".active").write_text("00007", encoding="utf-8")

    rotated = cache_shards._rotate_shard_if_needed(
        type_dir=type_dir,
        cache_type="lang",
        data={"k1": {"dst": "v1"}, "k2": {"dst": "v2"}},
        rolling_shard_size=2,
        active_shard_file=".active",
    )

    assert rotated is True
    assert (type_dir / ".active").read_text(encoding="utf-8").strip() == "00008"


def test_save_entries_force_new_shard_writes_timestamp_file(tmp_path: Path):
    type_dir = tmp_path / "lang"
    type_dir.mkdir(parents=True, exist_ok=True)

    (type_dir / ".active").write_text("00001", encoding="utf-8")
    (type_dir / "lang_00001.json").write_bytes(json_bytes.dumps({"old": {"dst": "舊"}}))

    cache_shards._save_entries_to_active_shards(
        type_dir=type_dir,
        cache_type="lang",
        entries={
            "new1": {"src": "a", "dst": "甲"},
            "new2": {"src": "b", "dst": "乙"},
        },
        rolling_shard_size=10,
        active_shard_file=".active",
        force_new_shard=True,
    )

    # .active 不應被修改
    assert (type_dir / ".active").read_text(encoding="utf-8").strip() == "00001"

    # 應該寫入 timestamp 檔案 lang_{mmddHHss}-{N}.json
    timestamp_files = list(type_dir.glob("lang_??????????-*.json"))
    assert len(timestamp_files) == 1, (
        f"expected 1 timestamp file, got {timestamp_files}"
    )
    assert re.match(r"lang_\d{10}-1\.json", timestamp_files[0].name), (
        f"unexpected name: {timestamp_files[0].name}"
    )
    ts_shard = json_bytes.loads(timestamp_files[0].read_bytes())
    assert set(ts_shard.keys()) == {"new1", "new2"}

    # 舊的 lang_00001.json 不應被修改
    shard1 = json_bytes.loads((type_dir / "lang_00001.json").read_bytes())
    assert "old" in shard1


def test_write_json_atomic_tmp_to_target(tmp_path: Path):
    path = tmp_path / "lang" / "lang_00001.json"

    cache_shards._write_json_atomic(path, {"k": {"src": "s", "dst": "d"}})

    assert path.exists()
    assert not path.with_suffix(".tmp").exists()
    assert json_bytes.loads(path.read_bytes()) == {"k": {"src": "s", "dst": "d"}}


@pytest.mark.parametrize(
    "content", [b'{"old": {"dst": "cut', b"", b'["not", "a", "shard"]', b"\xff\xfe"]
)
def test_unreadable_active_shard_is_kept_and_writing_moves_on(tmp_path, content):
    type_dir = tmp_path / "lang"
    type_dir.mkdir()
    (type_dir / ".active").write_text("00001", encoding="utf-8")
    damaged = type_dir / "lang_00001.json"
    damaged.write_bytes(content)
    (type_dir / "lang_00002.json").write_bytes(content)

    _save_new_entry(type_dir)

    assert damaged.read_bytes() == content
    assert (type_dir / "lang_00002.json").read_bytes() == content
    assert json_bytes.loads((type_dir / "lang_00003.json").read_bytes()) == {
        "new": {"dst": "新"}
    }


def test_shard_locked_by_another_program_is_not_replaced(tmp_path, monkeypatch):
    type_dir = tmp_path / "lang"
    type_dir.mkdir()
    (type_dir / ".active").write_text("00001", encoding="utf-8")
    shard = type_dir / "lang_00001.json"
    before = json_bytes.dumps({"old": {"dst": "舊"}})
    shard.write_bytes(before)
    read_bytes = Path.read_bytes

    def locked(self):
        if self == shard:
            raise PermissionError(13, "in use")
        return read_bytes(self)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_bytes", locked)
        _save_new_entry(type_dir)

    assert shard.read_bytes() == before
    assert (type_dir / "lang_00002.json").is_file()


def _save_new_entry(type_dir: Path) -> None:
    cache_shards._save_entries_to_active_shards(
        type_dir=type_dir,
        cache_type="lang",
        entries={"new": {"dst": "新"}},
        rolling_shard_size=10,
        active_shard_file=".active",
    )
