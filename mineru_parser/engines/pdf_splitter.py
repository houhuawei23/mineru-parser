"""PDF 拆分模块：按页数/大小限制切分 PDF。"""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from loguru import logger

# 优先使用 pymupdf：C 实现，对复杂内部结构的 PDF 切分比纯 Python 的 pypdf
# 快数百倍（真实 622 页 PDF 实测：切 50 页 pypdf≈37s，pymupdf≈0.11s）。
# 新版包名为 pymupdf；旧版本只有 fitz 别名（先试新名可避免弃用告警）。
try:
    import pymupdf as fitz  # type: ignore[import-untyped]

    _HAS_FITZ = True
except ImportError:  # pragma: no cover - 旧版 pymupdf / fallback 路径
    try:
        import fitz  # type: ignore[import-untyped,no-redef]

        _HAS_FITZ = True
    except ImportError:
        fitz = None  # type: ignore[assignment]
        _HAS_FITZ = False

from pypdf import PdfReader, PdfWriter

# 允许的页码片段：单页 "12" 或区间 "10-20"
_PAGE_SEGMENT = re.compile(r"^\s*(\d+)\s*(?:-\s*(\d+))?\s*$")


def parse_pages_spec(spec: str, num_pages: int) -> tuple[list[int], list[str]]:
    """
    解析 CLI 页码字符串（1-based），返回 0-based 索引列表（去重、升序）及警告信息。

    格式示例：``10-20,30-40``、``5``、``1-3, 7``。空白会被忽略。

    若某区间上下界颠倒，会自动交换。超出 ``[1, num_pages]`` 的端点会裁剪到文档范围内；
    与文档无交集的片段会跳过并记入警告。

    :param spec: 用户输入，如 ``"10-20,30-40"``
    :param num_pages: PDF 总页数（至少为 1 时才有有效页）
    :return: (page_indices_0based, warning_messages)
    """
    warnings: list[str] = []
    if not spec or not spec.strip():
        return [], ["页码范围为空"]
    if num_pages < 1:
        return [], [f"PDF 无有效页面（总页数 {num_pages}）"]

    pages_1based: set[int] = set()

    for raw in spec.split(","):
        part = raw.strip()
        if not part:
            continue
        m = _PAGE_SEGMENT.match(part)
        if not m:
            warnings.append(f"无法解析的片段，已忽略: {part!r}")
            continue
        a_str, b_str = m.group(1), m.group(2)
        a = int(a_str)
        if b_str is None:
            lo = hi = a
        else:
            b = int(b_str)
            lo, hi = (a, b) if a <= b else (b, a)
            if a > b:
                warnings.append(f"区间 {a}-{b} 上下界已自动调整为 {lo}-{hi}")

        # 与 [1, num_pages] 求交
        eff_lo = max(1, lo)
        eff_hi = min(num_pages, hi)
        if eff_lo > eff_hi:
            warnings.append(
                f"片段 {part} 与文档无交集（文档共 {num_pages} 页），已跳过"
            )
            continue
        if lo < 1 or hi > num_pages:
            warnings.append(
                f"片段 {part} 已裁剪为 {eff_lo}-{eff_hi}（文档共 {num_pages} 页）"
            )
        for p in range(eff_lo, eff_hi + 1):
            pages_1based.add(p)

    sorted_pages = sorted(pages_1based)
    indices = [p - 1 for p in sorted_pages]
    # 仅返回告警，不在函数内记录；由调用方（编排层）决定日志与终端展示。
    return indices, warnings


