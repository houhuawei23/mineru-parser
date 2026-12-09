"""工具函数：URL 解析、PDF 下载等。"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path
from urllib.parse import urlparse

import requests
from loguru import logger

# arXiv 摘要页 URL：同时识别新式 id（2402.03300、2402.03300v2）
# 与老式 id（cs/0301012、math.GT/0309136）
ARXIV_ABS_PATTERN = re.compile(
    r"https?://(?:www\.)?arxiv\.org/abs/"
    r"((?:[a-zA-Z][a-zA-Z-]*(?:\.[A-Za-z]{2,6})?/\d{7}|\d{4}\.\d{4,5})(?:v\d+)?)",
    re.IGNORECASE,
)

# 单个 PDF 下载的大小上限（防御性：避免异常大文件/无限流耗尽内存或磁盘）
_MAX_PDF_DOWNLOAD_BYTES = 512 * 1024 * 1024
# 流式下载的分块大小
_DOWNLOAD_CHUNK_SIZE = 256 * 1024
# 最小有效 PDF 内容长度（字节），低于此值视为无效（HTML 错误页等）
_MIN_PDF_BYTES = 100


def _strip_arxiv_version(arxiv_id: str) -> str:
    """去掉 arXiv id 末尾的版本号（``v2``）。"""
    return re.sub(r"v\d+$", "", arxiv_id, flags=re.IGNORECASE)


def arxiv_abs_to_pdf_url(arxiv_url: str) -> str | None:
    """将 arXiv 摘要页 URL 转为 PDF 直链（新式与老式 id 均支持）。"""
    m = ARXIV_ABS_PATTERN.match(arxiv_url.strip())
    if not m:
        return None
    base_id = _strip_arxiv_version(m.group(1))
    return f"https://arxiv.org/pdf/{base_id}.pdf"


def download_pdf_from_url(
    url: str,
    save_path: Path,
    timeout: int = 120,
    max_bytes: int = _MAX_PDF_DOWNLOAD_BYTES,
) -> bool:
    """
    从 URL 下载 PDF 到本地。
    支持 arXiv 摘要链接（自动转为 PDF 链接，含老式 id）及直接 PDF 链接。

    使用流式分块写入临时文件并限制总大小（``max_bytes``），避免异常响应
    整体读入内存；写完后原子替换为最终文件（不留半个 ``.part``）。
    """
    pdf_url = url.strip()
    if ARXIV_ABS_PATTERN.match(pdf_url):
        pdf_url = arxiv_abs_to_pdf_url(pdf_url) or pdf_url
        logger.info(f"已解析 arXiv 链接，PDF 地址: {pdf_url}")

    headers = {
        "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
    }
    save_path.parent.mkdir(parents=True, exist_ok=True)
    # 唯一临时名：并发下载同一 URL 时互不覆盖/互不删除
    fd, tmp_name = tempfile.mkstemp(
        dir=save_path.parent, prefix=f".{save_path.name}.", suffix=".part"
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        with requests.get(
            pdf_url, headers=headers, timeout=timeout, stream=True
        ) as resp:
            resp.raise_for_status()
            total = 0
            with open(tmp_path, "wb") as f:
                for chunk in resp.iter_content(chunk_size=_DOWNLOAD_CHUNK_SIZE):
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > max_bytes:
                        logger.error(
                            f"下载内容超过大小上限 {max_bytes} 字节，已中止: {pdf_url}"
                        )
                        return False
                    f.write(chunk)
            if total < _MIN_PDF_BYTES:
                logger.warning("下载内容过短，可能不是有效 PDF")
                return False
            # 长度够也可能是 HTML 错误页：与 validate_pdf 同一判据（%PDF 魔数）
            with open(tmp_path, "rb") as f:
                head = f.read(1024)
            if b"%PDF" not in head:
                logger.warning("下载内容不是 PDF（缺少 %PDF 头），已丢弃")
                return False
            os.replace(tmp_path, save_path)
        logger.info(f"已下载 PDF: {save_path} ({total / 1024:.1f} KB)")
        return True
    except requests.RequestException as e:
        logger.error(f"下载失败: {e}")
        return False
    finally:
        # 成功 replace 后 tmp 已不存在（no-op）；任何失败路径都清理半成品
        tmp_path.unlink(missing_ok=True)


def resolve_input_to_pdf(
    input_or_url: str,
    output_dir: Path | None = None,
    timeout: int = 120,
) -> tuple[Path | None, str | None]:
    """
    将输入（本地路径或 URL）解析为可用的 PDF 路径及输出 stem。

    :param output_dir: URL 下载的 PDF 保存目录（默认当前工作目录）
    :param timeout: 下载超时（秒）
    :return: (pdf_path, output_stem)
    """
    s = input_or_url.strip()
    if s.startswith("http://") or s.startswith("https://"):
        m = ARXIV_ABS_PATTERN.match(s)
        if m:
            base_id = _strip_arxiv_version(m.group(1))
            # 老式 id 含 ``/``（如 cs/0301012），替换为 ``-`` 保证 stem 可作为文件名
            output_stem = f"arxiv_{base_id.replace('/', '-')}"
        else:
            parsed = urlparse(s)
            name = Path(parsed.path).stem or "downloaded"
            output_stem = f"url_{name}"[:80]

        out_dir = output_dir or Path.cwd()
        save_path = out_dir / f"{output_stem}.pdf"
        if not download_pdf_from_url(s, save_path, timeout=timeout):
            return None, None
        return save_path, output_stem

    path = Path(s)
    if not path.exists():
        logger.error(f"文件不存在: {path}")
        return None, None
    return path, path.stem


def collect_pdf_paths(
    input_path: Path,
    recursive: bool = False,
    include: str = "*.pdf",
    exclude: str = "",
) -> list[Path]:
    """
    收集 PDF 文件路径。
    :param input_path: 输入文件或目录
    :param recursive: 是否递归子目录
    :param include: 包含模式（如 *.pdf）
    :param exclude: 排除模式（正则）
    """
    if input_path.is_file():
        return [input_path] if input_path.suffix.lower() == ".pdf" else []

    pattern = include if include else "*.pdf"
    paths: list[Path] = []
    iterator = input_path.rglob(pattern) if recursive else input_path.glob(pattern)
    for p in iterator:
        if p.is_file() and p.suffix.lower() == ".pdf":
            if exclude and re.search(exclude, str(p)):
                continue
            paths.append(p)
    return sorted(set(paths))
