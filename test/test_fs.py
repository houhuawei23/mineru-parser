"""文件系统原语（原子写）单元测试。"""

from pathlib import Path

import pytest

from mineru_parser.engines import fs
from mineru_parser.engines.fs import atomic_write_bytes, atomic_write_text


def test_atomic_write_bytes_overwrites(tmp_path: Path) -> None:
    target = tmp_path / "a.bin"
    target.write_bytes(b"old")
    atomic_write_bytes(target, b"new")
    assert target.read_bytes() == b"new"
    assert list(tmp_path.glob(".*.tmp")) == []


def test_atomic_write_text_creates_parents(tmp_path: Path) -> None:
    target = tmp_path / "nested" / "dir" / "a.txt"
    atomic_write_text(target, "内容")
    assert target.read_text(encoding="utf-8") == "内容"


def test_atomic_write_failure_keeps_old_and_cleans_tmp(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = tmp_path / "a.bin"
    target.write_bytes(b"old")

    def boom(src, dst):
        raise OSError("simulated crash")

    monkeypatch.setattr(fs.os, "replace", boom)
    with pytest.raises(OSError):
        atomic_write_bytes(target, b"new")
    assert target.read_bytes() == b"old"
    assert list(tmp_path.glob(".*.tmp")) == []
