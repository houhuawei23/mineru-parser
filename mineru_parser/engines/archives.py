"""压缩包工具：结构完整性校验（缓存与下载内容共用同一判据）。"""

from __future__ import annotations

import io
import zipfile


def is_valid_zip(content: bytes) -> bool:
    """校验字节串是否为结构完整的 zip（打开中央目录并做全量 CRC 校验）。"""
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as zf:
            return zf.testzip() is None
    except (zipfile.BadZipFile, OSError, EOFError):
        return False
