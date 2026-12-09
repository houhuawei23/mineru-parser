"""图形重裁剪引擎测试：贴边检测、扩张渲染、白边内收与集成路径。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pytest.importorskip("pymupdf", reason="figure_recrop 需要 pymupdf")

import pymupdf  # noqa: E402
from PIL import Image  # noqa: E402

from mineru_parser.engines.figure_recrop import recrop_figures  # noqa: E402

DPI = 200
SCALE = DPI / 72  # pt -> px

# 与真实案例一致的布局：出血图形 bbox 钳制在正文栏 [74, 113, 518, 319]，
# caption 紧随其下，上方有一段正文。
BBOX = (74.0, 113.0, 518.0, 319.0)
CAPTION_BBOX = (72.0, 327.0, 521.0, 350.0)
TEXT_ABOVE_BBOX = (73.0, 80.0, 518.0, 105.0)


def _make_pdf(dest: Path, line_x0: float, line_x1: float) -> None:
    """生成单页 A4 PDF：一条贯穿 bbox 左右边界（或其一）的紫色粗线 + caption。"""
    doc = pymupdf.open()
    page = doc.new_page(width=595.276, height=841.89)
    y = (BBOX[1] + BBOX[3]) / 2
    page.draw_line(
        pymupdf.Point(line_x0, y),
        pymupdf.Point(line_x1, y),
        color=(0.55, 0.2, 0.7),
        width=4,
    )
    page.insert_text(
        pymupdf.Point(CAPTION_BBOX[0] + 2, CAPTION_BBOX[1] + 15),
        "Figure 1. A test caption.",
        fontsize=10,
    )
    page.insert_text(
        pymupdf.Point(TEXT_ABOVE_BBOX[0] + 2, TEXT_ABOVE_BBOX[1] + 15),
        "Body text above the figure.",
        fontsize=10,
    )
    doc.save(str(dest))
    doc.close()


def _make_layout(image_name: str) -> str:
    """构造与 MinerU vlm 产出结构一致的 layout.json。

    注意：caption 是 image block 的内嵌子块（image_caption），不是顶层 block——
    回归案例：内嵌 caption 未纳入扩张障碍时，底部扩张会把 caption 包进图片。
    """
    body = {
        "type": "image_body",
        "bbox": list(BBOX),
        "lines": [
            {
                "bbox": list(BBOX),
                "spans": [
                    {"type": "image", "bbox": list(BBOX), "image_path": image_name}
                ],
            }
        ],
    }
    caption = {
        "type": "image_caption",
        "bbox": list(CAPTION_BBOX),
        "lines": [
            {
                "bbox": list(CAPTION_BBOX),
                "spans": [
                    {
                        "type": "text",
                        "bbox": list(CAPTION_BBOX),
                        "content": "Figure 1. A test caption.",
                    }
                ],
            }
        ],
    }
    return json.dumps(
        {
            "pdf_info": [
                {
                    "page_size": [595.276, 841.89],
                    "preproc_blocks": [],
                    "discarded_blocks": [],
                    "para_blocks": [
                        {"type": "text", "bbox": list(TEXT_ABOVE_BBOX)},
                        {
                            "type": "image",
                            "bbox": list(BBOX),
                            "blocks": [body, caption],
                        },
                    ],
                }
            ]
        }
    )


@pytest.fixture()
def extract_dir(tmp_path: Path):
    """模拟 zip 解压目录：origin.pdf + layout.json + 服务端按 bbox 裁出的 jpg。

    默认线条横跨 50→545pt（出血约 24pt/27pt，且在 30pt 扩张上限内可完整恢复）。
    """
    d = tmp_path / "_temp_extract"
    (d / "images").mkdir(parents=True)
    pdf_path = d / "abcdef_origin.pdf"
    _make_pdf(pdf_path, line_x0=50, line_x1=545)
    (d / "layout.json").write_text(_make_layout("test.jpg"), encoding="utf-8")

    doc = pymupdf.open(str(pdf_path))
    pix = doc[0].get_pixmap(dpi=DPI, clip=pymupdf.Rect(*BBOX))
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    img.save(d / "images" / "test.jpg", "JPEG", quality=95)
    doc.close()
    return d


def test_recrops_clipped_figure(extract_dir: Path):
    """贴边图形被检测并重裁剪：宽度增加、线条完整、caption 未混入。"""
    src = extract_dir / "images" / "test.jpg"
    orig = Image.open(src)
    orig_w, orig_h = orig.size

    fixed = recrop_figures(extract_dir)
    assert fixed == 1

    recropped = Image.open(src)
    w, h = recropped.size
    # 左侧恢复 50→74pt 的线条段，右侧恢复 518→545pt
    assert w > orig_w + int(10 * SCALE), "重裁剪后宽度应显著大于原 bbox 裁剪"
    # caption（y>=327pt）不得混入：内嵌 caption 限制底部扩张；白边内收后
    # 仅剩线条 + padding 的细条。若 caption 被包入，高度会 >600px。
    assert h < 150, f"caption 不应被包进重裁剪结果（高度 {h}px）"
    # 线条完整：整行扫描应有暗像素，且左右两端附近均有内容（未被再次切边）
    gray = recropped.convert("L")
    row = gray.crop((0, max(0, h // 2 - 6), w, min(h, h // 2 + 6)))
    cols_with_ink = [
        x
        for x in range(w)
        if any(row.getpixel((x, dy)) < 200 for dy in range(row.size[1]))
    ]
    assert cols_with_ink, "中线应有线条像素"
    assert min(cols_with_ink) <= 4 * SCALE, "线条左端不应贴边被切"
    assert max(cols_with_ink) >= w - 4 * SCALE - 1, "线条右端不应贴边被切"


def test_skips_clean_figure(tmp_path: Path):
    """内容不贴边的图形不触发重裁剪（图片保持字节不变）。"""
    d = tmp_path / "_temp_extract"
    (d / "images").mkdir(parents=True)
    pdf_path = d / "abcdef_origin.pdf"
    _make_pdf(pdf_path, line_x0=120, line_x1=470)  # 完全在 bbox 内
    (d / "layout.json").write_text(_make_layout("test.jpg"), encoding="utf-8")

    doc = pymupdf.open(str(pdf_path))
    pix = doc[0].get_pixmap(dpi=DPI, clip=pymupdf.Rect(*BBOX))
    img = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    img.save(d / "images" / "test.jpg", "JPEG", quality=95)
    doc.close()

    src = d / "images" / "test.jpg"
    before = src.read_bytes()
    assert recrop_figures(d) == 0
    assert src.read_bytes() == before


def test_missing_materials_is_noop(tmp_path: Path):
    """缺 layout.json / origin.pdf 时静默跳过，不抛异常。"""
    d = tmp_path / "empty"
    d.mkdir()
    assert recrop_figures(d) == 0


def test_real_cache_zip_recrop(tmp_path: Path):
    """真实缓存 zip 冒烟：案例 PDF 第 10 页出血箭头应被修复。

    缓存不存在时跳过（不依赖外部状态）。
    """
    import zipfile

    cache_zip = Path(
        "~/.cache/mineru_parser/vlm/202608-Arxiv-Path-to-Recursive-"
        "Self-Impr_ed769ef6/p1-50.zip"
    ).expanduser()
    if not cache_zip.exists():
        pytest.skip("案例缓存 zip 不存在")
    d = tmp_path / "real"
    with zipfile.ZipFile(cache_zip) as z:
        z.extractall(d)
    target_name = "0c404777a0041448ae3425a046070159177ad2644b70f9d8ea3c25fc6b410436.jpg"
    src = d / "images" / target_name
    orig_w = Image.open(src).size[0]

    fixed = recrop_figures(d)
    assert fixed >= 1
    recropped = Image.open(src)
    assert recropped.size[0] > orig_w, "出血箭头应使宽度增加"


def test_malformed_layout_root_is_noop(tmp_path: Path):
    """layout.json 根节点不是对象：告警并跳过，不抛异常。"""
    d = tmp_path / "malformed"
    d.mkdir()
    _make_pdf(d / "x_origin.pdf", line_x0=50, line_x1=545)
    (d / "layout.json").write_text("[1, 2, 3]", encoding="utf-8")
    assert recrop_figures(d) == 0


def test_non_dict_page_entries_are_skipped(tmp_path: Path):
    """pdf_info 中混入非对象页条目：跳过该页，不影响整体。"""
    d = tmp_path / "mixed"
    d.mkdir()
    _make_pdf(d / "x_origin.pdf", line_x0=50, line_x1=545)
    (d / "layout.json").write_text(
        json.dumps({"pdf_info": ["bad", 42, None]}), encoding="utf-8"
    )
    assert recrop_figures(d) == 0


def test_image_path_cannot_escape_extract_dir(tmp_path: Path):
    """layout.json 的 image_path 指向解压目录外：拒绝，绝不覆写外部文件。"""
    victim = tmp_path / "victim.jpg"
    Image.new("RGB", (30, 30), color="blue").save(victim, "JPEG")
    before = victim.read_bytes()

    d = tmp_path / "work"
    d.mkdir()
    _make_pdf(d / "x_origin.pdf", line_x0=50, line_x1=545)
    (d / "layout.json").write_text(_make_layout(str(victim)), encoding="utf-8")

    assert recrop_figures(d) == 0
    assert victim.read_bytes() == before
