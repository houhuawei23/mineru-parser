"""文件系统原语：原子写入。

所有「写到一半进程崩溃会留下坏文件」的落盘点（缓存 zip、输出 md、下载的 PDF、
图片、状态标记等）统一走本模块，避免每个调用点各写一份实现、语义漂移。

原子语义：先写入同目录的临时文件，成功后 ``os.replace`` 覆盖目标。
读侧因此只会看到「旧版本」或「完整的新版本」，永远不会看到半个文件。
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path


def atomic_write_bytes(path: Path, content: bytes) -> Path:
    """原子地写入字节内容（临时文件 + ``os.replace``），返回目标路径。

    失败时清理临时文件并原样抛出 ``OSError``，由调用方决定降级策略。
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(content)
        os.replace(tmp_path, path)
        tmp_path = None  # 已被 replace 消费
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
    return path


def atomic_write_text(path: Path, text: str, encoding: str = "utf-8") -> Path:
    """原子地写入文本内容，返回目标路径（语义同 :func:`atomic_write_bytes`）。"""
    return atomic_write_bytes(path, text.encode(encoding))
