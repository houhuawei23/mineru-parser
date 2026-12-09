"""图形重裁剪引擎：修复 MinerU 服务端按 layout bbox 裁剪导致的出血图形边缘截断。

背景：MinerU 服务端按布局检测 bbox（被钳制到正文栏宽）渲染 image/chart/table
图片，「出血式」排版的图形（箭头、色块延伸到栏边界之外）会被切边。

修复原理：zip 内自带 ``layout.json``（PDF pt 坐标 bbox + 相邻 block 信息）与
``*_origin.pdf``（原始页面），可在本地：

1. 按原 bbox 渲染并检测「内容贴边」（边界带上非白像素占比超阈值 = 被切的可疑信号）；
2. 贴边时用更大的区域重渲染——每侧扩张量受相邻 block（不侵入 caption/正文）与
   页面边界约束；
3. 在扩张渲染图上从外向内白边内收，找到真实内容边界后回补安全 padding。

由于最终裁剪框 = 非白内容 bbox + padding，该机制只可能多留白，绝不会切内容。

任何失败只告警不抛出——图形修复不应中断解析主流程。
"""

from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path

from loguru import logger
from PIL import Image

try:  # 优先新版 API，避免 fitz 弃用告警；旧版本 pymupdf 才有 fitz 别名
    import pymupdf as _fitz

    _HAS_FITZ = True
except ImportError:  # pragma: no cover
    try:
        import fitz as _fitz  # type: ignore[no-redef]

        _HAS_FITZ = True
    except ImportError:
        _fitz = None  # type: ignore[assignment]
        _HAS_FITZ = False

# 渲染 DPI（与 MinerU 服务端裁剪一致，实测 1234px / 444pt ≈ 200）
RENDER_DPI = 200
# 灰度 >= 该值视为白
_WHITE_THS = 245
# 贴边检测的边界带宽度（px）
_EDGE_BAND_PX = 2
# 边界带内非白像素占比超过该值 → 判定内容贴边（疑似被切）
_EDGE_TOUCH_RATIO = 0.004
# 白边内收后回补的安全 padding（px）
_TRIM_PAD_PX = 6
# 重渲染时 bbox 每侧最大扩张（pt）
_EXPAND_PAD_PT = 30.0
# 扩张后与相邻 block 保持的最小间隔（pt）
_BLOCK_GAP_PT = 3.0

# 含位图产出的 block 类型（table/chart 同样由服务端按 bbox 渲染，一并处理）
_FIGURE_TYPES = {"image", "chart", "table"}


def _find_file(root: Path, name: str) -> Path | None:
    """在目录中查找文件名（先按 zip 布局直猜，失败再递归）。

    结果必须位于 ``root`` 内：``name`` 来自 zip 内的 layout.json / markdown，
    可能是绝对路径或含 ``..``，绝不能借此读写解压目录之外的文件。
    """
    root_resolved = root.resolve()

    def _confined(p: Path) -> Path | None:
        try:
            resolved = p.resolve()
        except OSError:
            return None
        if resolved.is_relative_to(root_resolved) and resolved.is_file():
            return resolved
        return None

    direct = _confined(root / name)
    if direct is not None:
        return direct
    # 绝对路径/越界路径不允许再走递归兜底（只按 basename 在 root 内搜索）
    base_name = Path(name).name
    if not base_name:
        return None
    for p in root.rglob(base_name):
        found = _confined(p)
        if found is not None:
            return found
    return None


def _collect_bboxes(page: dict) -> list[list[float]]:
    """收集页面所有 block 及其嵌套子块（caption 等）的 bbox，作为扩张障碍。

    caption 是 figure block 的内嵌子块而非独立顶层 block，必须一并纳入，
    否则底部扩张会把 caption 文字包进重裁剪结果。
    """
    bboxes: list[list[float]] = []
    for blk in page.get("para_blocks", []):
        if blk.get("bbox"):
            bboxes.append(blk["bbox"])
        for sub in blk.get("blocks", []):
            if sub.get("bbox"):
                bboxes.append(sub["bbox"])
    return bboxes


def _iter_figure_images(page: dict):
    """产出页面中 figure 类 block 的 (body_bbox, image_path) 对。"""
    for blk in page.get("para_blocks", []):
        if blk.get("type") not in _FIGURE_TYPES:
            continue
        for sub in blk.get("blocks", []):
            if not sub.get("type", "").endswith("_body"):
                continue
            body_bbox = sub.get("bbox")
            for line in sub.get("lines", []):
                for span in line.get("spans", []):
                    img_path = span.get("image_path")
                    if img_path:
                        yield span.get("bbox") or body_bbox, img_path


