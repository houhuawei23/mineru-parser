"""Markdown 生成模块单元测试。"""

from pathlib import Path

from mineru_parser.engines.markdown import remove_line_number_blocks


def test_remove_line_number_blocks_removes_number_blocks() -> None:
    """应移除仅含数字行的段落（页边行号）。"""
    md = """First paragraph.

*1   
2   
3   
16*

Second paragraph."""
    result = remove_line_number_blocks(md)
    assert "*1" not in result
    assert "2   " not in result
    assert "First paragraph." in result
    assert "Second paragraph." in result


def test_remove_line_number_blocks_preserves_normal_content() -> None:
    """应保留正常段落。"""
    md = """# Title

Body with numbers 1 and 2 and 3.

More text."""
    result = remove_line_number_blocks(md)
    assert result == md


def test_remove_line_number_blocks_multiple_blocks() -> None:
    """应移除多个行号块。"""
    md = """A

*1
2*

B

*3
4
5*

C"""
    result = remove_line_number_blocks(md)
    assert "A" in result
    assert "B" in result
    assert "C" in result
    assert "*1" not in result
    assert "*3" not in result


# ==================== P1-4 / P1-8 / P1-16：合并、原子写入与真实 zip 往返 ====================


def _make_zip_bytes(files: dict[str, str]) -> bytes:
    """构造真实 zip 字节串（文件名 -> 文本内容）。"""
    import io
    import zipfile

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buf.getvalue()


def _make_png_bytes() -> bytes:
    """生成一个 1x1 PNG 的字节串（真实图片文件）。"""
    import io

    from PIL import Image

    buf = io.BytesIO()
    Image.new("RGB", (1, 1), color="red").save(buf, "PNG")
    return buf.getvalue()


def test_merge_markdown_parts_preserves_caption_line(tmp_path: Path) -> None:
    """片段中图片引用下方的 '> caption' 图注行在合并后保留。"""

    from mineru_parser.engines.markdown import merge_markdown_parts

    part = tmp_path / "part0"
    (part / "images").mkdir(parents=True)
    (part / "full.md").write_text(
        "# Part 1\n\n![image_01](images/image_01.png)\n\n> 图 1：架构图\n\n正文。",
        encoding="utf-8",
    )
    (part / "images" / "image_01.png").write_bytes(_make_png_bytes())

    out = tmp_path / "out"
    merged = merge_markdown_parts([part], out)

    assert "![image_01](images/image_01.png)" in merged
    assert "> 图 1：架构图" in merged
    assert (out / "images" / "image_01.png").exists()
    assert (out / "full.md").exists()
    # 片段目录未被改动
    _shutilus = None  # noqa: F841 — 占位避免误删下方断言
    assert (part / "images" / "image_01.png").exists()


def test_merge_markdown_parts_moves_alt_caption_to_blockquote(tmp_path: Path) -> None:
    """alt 中携带真实图注（非占位）时，迁移为引用下方的 '> caption' 行。"""
    from mineru_parser.engines.markdown import merge_markdown_parts

    part = tmp_path / "part0"
    (part / "images").mkdir(parents=True)
    (part / "full.md").write_text(
        "![原始图注文本](images/image_01.png)", encoding="utf-8"
    )
    (part / "images" / "image_01.png").write_bytes(_make_png_bytes())

    out = tmp_path / "out"
    merged = merge_markdown_parts([part], out)

    assert "![image_01](images/image_01.png)" in merged
    assert "> 原始图注文本" in merged


def test_merge_markdown_parts_keeps_ref_when_image_missing(tmp_path: Path) -> None:
    """图片文件缺失的引用：保留原引用，不重写出断链，也不创建 images 目录。"""
    from mineru_parser.engines.markdown import merge_markdown_parts

    part = tmp_path / "part0"
    part.mkdir(parents=True)
    (part / "full.md").write_text(
        "前文。\n\n![image_01](images/image_01.png)\n\n后文。", encoding="utf-8"
    )
    # 注意：images/image_01.png 故意不存在

    out = tmp_path / "out"
    merged = merge_markdown_parts([part], out)

    assert "![image_01](images/image_01.png)" in merged
    assert not (out / "images").exists()