def _save_page_range(src: Path, start: int, end: int, dest: Path) -> None:
    """
    将 ``src`` 的连续页区间 ``[start, end)``（0-based、左闭右开）写入新 PDF ``dest``。

    优先用 pymupdf（``insert_pdf`` 一次性拷贝连续区间，最快）；不可用时回退 pypdf。
    先写同目录临时文件再 ``os.replace``：中途失败不会留下半个 PDF。
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp"
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        if _HAS_FITZ:
            doc = fitz.open(str(src))
            try:
                out = fitz.open()
                try:
                    out.insert_pdf(doc, from_page=start, to_page=end - 1)
                    out.save(str(tmp), deflate=True)
                finally:
                    out.close()
            finally:
                doc.close()
        else:
            reader = PdfReader(str(src))
            writer = PdfWriter()
            for i in range(start, end):
                writer.add_page(reader.pages[i])
            with open(tmp, "wb") as f:
                writer.write(f)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def _save_page_indices(src: Path, page_indices_0based: list[int], dest: Path) -> None:
    """
    将 ``src`` 的任意页（0-based 列表，可非连续/乱序）按序写入新 PDF ``dest``。

    越界索引会抛出 ``ValueError``。优先用 pymupdf（逐页 ``insert_pdf``），
    不可用时回退 pypdf。原子落盘，失败不留半成品。
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp"
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        if _HAS_FITZ:
            doc = fitz.open(str(src))
            try:
                n = doc.page_count
                for i in page_indices_0based:
                    if i < 0 or i >= n:
                        raise ValueError(f"页索引越界: {i}（PDF 共 {n} 页）")
                out = fitz.open()
                try:
                    for i in page_indices_0based:
                        out.insert_pdf(doc, from_page=i, to_page=i)
                    out.save(str(tmp), deflate=True)
                finally:
                    out.close()
            finally:
                doc.close()
        else:
            reader = PdfReader(str(src))
            n = len(reader.pages)
            writer = PdfWriter()
            for i in page_indices_0based:
                if i < 0 or i >= n:
                    raise ValueError(f"页索引越界: {i}（PDF 共 {n} 页）")
                writer.add_page(reader.pages[i])
            with open(tmp, "wb") as f:
                writer.write(f)
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def extract_pages_to_pdf(
    src: Path,
    page_indices_0based: list[int],
    dest: Path,
) -> None:
    """
    将指定页按顺序写入新 PDF（索引为 0-based，须已在调用方校验范围）。
    """
    if not page_indices_0based:
        raise ValueError("page_indices_0based 不能为空")
    _save_page_indices(src, page_indices_0based, dest)


def validate_pdf(pdf_path: Path) -> str | None:
    """
    预检 PDF 文件有效性：有效返回 ``None``，否则返回中文错误信息。

    依次检查：文件存在且非空 → 前 1024 字节含 ``%PDF`` 头 → 尾部含
    ``startxref`` 且其后有 ``%%EOF``、偏移未越界（截断文件必然缺失；新版 pymupdf
    会静默「修复」截断文件并报告页数，不能只靠能否打开来判断）→ 能打开且页数 > 0。
    供命令层在任何网络调用前拦截损坏/伪装成 .pdf 的文件（如反爬站点返回的 HTML）。
    """
    if not pdf_path.exists():
        return f"文件不存在: {pdf_path}"
    try:
        if pdf_path.stat().st_size <= 0:
            return f"文件为空: {pdf_path}"
    except OSError as e:
        return f"无法读取文件: {pdf_path}（{e}）"

    try:
        with open(pdf_path, "rb") as f:
            head = f.read(1024)
    except OSError as e:
        return f"无法读取文件: {pdf_path}（{e}）"
    if b"%PDF" not in head:
        return f"不是有效的 PDF 文件（缺少 %PDF 头，可能是 HTML 或其他伪装内容）: {pdf_path}"

    # 截断检测：完整 PDF 的尾部含 ``startxref <offset>`` 且其后有 ``%%EOF``。
    # 放在打开检查之前——新版 pymupdf 能「修复」截断文件并报告页数 >= 1，
    # 仅靠打开检查对其失效。用 64KB 窗口而非严格 1024：兼容带尾随数据的
    # 生成器产物，同时截断文件必然缺少 startxref 或 %%EOF。
    try:
        size = pdf_path.stat().st_size
        with open(pdf_path, "rb") as f:
            f.seek(max(0, size - 65536))
            tail = f.read()
    except OSError as e:
        return f"无法读取文件: {pdf_path}（{e}）"
    sx = tail.rfind(b"startxref")
    if sx == -1:
        return f"不是有效的 PDF 文件（缺少 startxref，可能被截断）: {pdf_path}"
    m = re.match(rb"startxref\s+(\d+)", tail[sx:])
    if not m or b"%%EOF" not in tail[sx:]:
        return f"不是有效的 PDF 文件（结尾不完整，可能被截断）: {pdf_path}"
    if int(m.group(1)) >= size:
        return f"不是有效的 PDF 文件（startxref 偏移越界，可能被截断）: {pdf_path}"

    try:
        if _HAS_FITZ:
            doc = fitz.open(str(pdf_path))
            try:
                if doc.page_count < 1:
                    return f"不是有效的 PDF 文件（页数为 0）: {pdf_path}"
            finally:
                doc.close()
        else:
            reader = PdfReader(str(pdf_path))
            if len(reader.pages) < 1:
                return f"不是有效的 PDF 文件（页数为 0）: {pdf_path}"
    except Exception as e:
        return f"不是有效的 PDF 文件（无法解析页数: {e}）: {pdf_path}"
    return None


