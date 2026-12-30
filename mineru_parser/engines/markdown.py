"""Markdown 生成模块：从 JSON 或 zip 提取并生成 Markdown。"""

import io
import re
import shutil
import tempfile
import zipfile
from pathlib import Path

from loguru import logger

from mineru_parser.engines.figure_recrop import recrop_figures as _recrop_figures_in_dir
from mineru_parser.engines.fs import atomic_write_text
from mineru_parser.engines.image_processor import process_images
from mineru_parser.engines.json_parser import (
    content_list_json_to_markdown,
    content_list_v2_to_markdown,
    convert_html_tables_to_markdown,
    find_content_list_json,
    sanitize_text,
)


def _atomic_write_text(path: Path, text: str) -> None:
    """原子写入文本文件（写同目录临时文件 + ``os.replace``）。

    保证读侧看到的 md 要么不存在、要么是完整内容——批量 resume 的
    「输出 md 已存在即视为完成」检查因此安全（不会把截断的半篇当作完成品）。
    """
    atomic_write_text(path, text)


def regenerate_markdown_from_json(
    parsed_dir: Path,
    output_md: Path | None = None,
    include_header: bool = False,
    include_footer: bool = False,
    include_page_number: bool = False,
    include_footnote: bool = True,
    merge_paragraphs: bool = True,
    inline_footnotes: bool = False,
    recrop_figures: bool = True,
) -> str | None:
    """
    从已解压的 MinerU 解析目录中的 JSON 重新生成完整 Markdown。

    :param parsed_dir: 解析输出目录（含 layout.json、*_content_list.json 等）
    :param output_md: 可选，输出 md 路径，默认 parsed_dir/full.md
    :param recrop_figures: 目录内含 layout.json + origin.pdf 时修复被切边图形
    :return: markdown 字符串，失败返回 None
    """
    content_list_json = find_content_list_json(parsed_dir)
    if recrop_figures:
        _recrop_figures_in_dir(parsed_dir)
    content_list_v2 = list(parsed_dir.rglob("content_list_v2.json"))
    markdown: str | None = None

    if content_list_json:
        try:
            markdown = content_list_json_to_markdown(
                content_list_json,
                include_header=include_header,
                include_footer=include_footer,
                include_page_number=include_page_number,
                include_footnote=include_footnote,
                merge_paragraphs=merge_paragraphs,
                inline_footnotes=inline_footnotes,
            )
            logger.debug("已从 content_list JSON 生成 Markdown")
        except Exception as e:
            logger.warning(f"从 content_list JSON 生成失败: {e}")

    if not markdown and content_list_v2:
        try:
            markdown = content_list_v2_to_markdown(
                content_list_v2[0],
                include_header=include_header,
                include_footer=include_footer,
                include_page_number=include_page_number,
                include_footnote=include_footnote,
                merge_paragraphs=merge_paragraphs,
                inline_footnotes=inline_footnotes,
            )
            logger.debug("已从 content_list_v2 JSON 生成 Markdown")
        except Exception as e:
            logger.warning(f"从 content_list_v2 生成失败: {e}")

    if not markdown:
        logger.error("未找到有效的 content_list JSON 文件")
        return None

    markdown = remove_line_number_blocks(markdown)
    markdown = sanitize_text(markdown)
    markdown = convert_html_tables_to_markdown(markdown)
    out_path = output_md or (parsed_dir / "full.md")
    _atomic_write_text(out_path, markdown)
    logger.info(f"已生成 Markdown: {out_path}")
    return markdown


# 行号块正则：匹配仅含数字的行（论文页边行号），如 *1, 2, 3, 58*
_LINE_NUM_LINE_RE = re.compile(r"^\s*\*?\d+\*?\s*$")


def _is_line_number_block(block: str) -> bool:
    """判断段落是否为页边行号块（仅含数字行）。"""
    lines = [ln for ln in block.strip().split("\n") if ln.strip()]
    if not lines:
        return False
    for line in lines:
        stripped = line.strip()
        if not stripped:
            continue
        if not _LINE_NUM_LINE_RE.match(stripped):
            return False
    return True


def remove_line_number_blocks(markdown: str) -> str:
    """
    移除论文页边行号块。这些块由 OCR 误识别为正文，格式为 *1, 2, 3, ... 58* 等。
    """
    blocks = markdown.split("\n\n")
    kept = [b for b in blocks if not _is_line_number_block(b)]
    return "\n\n".join(kept)