def test_merge_markdown_parts_renumbers_across_parts(tmp_path: Path) -> None:
    """多片段图片统一重编号（image_01、image_02…），缺图片段不占用编号。"""
    from mineru_parser.engines.markdown import merge_markdown_parts

    part0 = tmp_path / "part0"
    (part0 / "images").mkdir(parents=True)
    (part0 / "full.md").write_text("![image_01](images/image_01.png)", encoding="utf-8")
    (part0 / "images" / "image_01.png").write_bytes(_make_png_bytes())

    # part1 图片缺失（保留原引用）
    part1 = tmp_path / "part1"
    part1.mkdir()
    (part1 / "full.md").write_text("![image_01](images/image_01.png)", encoding="utf-8")

    # part2 正常图片，应接续编号为 image_02
    part2 = tmp_path / "part2"
    (part2 / "images").mkdir(parents=True)
    (part2 / "full.md").write_text("![image_01](images/image_01.png)", encoding="utf-8")
    (part2 / "images" / "image_01.png").write_bytes(_make_png_bytes())

    out = tmp_path / "out"
    merged = merge_markdown_parts([part0, part1, part2], out)

    assert "![image_01](images/image_01.png)" in merged
    assert "![image_02](images/image_02.png)" in merged
    assert (out / "images" / "image_01.png").exists()
    assert (out / "images" / "image_02.png").exists()
    # 原始文件名 image_02 只出现一次（part2 重命名而来）
    assert merged.count("![image_02](images/image_02.png)") == 1


def test_build_markdown_from_zip_real_zip_roundtrip(tmp_path: Path) -> None:
    """真实 zip 往返：zip -> build_markdown_from_zip 落盘 md；再经缓存读写仍可用。"""
    from mineru_parser.engines.cache import get_cached_zip, save_to_cache
    from mineru_parser.engines.markdown import build_markdown_from_zip

    content_list = [
        {"type": "text", "text": "第一段内容。", "page_idx": 0},
        {"type": "text", "text": "第二段内容。", "page_idx": 0},
    ]
    import json

    zip_content = _make_zip_bytes(
        {"doc_content_list.json": json.dumps(content_list, ensure_ascii=False)}
    )

    out_dir = tmp_path / "out"
    md = build_markdown_from_zip(
        zip_content, out_dir, out_dir, output_md_name="full.md"
    )

    assert md is not None and "第一段内容。" in md
    assert (out_dir / "full.md").exists()

    # 缓存写入 -> 读取校验 -> 再次构建出相同 md（真实 zip 往返）
    cache_file = tmp_path / "cache" / "full.zip"
    save_to_cache(cache_file, zip_content)
    cached = get_cached_zip(cache_file)
    assert cached == zip_content
    out2 = tmp_path / "out2"
    md2 = build_markdown_from_zip(cached, out2, out2, output_md_name="full.md")
    assert md2 == md


def test_build_markdown_from_zip_writes_md_atomically(tmp_path: Path) -> None:
    """md 落盘采用 tmp+rename：完成后无临时文件残留。"""
    import json

    from mineru_parser.engines.markdown import build_markdown_from_zip

    content_list = [{"type": "text", "text": "正文。", "page_idx": 0}]
    zip_content = _make_zip_bytes(
        {"doc_content_list.json": json.dumps(content_list, ensure_ascii=False)}
    )
    out_dir = tmp_path / "out"
    build_markdown_from_zip(zip_content, out_dir, out_dir, output_md_name="full.md")
    assert (out_dir / "full.md").exists()
    assert list(out_dir.glob(".*.tmp")) == []


def test_merge_markdown_parts_atomic_write(tmp_path: Path) -> None:
    """合并 md 同样使用原子写入，无 .tmp 残留。"""
    from mineru_parser.engines.markdown import merge_markdown_parts

    part = tmp_path / "part0"
    part.mkdir()
    (part / "full.md").write_text("# Part", encoding="utf-8")
    out = tmp_path / "out"
    merge_markdown_parts([part], out)
    assert (out / "full.md").exists()
    assert list(out.glob(".*.tmp")) == []


def test_merge_markdown_parts_missing_part_md_raises(tmp_path: Path) -> None:
    """片段目录缺少 md：内部不一致，必须报错而不是静默合并出缺内容的文档。"""
    import pytest

    from mineru_parser.engines.markdown import merge_markdown_parts

    good = tmp_path / "p0"
    good.mkdir()
    (good / "full.md").write_text("AAA", encoding="utf-8")
    bad = tmp_path / "p1"
    bad.mkdir()  # 无 full.md

    with pytest.raises(FileNotFoundError, match="片段缺少"):
        merge_markdown_parts([good, bad], tmp_path / "out")
    assert not (tmp_path / "out" / "full.md").exists()


def test_build_markdown_does_not_delete_user_temp_extract_dir(tmp_path: Path) -> None:
    """输出目录中用户已存在的 _temp_extract/ 绝不能被本次运行删除。"""
    import io
    import zipfile

    from mineru_parser.engines.markdown import build_markdown_from_zip

    out = tmp_path / "out"
    user_dir = out / "_temp_extract"
    user_dir.mkdir(parents=True)
    (user_dir / "user_data.txt").write_text("keep me", encoding="utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("full.md", "# hello")
    md = build_markdown_from_zip(buf.getvalue(), out, out)

    assert md is not None
    assert (user_dir / "user_data.txt").read_text(encoding="utf-8") == "keep me"
    # 本次运行的临时解压目录已清理（没有 .mineru_extract_* 残留）
    assert list(out.glob(".mineru_extract_*")) == []
