"""orchestrate_parse 缓存路径集成测试。

验证修复点：切分场景下，首次解析写入缓存后，第二次解析应直接命中缓存、不调用 API。
全程 mock 传输层与 Markdown 构建，避免网络依赖；缓存写入使用真实 zip 字节
（读取侧会做完整性校验，伪造字节会被当作损坏缓存删除）。
"""

from __future__ import annotations

import io
import threading
import zipfile
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from mineru_parser.engines.cache import (
    cache_zip_path,
    compute_source_hash,
    describe_page_token,
)
from mineru_parser.engines.pdf_splitter import chunk_ranges, compute_pages_per_chunk
from mineru_parser.models.config import ApiConfig, CacheConfig, RootConfig
from mineru_parser.models.params import ParseParams, RunContext

fitz = pytest.importorskip("fitz")

_ORCH = "mineru_parser.core.orchestrator"

_FAKE_ZIP = b"zip-bytes"


def _make_zip_bytes(payload: bytes = _FAKE_ZIP) -> bytes:
    """构造结构有效的 zip 字节串（满足读取侧完整性校验）。"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("inner.txt", payload.decode("utf-8", errors="replace"))
    return buf.getvalue()


def _make_pdf(path: Path, num_pages: int) -> None:
    doc = fitz.open()
    for i in range(num_pages):
        doc.new_page().insert_text((72, 72), f"Page {i}")
    doc.save(str(path))
    doc.close()


def _build_params_and_ctx(pdf_path: Path, cache_dir: Path, output_dir: Path):
    cfg = RootConfig(
        api=ApiConfig(token="t"),
        cache=CacheConfig(dir=cache_dir),
    )
    params = ParseParams(
        pdf_path=pdf_path,
        token="t",
        output_dir=output_dir,
        config=cfg,
    )
    ctx = RunContext(
        config=cfg,
        rate_limiter=threading.Semaphore(5),
        log_path=output_dir / "run.log",
        run_started_at=datetime(2026, 7, 2, 0, 0, 0),
    )
    return params, ctx


def _fragment_cache_files(
    pdf_path: Path, cfg: RootConfig, num_pages: int
) -> list[Path]:
    """复刻编排层的片段缓存路径计算，供测试预置/校验。"""
    sh = compute_source_hash(pdf_path, cfg)
    ppc = compute_pages_per_chunk(
        num_pages,
        pdf_path.stat().st_size,
        cfg.page_limit,
        int(cfg.file_size_limit_mb * 1024 * 1024),
    )
    source_map = list(range(num_pages))
    return [
        cache_zip_path(
            cfg.cache_dir,
            cfg.model_version,
            pdf_path,
            sh,
            describe_page_token(source_map[s:e]),
        )
        for s, e in chunk_ranges(num_pages, ppc)
    ]


def test_split_pdf_cache_roundtrip(tmp_path: Path) -> None:
    """60 页 PDF（page_limit=50）切 2 片：首次走 API 写缓存，二次命中缓存不调 API。"""
    pdf_path = tmp_path / "big.pdf"
    _make_pdf(pdf_path, 60)
    cache_dir = tmp_path / "cache"
    output_dir = tmp_path / "out"
    params, ctx = _build_params_and_ctx(pdf_path, cache_dir, output_dir)

    fragment_files = _fragment_cache_files(pdf_path, ctx.config, 60)
    assert len(fragment_files) == 2  # [1-50], [51-60]
    assert [f.name for f in fragment_files] == ["p1-50.zip", "p51-60.zip"]

    api_calls = {"apply": 0, "download": 0}
    events: list[tuple[str, dict]] = []
    downloaded_zip = _make_zip_bytes()

    def fake_apply(*a, **kw):
        api_calls["apply"] += 1
        return {
            "batch_id": "bid",
            "file_urls": ["http://upload"],
            "upload_headers": [{"Content-Type": "application/pdf"}],
        }

    def fake_download(*a, **kw):
        api_calls["download"] += 1
        return downloaded_zip

    def track(phase: str, info: dict) -> None:
        events.append((phase, info))

    # 首次：缓存为空 -> 走 API，写缓存
    with (
        patch(f"{_ORCH}.apply_upload_urls", side_effect=fake_apply),
        patch(f"{_ORCH}.upload_file_to_url", return_value=True),
        patch(f"{_ORCH}.poll_batch_result", return_value={"full_zip_url": "http://x"}),
        patch(f"{_ORCH}.download_zip", side_effect=fake_download),
        patch(f"{_ORCH}.build_markdown_from_zip", return_value="# part"),
        patch(f"{_ORCH}.merge_markdown_parts", return_value="# merged"),
    ):
        from mineru_parser.core.orchestrator import orchestrate_parse

        md1 = orchestrate_parse(params, ctx, progress_callback=track)

    assert md1 == "# merged"
    assert api_calls["apply"] == 2  # 两个片段各申请一次
    assert api_calls["download"] == 2
    for f in fragment_files:
        assert f.exists() and f.read_bytes() == downloaded_zip

    # 每个片段的 part_start 必须先于对应 part_complete（进度条可见性）
    starts = [i for p, i in events if p == "part_start"]
    completes = [i for p, i in events if p == "part_complete"]
    assert {i["idx"] for i in starts} == {0, 1}
    assert {i["idx"] for i in completes} == {0, 1}
    first_start_pos = min(
        k for k, (p, i) in enumerate(events) if p == "part_start" and i["idx"] == 0
    )
    first_complete_pos = min(
        k for k, (p, i) in enumerate(events) if p == "part_complete" and i["idx"] == 0
    )
    assert first_start_pos < first_complete_pos

    # 二次：应命中缓存 -> 不再调用 apply / download
    with (
        patch(f"{_ORCH}.apply_upload_urls", side_effect=fake_apply),
        patch(f"{_ORCH}.download_zip", side_effect=fake_download),
        patch(f"{_ORCH}.build_markdown_from_zip", return_value="# part"),
        patch(f"{_ORCH}.merge_markdown_parts", return_value="# merged"),
    ):
        md2 = orchestrate_parse(params, ctx)

    assert md2 == "# merged"
    assert api_calls["apply"] == 2  # 未增加 -> 缓存命中
    assert api_calls["download"] == 2  # 未增加


def test_no_cache_disables_writes(tmp_path: Path) -> None:
    """--no-cache：不读不写缓存，始终走 API。"""
    pdf_path = tmp_path / "big.pdf"
    _make_pdf(pdf_path, 60)
    cache_dir = tmp_path / "cache"
    output_dir = tmp_path / "out"
    params, ctx = _build_params_and_ctx(pdf_path, cache_dir, output_dir)
    params = ParseParams(
        pdf_path=pdf_path,
        token="t",
        output_dir=output_dir,
        config=ctx.config,
        cache_enabled=False,
        use_cache=False,
    )

    with (
        patch(
            f"{_ORCH}.apply_upload_urls",
            return_value={
                "batch_id": "b",
                "file_urls": ["u"],
                "upload_headers": [{"Content-Type": "application/pdf"}],
            },
        ),
        patch(f"{_ORCH}.upload_file_to_url", return_value=True),
        patch(f"{_ORCH}.poll_batch_result", return_value={"full_zip_url": "x"}),
        patch(f"{_ORCH}.download_zip", return_value=_make_zip_bytes()),
        patch(f"{_ORCH}.build_markdown_from_zip", return_value="# part"),
        patch(f"{_ORCH}.merge_markdown_parts", return_value="# merged"),
    ):
        from mineru_parser.core.orchestrator import orchestrate_parse

        md = orchestrate_parse(params, ctx)

    assert md == "# merged"
    # 缓存目录不应被创建
    assert not cache_dir.exists() or not any(cache_dir.rglob("*.zip"))


def test_source_marker_written(tmp_path: Path) -> None:
    """命中/写入缓存时，组目录下应生成 source.txt 记录源文件名。"""
    pdf_path = tmp_path / "doc.pdf"
    _make_pdf(pdf_path, 60)
    cache_dir = tmp_path / "cache"
    output_dir = tmp_path / "out"
    params, ctx = _build_params_and_ctx(pdf_path, cache_dir, output_dir)

    with (
        patch(
            f"{_ORCH}.apply_upload_urls",
            return_value={
                "batch_id": "b",
                "file_urls": ["u"],
                "upload_headers": [{"Content-Type": "application/pdf"}],
            },
        ),
        patch(f"{_ORCH}.upload_file_to_url", return_value=True),
        patch(f"{_ORCH}.poll_batch_result", return_value={"full_zip_url": "x"}),
        patch(f"{_ORCH}.download_zip", return_value=_make_zip_bytes()),
        patch(f"{_ORCH}.build_markdown_from_zip", return_value="# part"),
        patch(f"{_ORCH}.merge_markdown_parts", return_value="# merged"),
    ):
        from mineru_parser.core.orchestrator import orchestrate_parse

        orchestrate_parse(params, ctx)

    markers = list(cache_dir.rglob("source.txt"))
    assert len(markers) == 1
    assert markers[0].read_text(encoding="utf-8") == str(pdf_path)


def test_poll_err_msg_propagates(tmp_path: Path) -> None:
    """poll 阶段服务端 err_msg 应随 ParseError 透传，不再被泛化为「解析失败或超时」。"""
    from mineru_parser.core.orchestrator import orchestrate_parse
    from mineru_parser.errors import ParseError

    pdf_path = tmp_path / "doc.pdf"
    _make_pdf(pdf_path, 2)
    params, ctx = _build_params_and_ctx(pdf_path, tmp_path / "cache", tmp_path / "out")

    with (
        patch(
            f"{_ORCH}.apply_upload_urls",
            return_value={
                "batch_id": "b",
                "file_urls": ["u"],
                "upload_headers": [{"Content-Type": "application/pdf"}],
            },
        ),
        patch(f"{_ORCH}.upload_file_to_url", return_value=True),
        patch(
            f"{_ORCH}.poll_batch_result",
            side_effect=ParseError("解析失败: 内部错误"),
        ),
        pytest.raises(ParseError, match="内部错误"),
    ):
        orchestrate_parse(params, ctx)


def test_fragment_failure_raises_with_count(tmp_path: Path) -> None:
    """切分场景下任一片段失败：orchestrate_parse 抛 ParseError 并带失败计数。"""
    from mineru_parser.core.orchestrator import orchestrate_parse
    from mineru_parser.errors import ParseError

    pdf_path = tmp_path / "big.pdf"
    _make_pdf(pdf_path, 60)
    params, ctx = _build_params_and_ctx(pdf_path, tmp_path / "cache", tmp_path / "out")

    calls = {"n": 0}

    def flaky_poll(*a, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            raise ParseError("解析失败: 片段一内部错误")
        return {"full_zip_url": "http://x"}

    with (
        patch(
            f"{_ORCH}.apply_upload_urls",
            return_value={
                "batch_id": "b",
                "file_urls": ["u"],
                "upload_headers": [{"Content-Type": "application/pdf"}],
            },
        ),
        patch(f"{_ORCH}.upload_file_to_url", return_value=True),
        patch(f"{_ORCH}.poll_batch_result", side_effect=flaky_poll),
        patch(f"{_ORCH}.download_zip", return_value=_make_zip_bytes()),
        patch(f"{_ORCH}.build_markdown_from_zip", return_value="# part"),
    ):
        with pytest.raises(ParseError, match="1/2 个片段解析失败"):
            orchestrate_parse(params, ctx)


# ==================== A4：输出目录数据安全守卫 ====================


def _run_split_merge_to(output_dir: Path, pdf_path: Path) -> None:
    """以 mock 传输层的方式跑一次完整「切分→合并」编排，输出到 output_dir。"""
    cache_dir = output_dir.parent / "cache"
    params, ctx = _build_params_and_ctx(pdf_path, cache_dir, output_dir)
    with (
        patch(
            f"{_ORCH}.apply_upload_urls",
            return_value={
                "batch_id": "b",
                "file_urls": ["u"],
                "upload_headers": [{"Content-Type": "application/pdf"}],
            },
        ),
        patch(f"{_ORCH}.upload_file_to_url", return_value=True),
        patch(f"{_ORCH}.poll_batch_result", return_value={"full_zip_url": "x"}),
        patch(f"{_ORCH}.download_zip", return_value=_make_zip_bytes()),
        patch(f"{_ORCH}.build_markdown_from_zip", return_value="# part"),
        patch(f"{_ORCH}.merge_markdown_parts", return_value="# merged"),
    ):
        from mineru_parser.core.orchestrator import orchestrate_parse

        orchestrate_parse(params, ctx)


def test_split_merge_preserves_unrelated_files(tmp_path: Path) -> None:
    """A4 守卫：切分合并后，输出目录中与本次运行无关的既有文件必须原样保留。"""
    from mineru_parser.core.orchestrator import orchestrate_parse  # noqa: F401

    pdf_path = tmp_path / "big.pdf"
    _make_pdf(pdf_path, 60)
    output_dir = tmp_path / "out"
    output_dir.mkdir()
    # 预置与解析无关的用户内容（旧代码的 _clean_output_dir 会把这些全部删掉）
    user_file = output_dir / "随手记.txt"
    user_file.write_text("重要笔记", encoding="utf-8")
    user_nested = output_dir / "important" / "sub"
    user_nested.mkdir(parents=True)
    (user_nested / "data.md").write_text("# user data", encoding="utf-8")
    user_image = output_dir / "images" / "photo.png"
    user_image.parent.mkdir()
    user_image.write_bytes(b"\x89PNG-user-photo")

    _run_split_merge_to(output_dir, pdf_path)

    assert user_file.exists()
    assert user_file.read_text(encoding="utf-8") == "重要笔记"
    assert (user_nested / "data.md").read_text(encoding="utf-8") == "# user data"
    assert user_image.read_bytes() == b"\x89PNG-user-photo"


def test_publish_outputs_moves_products_without_deleting(tmp_path: Path) -> None:
    """_publish_outputs：仅移动本轮产物；同名 images/ 目录逐文件合并而非替换。"""
    from mineru_parser.core.orchestrator import _publish_outputs

    produced = tmp_path / "produced"
    (produced / "images").mkdir(parents=True)
    (produced / "doc.md").write_text("# merged", encoding="utf-8")
    (produced / "images" / "image_01.png").write_bytes(b"new-img")

    target = tmp_path / "target"
    (target / "images").mkdir(parents=True)
    (target / "images" / "image_01.png").write_bytes(b"old-img")
    (target / "images" / "user_keeping.png").write_bytes(b"user-file")
    (target / "notes.txt").write_text("keep me", encoding="utf-8")

    _publish_outputs(produced, target)

    assert (target / "doc.md").read_text(encoding="utf-8") == "# merged"
    # 同名产物文件被覆盖为最新版本
    assert (target / "images" / "image_01.png").read_bytes() == b"new-img"
    # 用户既有文件不受影响
    assert (target / "images" / "user_keeping.png").read_bytes() == b"user-file"
    assert (target / "notes.txt").read_text(encoding="utf-8") == "keep me"
    # 产物目录已被移空（移动而非复制）
    assert not (produced / "doc.md").exists()


def test_clean_output_dir_removed(tmp_path: Path) -> None:
    """旧的 _clean_output_dir（会清空输出目录）已被移除，防止回归引入。"""
    import mineru_parser.core.orchestrator as orch

    assert not hasattr(orch, "_clean_output_dir")


# ==================== 健壮性 / 契约回归 ====================


def test_corrupt_download_zip_raises_parse_error(tmp_path: Path) -> None:
    """下载内容不是有效 zip：抛 ParseError（而不是裸 BadZipFile）。"""
    from mineru_parser.core.orchestrator import orchestrate_parse
    from mineru_parser.errors import ParseError

    pdf_path = tmp_path / "doc.pdf"
    _make_pdf(pdf_path, 2)
    params, ctx = _build_params_and_ctx(pdf_path, tmp_path / "cache", tmp_path / "out")

    with (
        patch(
            f"{_ORCH}.apply_upload_urls",
            return_value={"batch_id": "b", "file_urls": ["u"], "upload_headers": []},
        ),
        patch(f"{_ORCH}.upload_file_to_url", return_value=True),
        patch(f"{_ORCH}.poll_batch_result", return_value={"full_zip_url": "x"}),
        patch(f"{_ORCH}.download_zip", return_value=b"not a zip"),
    ):
        with pytest.raises(ParseError, match="不是有效 zip"):
            orchestrate_parse(params, ctx)


def test_build_failure_does_not_write_cache(tmp_path: Path) -> None:
    """Markdown 构建失败时不写缓存：坏结果不能被永久复用。"""
    from mineru_parser.core.orchestrator import orchestrate_parse
    from mineru_parser.errors import ParseError

    pdf_path = tmp_path / "doc.pdf"
    _make_pdf(pdf_path, 2)
    cache_dir = tmp_path / "cache"
    params, ctx = _build_params_and_ctx(pdf_path, cache_dir, tmp_path / "out")

    with (
        patch(
            f"{_ORCH}.apply_upload_urls",
            return_value={"batch_id": "b", "file_urls": ["u"], "upload_headers": []},
        ),
        patch(f"{_ORCH}.upload_file_to_url", return_value=True),
        patch(f"{_ORCH}.poll_batch_result", return_value={"full_zip_url": "x"}),
        patch(f"{_ORCH}.download_zip", return_value=_make_zip_bytes()),
        patch(f"{_ORCH}.build_markdown_from_zip", return_value=None),
    ):
        with pytest.raises(ParseError, match="未找到有效 Markdown"):
            orchestrate_parse(params, ctx)

    assert list(cache_dir.rglob("*.zip")) == []


@pytest.mark.parametrize(("param_target", "expected_parts"), [(0, 2), (None, 3)])
def test_target_chunk_pages_override(
    tmp_path: Path, param_target: int | None, expected_parts: int
) -> None:
    """ParseParams.target_chunk_pages=0 必须能覆盖 config 的非零值（显式关闭）。"""
    from mineru_parser.core.orchestrator import orchestrate_parse
    from mineru_parser.models.config import SplitConfig

    pdf_path = tmp_path / "big.pdf"
    _make_pdf(pdf_path, 60)
    cfg = RootConfig(
        api=ApiConfig(token="t"),
        cache=CacheConfig(dir=tmp_path / "cache"),
        split=SplitConfig(target_chunk_pages=20),
    )
    params = ParseParams(
        pdf_path=pdf_path,
        token="t",
        output_dir=tmp_path / "out",
        config=cfg,
        target_chunk_pages=param_target,
    )
    ctx = RunContext(
        config=cfg,
        rate_limiter=threading.Semaphore(5),
        log_path=tmp_path / "run.log",
        run_started_at=datetime(2026, 7, 2),
    )
    calls = {"apply": 0}

    def fake_apply(*a, **kw):
        calls["apply"] += 1
        return {"batch_id": "b", "file_urls": ["u"], "upload_headers": []}

    with (
        patch(f"{_ORCH}.apply_upload_urls", side_effect=fake_apply),
        patch(f"{_ORCH}.upload_file_to_url", return_value=True),
        patch(f"{_ORCH}.poll_batch_result", return_value={"full_zip_url": "x"}),
        patch(f"{_ORCH}.download_zip", return_value=_make_zip_bytes()),
        patch(f"{_ORCH}.build_markdown_from_zip", return_value="# part"),
        patch(f"{_ORCH}.merge_markdown_parts", return_value="# merged"),
    ):
        assert orchestrate_parse(params, ctx) == "# merged"

    # 60 页 / page_limit=50 -> 2 片；param_target=None 时用 config 的 20 -> 3 片
    assert calls["apply"] == expected_parts


def test_worker_closes_own_session_per_part(tmp_path: Path) -> None:
    """片段 worker 只关闭自己的线程 session（每个片段一次），不再跨线程批量关闭。"""
    from mineru_parser.core.orchestrator import orchestrate_parse

    pdf_path = tmp_path / "big.pdf"
    _make_pdf(pdf_path, 60)
    params, ctx = _build_params_and_ctx(pdf_path, tmp_path / "cache", tmp_path / "out")

    with (
        patch(
            f"{_ORCH}.apply_upload_urls",
            return_value={"batch_id": "b", "file_urls": ["u"], "upload_headers": []},
        ),
        patch(f"{_ORCH}.upload_file_to_url", return_value=True),
        patch(f"{_ORCH}.poll_batch_result", return_value={"full_zip_url": "x"}),
        patch(f"{_ORCH}.download_zip", return_value=_make_zip_bytes()),
        patch(f"{_ORCH}.build_markdown_from_zip", return_value="# part"),
        patch(f"{_ORCH}.merge_markdown_parts", return_value="# merged"),
        patch(f"{_ORCH}.close_session") as mock_close,
    ):
        orchestrate_parse(params, ctx)

    assert mock_close.call_count == 2  # 两个片段各关闭一次自己的 session


def test_publish_outputs_cleans_stale_produced_images(tmp_path: Path) -> None:
    """发布时清理上一轮遗留的 image_XX.png，用户自有文件保留。"""
    from mineru_parser.core.orchestrator import _publish_outputs

    produced = tmp_path / "produced"
    (produced / "images").mkdir(parents=True)
    (produced / "images" / "image_01.png").write_bytes(b"new")
    (produced / "doc.md").write_text("md", encoding="utf-8")

    target = tmp_path / "target"
    (target / "images").mkdir(parents=True)
    (target / "images" / "image_01.png").write_bytes(b"old")
    (target / "images" / "image_02.png").write_bytes(b"stale")
    (target / "images" / "user.png").write_bytes(b"user")

    _publish_outputs(produced, target)

    assert (target / "images" / "image_01.png").read_bytes() == b"new"
    assert not (target / "images" / "image_02.png").exists()
    assert (target / "images" / "user.png").read_bytes() == b"user"