def build_markdown_from_zip(
    zip_content: bytes,
    extract_dir: Path,
    output_dir: Path,
    include_header: bool = False,
    include_footer: bool = False,
    include_page_number: bool = False,
    include_footnote: bool = True,
    merge_paragraphs: bool = True,
    inline_footnotes: bool = False,
    output_md_name: str = "full.md",
    images_dir_name: str = "images",
    recrop_figures: bool = True,
    on_content_list=None,
) -> str | None:
    """
    从 zip 内容解压、提取 Markdown、复制图片。优先从 JSON 生成完整 Markdown。

    :param images_dir_name: 图片子目录名（相对 output_dir，单路径段）
    :param recrop_figures: 依据 zip 内 layout.json + origin.pdf 修复被切边图形
    :return: markdown 字符串，失败返回 None
    """
    # 每次运行独占一个唯一子目录：绝不复用/删除固定的 "_temp_extract"
    # （否则可能清掉用户在输出目录里的同名内容，也避免上次崩溃残留污染本次）。
    extract_dir.mkdir(parents=True, exist_ok=True)
    temp_extract_dir = Path(
        tempfile.mkdtemp(dir=extract_dir, prefix=".mineru_extract_")
    )
    try:
        try:
            with zipfile.ZipFile(io.BytesIO(zip_content), "r") as z:
                z.extractall(temp_extract_dir)
        except (zipfile.BadZipFile, OSError) as e:
            # 防御性兜底：正常路径已在下载后校验；直调本函数时也不让坏 zip 裸抛
            logger.error(f"解压解析结果失败: {e}")
            return None

        # 图形重裁剪：修复服务端 layout bbox 切边（仅处理贴边图形，其余不动）
        if recrop_figures:
            _recrop_figures_in_dir(temp_extract_dir)

        # 优先从 JSON 生成
        content_list_json = find_content_list_json(temp_extract_dir)
        content_list_v2 = list(temp_extract_dir.rglob("content_list_v2.json"))
        markdown: str | None = None
        used_content_list: tuple[Path, bool] | None = None

        if content_list_json:
            try:
                markdown = content_list_json_to_markdown(
                    content_list_json,
                    include_header=include_header,
                    include_footer=include_footer,
                    include_page_number=include_page_number,
                    include_footnote=include_footnote,
                    merge_paragraphs=merge_paragraphs,
                    inline_footnotes=inline_footnotes,
                )
                if (
                    on_content_list is not None
                    and markdown
                    and len(
                        [
                            p
                            for p in temp_extract_dir.rglob("*content_list.json")
                            if p.name == "content_list.json"
                            or p.name.endswith("_content_list.json")
                        ]
                    )
                    == 1
                ):
                    used_content_list = (content_list_json, False)
            except Exception as e:
                logger.warning(f"从 JSON 生成 Markdown 失败: {e}")

        if not markdown and content_list_v2:
            try:
                markdown = content_list_v2_to_markdown(
                    content_list_v2[0],
                    include_header=include_header,
                    include_footer=include_footer,
                    include_page_number=include_page_number,
                    include_footnote=include_footnote,
                    merge_paragraphs=merge_paragraphs,
                    inline_footnotes=inline_footnotes,
                )
                if markdown and len(content_list_v2) == 1:
                    used_content_list = (content_list_v2[0], True)
            except Exception as e:
                logger.warning(f"从 content_list_v2 生成失败: {e}")

        if not markdown:
            md_files = list(temp_extract_dir.rglob("*.md"))
            preferred = next((f for f in md_files if f.name == "full.md"), None)
            preferred = preferred or next(
                (f for f in md_files if f.name == "merged.md"), None
            )
            preferred = preferred or (md_files[0] if md_files else None)
            if preferred:
                markdown = preferred.read_text(encoding="utf-8", errors="replace")
                logger.info("使用 zip 内 .md 文件")

        if not markdown:
            logger.error("zip 中未找到 .md 文件或有效 JSON")
            return None

        # 图片后处理：仅保留被引用图片，重命名为 image_xx.png，转 PNG，更新引用格式
        markdown = process_images(
            markdown, temp_extract_dir, output_dir, images_dir_name=images_dir_name
        )

        # 修正行间公式：$$$$ -> $$
        markdown = re.sub(r"\$\$\$\$", "$$", markdown)

        # 移除论文页边行号块
        markdown = remove_line_number_blocks(markdown)

        # 兜底清理：移除所有来源可能混入的控制字符
        markdown = sanitize_text(markdown)

        # 将 HTML 表格转换为 Markdown 表格
        markdown = convert_html_tables_to_markdown(markdown)

        md_path = output_dir / output_md_name
        if on_content_list is not None and used_content_list is not None:
            on_content_list(*used_content_list)
        _atomic_write_text(md_path, markdown)
        logger.info(f"已保存 Markdown: {md_path}")
        return markdown
    finally:
        shutil.rmtree(temp_extract_dir, ignore_errors=True)


