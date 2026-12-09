"""图片后处理模块单元测试。"""

import tempfile
from pathlib import Path

from PIL import Image

from mineru_parser.engines.image_processor import extract_image_refs, process_images


def test_extract_image_refs_empty() -> None:
    """空文本应返回空列表。"""
    assert extract_image_refs("") == []
    assert extract_image_refs("no images here") == []


def test_extract_image_refs_single() -> None:
    """应正确提取单个图片引用。"""
    md = "![Figure 1](images/abc.jpg)"
    refs = extract_image_refs(md)
    assert refs == [("Figure 1", "images/abc.jpg")]


def test_extract_image_refs_multiple() -> None:
    """应按顺序提取多个引用。"""
    md = """text
![a](images/1.jpg)
more
![b](images/2.png)
"""
    refs = extract_image_refs(md)
    assert refs == [("a", "images/1.jpg"), ("b", "images/2.png")]


def test_extract_image_refs_empty_caption() -> None:
    """空 caption 也应提取。"""
    md = "![](images/x.jpg)"
    refs = extract_image_refs(md)
    assert refs == [("", "images/x.jpg")]


def test_process_images_no_refs() -> None:
    """无图片引用时应原样返回。"""
    with tempfile.TemporaryDirectory() as d:
        temp_dir = Path(d) / "temp"
        out_dir = Path(d) / "out"
        temp_dir.mkdir()
        out_dir.mkdir()
        result = process_images("no images", temp_dir, out_dir)
        assert result == "no images"


def test_process_images_rename_and_convert() -> None:
    """应重命名、转 PNG 并更新引用格式。"""
    with tempfile.TemporaryDirectory() as d:
        temp_dir = Path(d) / "temp"
        out_dir = Path(d) / "out"
        temp_dir.mkdir()
        out_dir.mkdir()
        # 创建测试图片
        img_path = temp_dir / "test.jpg"
        Image.new("RGB", (10, 10), color="red").save(img_path, "JPEG")

        md = "![Caption](test.jpg)"
        result = process_images(md, temp_dir, out_dir)

        assert "![image_01](images/image_01.png)" in result
        assert "> Caption" in result
        assert (out_dir / "images" / "image_01.png").exists()
        assert not (out_dir / "images" / "test.jpg").exists()


def test_process_images_preserves_mermaid_block() -> None:
    """图片后处理应保留 mermaid 代码块。"""
    with tempfile.TemporaryDirectory() as d:
        temp_dir = Path(d) / "temp"
        out_dir = Path(d) / "out"
        temp_dir.mkdir()
        out_dir.mkdir()
        img_path = temp_dir / "test.jpg"
        Image.new("RGB", (10, 10), color="red").save(img_path, "JPEG")

        md = """![Caption](test.jpg)

```mermaid
graph TD
  A --> B
```"""
        result = process_images(md, temp_dir, out_dir)

        assert "![image_01](images/image_01.png)" in result
        assert "```mermaid" in result
        assert "graph TD" in result
        assert "<details>" not in result
        assert "</details>" not in result


def test_process_images_custom_dir_name() -> None:
    """images_dir_name="pics"：图片写入 pics/ 且引用随之更新。"""
    with tempfile.TemporaryDirectory() as d:
        temp_dir = Path(d) / "temp"
        out_dir = Path(d) / "out"
        temp_dir.mkdir()
        out_dir.mkdir()
        img_path = temp_dir / "test.jpg"
        Image.new("RGB", (10, 10), color="red").save(img_path, "JPEG")

        result = process_images(
            "![Caption](test.jpg)", temp_dir, out_dir, images_dir_name="pics"
        )

        assert "![image_01](pics/image_01.png)" in result
        assert (out_dir / "pics" / "image_01.png").exists()
        assert not (out_dir / "images").exists()


def test_process_images_missing_source_removes_ref() -> None:
    """源图片不存在：移除该引用，不影响其余文本。"""
    with tempfile.TemporaryDirectory() as d:
        temp_dir, out_dir = Path(d) / "temp", Path(d) / "out"
        temp_dir.mkdir()
        out_dir.mkdir()
        result = process_images("before ![cap](missing.jpg) after", temp_dir, out_dir)
        assert "missing.jpg" not in result
        assert "before" in result and "after" in result
        assert not (out_dir / "images").exists()


def test_process_images_corrupt_source_removes_ref() -> None:
    """图片损坏（无法打开）：转换失败，引用被移除且不产出断链文件。"""
    with tempfile.TemporaryDirectory() as d:
        temp_dir, out_dir = Path(d) / "temp", Path(d) / "out"
        temp_dir.mkdir()
        out_dir.mkdir()
        (temp_dir / "bad.jpg").write_bytes(b"not an image")
        result = process_images("![cap](bad.jpg)", temp_dir, out_dir)
        assert "bad.jpg" not in result
        assert not (out_dir / "images" / "image_01.png").exists()


def test_process_images_cleans_only_stale_produced_files() -> None:
    """上一轮遗留的 image_XX.png 被清理；用户自有文件保留。"""
    with tempfile.TemporaryDirectory() as d:
        temp_dir, out_dir = Path(d) / "temp", Path(d) / "out"
        temp_dir.mkdir()
        images = out_dir / "images"
        images.mkdir(parents=True)
        (images / "image_99.png").write_bytes(b"stale")
        (images / "user_keeping.png").write_bytes(b"user")
        Image.new("RGB", (10, 10), color="red").save(temp_dir / "test.jpg", "JPEG")

        process_images("![cap](test.jpg)", temp_dir, out_dir)

        assert (images / "image_01.png").exists()
        assert not (images / "image_99.png").exists()
        assert (images / "user_keeping.png").read_bytes() == b"user"


def test_process_images_duplicate_path_shared_name() -> None:
    """同一路径出现两次：共用同一个 image_XX 文件名。"""
    with tempfile.TemporaryDirectory() as d:
        temp_dir, out_dir = Path(d) / "temp", Path(d) / "out"
        temp_dir.mkdir()
        out_dir.mkdir()
        Image.new("RGB", (10, 10), color="red").save(temp_dir / "test.jpg", "JPEG")
        result = process_images("![a](test.jpg)\n\n![b](test.jpg)", temp_dir, out_dir)
        assert result.count("images/image_01.png") == 2
        assert "image_02.png" not in result


def test_extract_image_refs_supports_parentheses_in_path() -> None:
    """路径含成对括号（images/fig(1).jpg）时不应在第一个 ')' 截断。"""
    refs = extract_image_refs("![](images/fig(1).jpg)")
    assert refs == [("", "images/fig(1).jpg")]