def _dark_ratio(gray_img: Image.Image, box: tuple[int, int, int, int]) -> float:
    """区域中灰度 < _WHITE_THS 的像素占比。"""
    region = gray_img.crop(box)
    hist = region.histogram()
    dark = sum(hist[:_WHITE_THS])
    total = region.size[0] * region.size[1]
    return dark / total if total else 0.0


def _edge_touched(gray_img: Image.Image) -> bool:
    """检测内容是否贴到图片边界（疑似被上游 bbox 切边）。"""
    w, h = gray_img.size
    band = _EDGE_BAND_PX
    if w <= band * 2 or h <= band * 2:
        return False
    bands = [
        (0, 0, band, h),  # left
        (w - band, 0, w, h),  # right
        (0, 0, w, band),  # top
        (0, h - band, w, h),  # bottom
    ]
    return any(_dark_ratio(gray_img, box) > _EDGE_TOUCH_RATIO for box in bands)


def _limit_expand(
    bbox: tuple[float, float, float, float],
    others: list[list[float]],
    side: str,
) -> float:
    """某侧允许的扩张量（pt）：不越过投影方向重叠的相邻 block，留 _BLOCK_GAP_PT。"""
    x0, y0, x1, y1 = bbox
    limit = _EXPAND_PAD_PT
    for ob in others:
        ox0, oy0, ox1, oy1 = ob[0], ob[1], ob[2], ob[3]
        if side in ("left", "right"):
            if min(y1, oy1) - max(y0, oy0) <= 0:  # 垂直方向无重叠，非同向邻居
                continue
        else:
            if min(x1, ox1) - max(x0, ox0) <= 0:
                continue
        if side == "left" and ox1 <= x0 + 1:
            limit = min(limit, x0 - ox1 - _BLOCK_GAP_PT)
        elif side == "right" and ox0 >= x1 - 1:
            limit = min(limit, ox0 - x1 - _BLOCK_GAP_PT)
        elif side == "top" and oy1 <= y0 + 1:
            limit = min(limit, y0 - oy1 - _BLOCK_GAP_PT)
        elif side == "bottom" and oy0 >= y1 - 1:
            limit = min(limit, oy0 - y1 - _BLOCK_GAP_PT)
    return max(0.0, limit)


def _content_trim(img: Image.Image) -> Image.Image | None:
    """从外向内白边内收到真实内容边界，回补 _TRIM_PAD_PX 安全 padding。"""
    gray = img.convert("L")
    mask = gray.point(lambda p: 255 if p < _WHITE_THS else 0)
    bb = mask.getbbox()  # 非白内容的外接框
    if bb is None:  # 全白（渲染异常），放弃
        return None
    left, top, right, bottom = bb
    left = max(0, left - _TRIM_PAD_PX)
    top = max(0, top - _TRIM_PAD_PX)
    right = min(img.size[0], right + _TRIM_PAD_PX)
    bottom = min(img.size[1], bottom + _TRIM_PAD_PX)
    return img.crop((left, top, right, bottom))


def _save_same_format(img: Image.Image, dest: Path) -> None:
    """按原扩展名原子保存（服务端产出为 .jpg；后续 process_images 统一转 PNG）。"""
    fd, tmp_name = tempfile.mkstemp(
        dir=dest.parent, prefix=f".{dest.name}.", suffix=dest.suffix or ".tmp"
    )
    os.close(fd)
    tmp = Path(tmp_name)
    try:
        if dest.suffix.lower() in (".jpg", ".jpeg"):
            img.convert("RGB").save(tmp, "JPEG", quality=95)
        else:
            img.save(tmp, "PNG")
        os.replace(tmp, dest)
    finally:
        tmp.unlink(missing_ok=True)