def get_pdf_info(pdf_path: Path) -> tuple[int, int]:
    """
    获取 PDF 页数和文件大小。

    :return: (num_pages, size_bytes)
    """
    size_bytes = pdf_path.stat().st_size
    if _HAS_FITZ:
        doc = fitz.open(str(pdf_path))
        try:
            return doc.page_count, size_bytes
        finally:
            doc.close()
    reader = PdfReader(str(pdf_path))
    return len(reader.pages), size_bytes


def compute_pages_per_chunk(
    num_pages: int,
    size_bytes: int,
    page_limit: int,
    size_limit_bytes: int,
    target_chunk_pages: int = 0,
) -> int:
    """
    计算每个切分片段的页数（``split_pdf_*`` 与编排层共享的同一份逻辑）。

    - ``target_chunk_pages > 0`` 且页数超过它：以 ``target_chunk_pages`` 为基准（自适应分片）；
      否则以 ``page_limit`` 为基准。
    - 若按基准页数估算的片段大小超过 ``size_limit_bytes``，按页均摊进一步收紧。
    - 始终不超过 ``page_limit``，且至少为 1。

    :return: 每片页数（>=1）
    """
    if target_chunk_pages > 0 and num_pages > target_chunk_pages:
        pages = target_chunk_pages
    else:
        pages = page_limit
    avg_bytes_per_page = size_bytes / num_pages if num_pages else 0
    if avg_bytes_per_page > 0 and pages * avg_bytes_per_page > size_limit_bytes:
        pages = max(1, int(size_limit_bytes / avg_bytes_per_page))
    pages = min(pages, page_limit)
    return max(1, pages)


def chunk_ranges(num_pages: int, pages_per_chunk: int) -> list[tuple[int, int]]:
    """
    按 ``pages_per_chunk`` 把 ``[0, num_pages)`` 划分为半开区间列表 ``[(start, end), ...]``。

    与 :func:`split_pdf_by_limits` / :func:`split_pdf_adaptive` 的切分边界完全一致，
    供编排层推导每个片段覆盖的源页码（用于稳定缓存键）。
    """
    ppc = max(1, pages_per_chunk)
    return [(s, min(s + ppc, num_pages)) for s in range(0, num_pages, ppc)]


def plan_chunk_ranges(
    num_pages: int,
    size_bytes: int,
    page_limit: int,
    size_limit_bytes: int,
    target_chunk_pages: int = 0,
    force_split: bool = False,
) -> list[tuple[int, int]]:
    """切分计划的唯一事实源：返回片段页区间列表。

    ``split_pdf_*``（实际切分）与编排层（缓存键的源页码映射）都从本函数取区间，
    保证「切出来的片段」与「缓存键认为的片段」永远不会错位。

    :param force_split: 为 True 时即使未超硬限制也按计划切分（自适应分片/已判定需切分）
    """
    if not force_split and num_pages <= page_limit and size_bytes <= size_limit_bytes:
        return [(0, num_pages)]
    pages_per_chunk = compute_pages_per_chunk(
        num_pages, size_bytes, page_limit, size_limit_bytes, target_chunk_pages
    )
    return chunk_ranges(num_pages, pages_per_chunk)