def _find_part_image(part_images: Path, old_name: str) -> Path | None:
    """在片段图片目录中定位图片：先精确匹配，再按 stem 匹配其他扩展名。"""
    src = part_images / old_name
    if src.exists():
        return src
    stem = Path(old_name).stem
    for f in sorted(part_images.glob(f"{stem}.*")):
        if f.is_file():
            return f
    return None


def merge_markdown_parts(
    part_dirs: list[Path],
    output_dir: Path,
    output_md_name: str = "full.md",
    images_dir_name: str = "images",
    part_md_name: str = "full.md",
) -> str:
    """
    合并多个解析片段的 Markdown 与图片。
    将各片段的 md 按顺序拼接，并统一重命名图片引用，复制到 output_dir/{images_dir_name}/。
    仅在存在图片时创建图片目录。

    图注约定：与单文件路径一致，真实图注通过图片引用下方的 ``> caption`` 行保留；
    片段 md 中 alt 为纯占位（image_XX）时视为无图注。图片文件缺失的引用**原样保留**
    （不重写出断链）。

    :param part_dirs: 各片段输出目录（含 part_md_name 与 images_dir_name/）
    :param output_dir: 最终输出目录
    :param output_md_name: 输出 Markdown 文件名，如 xx.md
    :param images_dir_name: 图片子目录名
    :param part_md_name: 片段中的 md 文件名
    :return: 合并后的 Markdown 字符串
    """
    from mineru_parser.engines.image_processor import IMAGE_REF_PATTERN

    # 匹配 {images_dir_name}/image_xx.png
    esc = re.escape(images_dir_name)
    img_path_re = re.compile(rf"{esc}/(image_\d+\.png)", re.IGNORECASE)
    # 纯占位 alt（image_processor 的产物），不视作图注
    placeholder_alt_re = re.compile(r"image[_ ]?\d*", re.IGNORECASE)
    parts_md: list[str] = []
    missing_parts: list[Path] = []
    total_img_idx = 0
    images_dir = output_dir / images_dir_name
    images_dir_created = False

    for part_dir in part_dirs:
        md_path = part_dir / part_md_name
        if not md_path.exists():
            # 片段目录来自「解析成功」的结果：缺 md 属内部不一致，
            # 不能静默合并出一个缺内容的文档当成功返回。
            missing_parts.append(md_path)
            continue

        md = md_path.read_text(encoding="utf-8", errors="replace")
        part_images = part_dir / images_dir_name

        # 按出现顺序收集该片段中的图片引用；
        # 仅为「图片文件真实存在」的引用分配新名并重写，缺失的保留原引用。
        refs = IMAGE_REF_PATTERN.findall(md)
        name_map: dict[str, str] = {}  # 旧名 -> 新名
        for _cap, path in refs:
            m = img_path_re.search(path)
            if not m:
                continue
            old_name = m.group(1)
            if old_name in name_map:
                continue
            if _find_part_image(part_images, old_name) is None:
                logger.warning(f"片段图片缺失，保留原引用: {part_images / old_name}")
                continue
            total_img_idx += 1
            name_map[old_name] = f"image_{total_img_idx:02d}.png"

        # 替换 Markdown 中的引用（name_map 以默认参绑定，避免闭包晚绑定循环变量）
        def replacer(m: re.Match[str], name_map: "dict[str, str]" = name_map) -> str:
            alt = m.group(1).strip()
            path = m.group(2)
            mm = img_path_re.search(path)
            if not mm:
                return m.group(0)
            new_name = name_map.get(mm.group(1))
            if not new_name:
                return m.group(0)
            new_ref = f"![{Path(new_name).stem}]({images_dir_name}/{new_name})"
            # 原 alt 为真实图注时迁移到 "> caption" 行（与单文件路径约定一致）
            if alt and not placeholder_alt_re.fullmatch(alt):
                new_ref += f"\n\n> {alt}"
            return new_ref

        md = IMAGE_REF_PATTERN.sub(replacer, md)

        # 复制图片（仅在存在图片时创建 images 目录）
        for old_name, new_name in name_map.items():
            if not images_dir_created:
                images_dir.mkdir(parents=True, exist_ok=True)
                images_dir_created = True
            src = _find_part_image(part_images, old_name)
            if src is not None:
                shutil.copy2(src, images_dir / new_name)

        parts_md.append(md)

    if missing_parts:
        raise FileNotFoundError(
            f"片段缺少 {part_md_name}: " + ", ".join(str(p) for p in missing_parts)
        )

    merged = "\n\n".join(parts_md)
    md_path = output_dir / output_md_name
    _atomic_write_text(md_path, merged)
    logger.info(f"已合并 {len(part_dirs)} 个片段，共 {total_img_idx} 张图片")
    return merged