def recrop_figures(temp_extract_dir: Path, dpi: int = RENDER_DPI) -> int:
    """在 zip 解压目录内就地重裁剪被切的图形图片，返回修复的图片数。

    目录需同时含 ``layout.json`` 与 ``*_origin.pdf``，缺一则跳过（debug 日志）。
    """
    if not _HAS_FITZ:
        logger.debug("pymupdf 不可用，跳过图形重裁剪")
        return 0
    layout_path = _find_file(temp_extract_dir, "layout.json")
    origin_candidates = list(temp_extract_dir.rglob("*_origin.pdf"))
    origin_path = origin_candidates[0] if origin_candidates else None
    if layout_path is None or origin_path is None:
        logger.debug("解压目录缺少 layout.json / origin.pdf，跳过图形重裁剪")
        return 0

    try:
        data = json.loads(layout_path.read_text(encoding="utf-8"))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"读取 layout.json 失败，跳过图形重裁剪: {e}")
        return 0
    if not isinstance(data, dict):
        logger.warning("layout.json 根节点不是对象，跳过图形重裁剪")
        return 0
    try:
        doc = _fitz.open(str(origin_path))
    except Exception as e:  # noqa: BLE001
        logger.warning(f"打开 origin.pdf 失败，跳过图形重裁剪: {e}")
        return 0

    fixed = 0
    pages = data.get("pdf_info") or []
    try:
        if not isinstance(pages, list):
            logger.warning("layout.json 的 pdf_info 不是列表，跳过图形重裁剪")
            return 0
        for page_idx, page in enumerate(pages):
            if page_idx >= doc.page_count:
                break
            if not isinstance(page, dict):
                continue
            fitz_page = doc[page_idx]
            page_rect = fitz_page.rect
            try:
                for body_bbox, img_path in _iter_figure_images(page):
                    if not body_bbox or len(body_bbox) != 4:
                        continue
                    src = _find_file(temp_extract_dir, img_path)
                    if src is None:
                        logger.debug(f"重裁剪跳过：找不到图片文件 {img_path}")
                        continue
                    # 扩张障碍：全页 block/子块 bbox，剔除自身 body，避免自我限制
                    others = [
                        b
                        for b in _collect_bboxes(page)
                        if list(map(float, b)) != list(map(float, body_bbox))
                    ]
                    try:
                        if _recrop_one(
                            fitz_page, page_rect, body_bbox, others, src, dpi
                        ):
                            fixed += 1
                    except Exception as e:  # noqa: BLE001 — 单图失败不影响其余
                        logger.warning(f"重裁剪失败 {img_path}: {e}")
            except Exception as e:  # noqa: BLE001 — 单页结构异常不影响其余页
                logger.warning(f"第 {page_idx + 1} 页重裁剪失败，跳过: {e}")
    finally:
        doc.close()
    if fixed:
        logger.info(f"图形重裁剪：修复了 {fixed} 张被 layout bbox 切边的图片")
    return fixed


def _recrop_one(
    page,  # pymupdf.Page
    page_rect,  # pymupdf.Rect
    bbox: list[float],
    others: list[list[float]],
    src: Path,
    dpi: int,
) -> bool:
    """处理单张图片：贴边检测 → 扩张渲染 → 白边内收 → 覆写源文件。"""
    x0, y0, x1, y1 = bbox
    clip = page_rect & _fitz.Rect(x0, y0, x1, y1)
    if clip.is_empty or clip.width <= 0 or clip.height <= 0:
        return False

    # 1) 按原 bbox 渲染，检测内容贴边
    pix = page.get_pixmap(dpi=dpi, clip=clip)
    original = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    if not _edge_touched(original.convert("L")):
        return False

    # 2) 扩张区域：每侧受相邻 block 与页面边界约束
    left = _limit_expand(bbox, others, "left")
    right = _limit_expand(bbox, others, "right")
    top = _limit_expand(bbox, others, "top")
    bottom = _limit_expand(bbox, others, "bottom")
    expanded = _fitz.Rect(
        max(page_rect.x0 + 1, x0 - left),
        max(page_rect.y0 + 1, y0 - top),
        min(page_rect.x1 - 1, x1 + right),
        min(page_rect.y1 - 1, y1 + bottom),
    )
    if expanded.is_empty or (
        expanded.width <= clip.width + 0.5 and expanded.height <= clip.height + 0.5
    ):
        logger.debug(f"贴边但无扩张空间，保持原图: {src.name}")
        return False

    # 3) 渲染扩张区域 → 白边内收 + 安全 padding
    pix2 = page.get_pixmap(dpi=dpi, clip=expanded)
    grown = Image.frombytes("RGB", (pix2.width, pix2.height), pix2.samples)
    trimmed = _content_trim(grown)
    if trimmed is None:
        return False

    # 4) 覆写源文件（后续 process_images 照常取用）
    _save_same_format(trimmed, src)
    logger.debug(
        f"重裁剪 {src.name}: bbox {clip.width:.0f}x{clip.height:.0f}pt "
        f"→ {trimmed.size[0]}x{trimmed.size[1]}px"
    )
    return True