def split_pdf_planned(
    pdf_path: Path,
    ranges: list[tuple[int, int]],
    temp_dir: Path,
) -> list[Path]:
    """按给定页区间切分 PDF，返回与 ``ranges`` 一一对应的片段路径列表。"""
    temp_dir.mkdir(parents=True, exist_ok=True)
    stem = pdf_path.stem
    output_paths: list[Path] = []
    for chunk_idx, (start, end) in enumerate(ranges):
        out_path = temp_dir / f"{stem}_part{chunk_idx}.pdf"
        _save_page_range(pdf_path, start, end, out_path)
        output_paths.append(out_path)
        logger.debug(f"已切分: {out_path.name} (页 {start + 1}-{end})")
    return output_paths


def split_pdf_by_limits(
    pdf_path: Path,
    page_limit: int,
    size_limit_bytes: int,
    temp_dir: Path,
) -> list[Path]:
    """
    若 PDF 超出页数或大小限制，按页数切分为多个子 PDF。
    每个子 PDF 不超过 page_limit 页，且尽量不超过 size_limit_bytes（按页均分估算）。

    :param pdf_path: 源 PDF 路径
    :param page_limit: 每片最大页数
    :param size_limit_bytes: 每片最大字节数（200MB ≈ 209715200）
    :param temp_dir: 临时目录，用于存放切分后的 PDF
    :return: 切分后的 PDF 路径列表，若无需切分则返回 [pdf_path]
    """
    num_pages, size_bytes = get_pdf_info(pdf_path)
    ranges = plan_chunk_ranges(num_pages, size_bytes, page_limit, size_limit_bytes)

    # 无需切分：页数和大小均在限制内
    if len(ranges) == 1 and ranges[0] == (0, num_pages):
        return [pdf_path]

    logger.info(
        f"PDF 超出限制（{num_pages} 页、{size_bytes / 1024 / 1024:.1f} MB），将自动切分"
    )
    output_paths = split_pdf_planned(pdf_path, ranges, temp_dir)
    logger.info(f"已切分为 {len(output_paths)} 个片段")
    return output_paths


def split_pdf_adaptive(
    pdf_path: Path,
    target_chunk_pages: int,
    page_limit: int,
    size_limit_bytes: int,
    temp_dir: Path,
) -> list[Path]:
    """
    自适应分片：当 PDF 页数超过 ``target_chunk_pages`` 时切分为该大小的片段，
    即使未超出硬限制（page_limit / file_size_limit_mb），从而并发调用 API 加速解析。

    若 ``target_chunk_pages <= 0`` 或 PDF 页数不超过该值，委托给
    :func:`split_pdf_by_limits`（传统行为）。

    :param pdf_path: 源 PDF 路径
    :param target_chunk_pages: 自适应分片目标页数（>0 时启用）
    :param page_limit: 每片最大页数（硬限制）
    :param size_limit_bytes: 每片最大字节数（硬限制）
    :param temp_dir: 临时目录，用于存放切分后的 PDF
    :return: 切分后的 PDF 路径列表
    """
    num_pages, size_bytes = get_pdf_info(pdf_path)

    # 未启用自适应分片，或 PDF 页数不超过目标值：走传统逻辑
    if target_chunk_pages <= 0 or num_pages <= target_chunk_pages:
        return split_pdf_by_limits(pdf_path, page_limit, size_limit_bytes, temp_dir)

    logger.info(f"自适应分片：{num_pages} 页，目标每片 {target_chunk_pages} 页")
    ranges = plan_chunk_ranges(
        num_pages,
        size_bytes,
        page_limit,
        size_limit_bytes,
        target_chunk_pages,
        force_split=True,
    )
    output_paths = split_pdf_planned(pdf_path, ranges, temp_dir)
    logger.info(f"自适应分片完成：{len(output_paths)} 个片段")
    return output_paths
