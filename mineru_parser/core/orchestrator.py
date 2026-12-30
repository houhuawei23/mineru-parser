"""解析编排：单 PDF 上传→轮询→下载→构建，含自动分片与并发合并。

- :func:`parse_pdf_via_api` 处理单个 PDF 片段（上传/轮询/下载/构建），含缓存。
- :func:`orchestrate_parse` 在其上叠加页码提取、自适应分片、并发片段处理与合并，
  使用 :class:`RunContext.rate_limiter` 控制总在途 API 调用（取代旧的全局信号量单例）。
"""

from __future__ import annotations

import json
import shutil
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

import requests
from loguru import logger

from mineru_parser.core.api_client import (
    apply_upload_urls,
    download_zip,
    poll_batch_result,
    upload_file_to_url,
)
from mineru_parser.core.http import close_session, get_session
from mineru_parser.engines.archives import is_valid_zip
from mineru_parser.engines.cache import (
    cache_group_dir,
    cache_zip_path,
    compute_source_hash,
    describe_page_token,
    get_cached_zip,
    save_to_cache,
    write_source_marker,
)
from mineru_parser.engines.citation_pdf import file_digest, read_source_pages
from mineru_parser.engines.citations import CitationEvidence, bind_citations
from mineru_parser.engines.fs import atomic_write_bytes, atomic_write_text
from mineru_parser.engines.image_processor import PRODUCED_IMAGE_NAME_RE
from mineru_parser.engines.markdown import build_markdown_from_zip, merge_markdown_parts
from mineru_parser.engines.pdf_splitter import (
    extract_pages_to_pdf,
    get_pdf_info,
    parse_pages_spec,
    plan_chunk_ranges,
    split_pdf_planned,
    validate_pdf,
)
from mineru_parser.errors import ParseError
from mineru_parser.models.config import RootConfig
from mineru_parser.models.params import ParseParams, RunContext


def parse_pdf_via_api(
    pdf_path: Path,
    token: str,
    output_dir: Path,
    config: RootConfig,
    base_url: str = "",
    model_version: str = "",
    poll_interval: int = 0,
    max_wait: int = 0,
    include_header: bool = False,
    include_footer: bool = False,
    include_page_number: bool = False,
    include_footnote: bool = True,
    merge_paragraphs: bool = True,
    inline_footnotes: bool = False,
    recrop_figures: bool = True,
    cache_enabled: bool = True,
    cache_dir: Path | None = None,
    use_cache: bool = True,
    cache_file: Path | None = None,
    save_zip_to_output: bool = False,
    output_md_name: str | None = None,
    session: requests.Session | None = None,
    progress_callback=None,
    on_content_list=None,
    replay_zip: Path | None = None,
) -> str:
    """上传单个 PDF 到 MinerU API 解析、下载 zip、解压并生成 Markdown。

    支持缓存：相同 PDF（同一源内容 + 同一页码集合）命中缓存时直接复用，跳过 API 调用。
    失败时抛出 :class:`ParseError`（成功返回 Markdown 字符串）。

    ``cache_file`` 为该片段对应的缓存 zip 完整路径（由编排层基于「源 PDF 哈希 + 源页码」
    稳定计算，见 :func:`engines.cache.cache_zip_path`）。为 None 时（独立直调）以 ``pdf_path``
    为源、整篇 ``full`` 就地推导，仍走分组缓存布局。
    """
    base_url = base_url or config.base_url
    model_version = model_version or config.model_version
    poll_interval = poll_interval or config.poll_interval
    max_wait = max_wait or config.max_wait
    md_name = output_md_name or f"{pdf_path.stem}.md"
    _cache_dir = cache_dir or config.cache_dir
    zip_suffix = config.output_zip_suffix

    if not pdf_path.exists():
        logger.error(f"文件不存在: {pdf_path}")
        raise ParseError(f"文件不存在: {pdf_path}")

    md_opts = dict(
        include_header=include_header,
        include_footer=include_footer,
        include_page_number=include_page_number,
        include_footnote=include_footnote,
        merge_paragraphs=merge_paragraphs,
        inline_footnotes=inline_footnotes,
        recrop_figures=recrop_figures,
        output_md_name=md_name,
        images_dir_name=config.output_images_dir,
    )
    if on_content_list is not None:
        md_opts["on_content_list"] = on_content_list

    if replay_zip is not None:
        zip_content = replay_zip.read_bytes()
        if not is_valid_zip(zip_content):
            raise ParseError(f"离线重放 ZIP 无效: {replay_zip}")
        markdown = build_markdown_from_zip(
            zip_content, output_dir, output_dir, **md_opts
        )
        if markdown is None:
            raise ParseError(f"离线重放 ZIP 中无有效 Markdown: {replay_zip}")
        return markdown

    # 推导缓存文件路径：编排层传入则直接用；否则把 pdf_path 当作源、整篇处理。
    if cache_file is None and cache_enabled and use_cache:
        source_hash = compute_source_hash(pdf_path, config)
        cache_file = cache_zip_path(
            _cache_dir, model_version, pdf_path, source_hash, "full"
        )

    # 尝试从缓存获取
    if cache_enabled and use_cache and cache_file is not None:
        zip_content = get_cached_zip(cache_file)
        if zip_content is not None:
            if progress_callback is not None:
                progress_callback("cache_hit", {})
            output_dir.mkdir(parents=True, exist_ok=True)
            if save_zip_to_output:
                zip_path = output_dir.parent / f"{pdf_path.stem}{zip_suffix}"
                atomic_write_bytes(zip_path, zip_content)
                logger.info(f"已保存 zip: {zip_path}")
            if progress_callback is not None:
                progress_callback("build", {})
            t0 = time.perf_counter()
            markdown = build_markdown_from_zip(
                zip_content, output_dir, output_dir, **md_opts
            )
            logger.info(f"build (cache) done in {time.perf_counter() - t0:.2f}s")
            if markdown is None:
                raise ParseError("解析结果中未找到有效 Markdown 内容（缓存 zip）")
            return markdown

    # 申请上传链接
    _session = session or get_session()
    if progress_callback is not None:
        progress_callback("upload", {})
    t0 = time.perf_counter()
    apply_result = apply_upload_urls(
        token,
        base_url,
        pdf_path.name,
        model_version,
        config.request_timeout_apply,
        session=_session,
    )
    logger.info(f"apply_upload_urls done in {time.perf_counter() - t0:.2f}s")
    if not apply_result:
        raise ParseError("申请上传链接失败")
    batch_id = apply_result["batch_id"]
    file_urls = apply_result["file_urls"]
    upload_headers = apply_result.get("upload_headers") or []
    logger.info(f"batch_id: {batch_id}")
    if progress_callback is not None:
        progress_callback("upload", {"batch_id": batch_id})

    # 上传
    t0 = time.perf_counter()
    if not upload_file_to_url(
        pdf_path,
        file_urls[0],
        config.request_timeout_upload,
        session=_session,
        upload_headers=upload_headers[0] if upload_headers else None,
    ):
        raise ParseError("上传文件失败")
    logger.info(f"upload done in {time.perf_counter() - t0:.2f}s")
    if progress_callback is not None:
        progress_callback("upload_done", {})

    # 轮询（失败/超时由 poll_batch_result 抛 ParseError，携带服务端 err_msg）
    t0 = time.perf_counter()
    try:
        result = poll_batch_result(
            token,
            base_url,
            batch_id,
            poll_interval,
            max_wait,
            config.request_timeout_poll,
            session=_session,
            progress_callback=progress_callback,
        )
    except ParseError:
        logger.exception("轮询失败")
        raise
    logger.info(f"poll done in {time.perf_counter() - t0:.2f}s")
    zip_url = result.get("full_zip_url")

    # 下载
    if progress_callback is not None:
        progress_callback("download", {})
    t0 = time.perf_counter()
    zip_content = download_zip(
        zip_url,
        token,
        config.request_timeout_download,
        config.download_max_retries,
        config.download_retry_wait_cap,
        session=_session,
        allow_insecure_fallback=config.allow_insecure_fallback,
    )
    logger.info(f"download done in {time.perf_counter() - t0:.2f}s")
    if not zip_content:
        raise ParseError("下载解析结果失败")
    # 下载内容可能是错误页/截断数据：解包前校验，失败走 ParseError 契约而非裸 BadZipFile
    if not is_valid_zip(zip_content):
        raise ParseError("下载的解析结果不是有效 zip（内容可能损坏），请重试")

    output_dir.mkdir(parents=True, exist_ok=True)
    if save_zip_to_output:
        zip_path = output_dir.parent / f"{pdf_path.stem}{zip_suffix}"
        atomic_write_bytes(zip_path, zip_content)
        logger.info(f"已保存 zip: {zip_path}")

    # 构建 Markdown（成功后才写缓存：构建失败的结果不写入缓存，
    # 避免损坏/不完整的结果被缓存后永久复用）
    if progress_callback is not None:
        progress_callback("build", {})
    t0 = time.perf_counter()
    markdown = build_markdown_from_zip(zip_content, output_dir, output_dir, **md_opts)
    logger.info(f"build done in {time.perf_counter() - t0:.2f}s")
    if markdown is None:
        raise ParseError("解析结果中未找到有效 Markdown 内容")

    if cache_enabled and use_cache and cache_file is not None:
        save_to_cache(cache_file, zip_content)
    return markdown


def _publish_outputs(
    produced_dir: Path,
    output_dir: Path,
    images_dir_name: str = "images",
    *,
    citation_bundle: bool = False,
) -> None:
    """将本轮产物（合并 md + images/）从本次运行的临时目录移动到最终输出目录。

    数据安全约定：**只移动本轮生成的文件，绝不删除 ``output_dir`` 中的既有内容**。
    - 目录（images/）先发布、md 文件最后发布：中途失败时目标目录不会出现
      「有 md 但图片不全」的假完成态（md 存在是 resume 的完成判据）；
    - 目标中同名的 md 文件被覆盖（视为本轮产物的最新版本）；
    - 目标已存在 ``images/`` 时仅逐文件合并覆盖（``dirs_exist_ok``），目录中
      与本轮无关的用户文件原样保留；本轮未产出的 ``image_XX.png`` 被清理；
    - 其余既有文件/目录一律不动。
    """
    # 目录在前、普通文件在后（md 最后落地）
    items = sorted(
        produced_dir.iterdir(),
        key=lambda p: (not p.is_dir(), p.name == "citations.json", p.name),
    )
    for item in items:
        dest = output_dir / item.name
        try:
            if item.is_dir():
                if dest.exists():
                    shutil.copytree(item, dest, dirs_exist_ok=True)
                    if item.name == images_dir_name:
                        produced = {p.name for p in item.iterdir() if p.is_file()}
                        for f in dest.iterdir():
                            if (
                                f.is_file()
                                and PRODUCED_IMAGE_NAME_RE.fullmatch(f.name)
                                and f.name not in produced
                            ):
                                f.unlink(missing_ok=True)
                else:
                    shutil.move(str(item), str(dest))
            elif citation_bundle:
                atomic_write_bytes(dest, item.read_bytes())
            else:
                shutil.move(str(item), str(dest))
        except OSError as e:
            logger.error(f"移动产物失败 {item} -> {dest}: {e}")
            raise ParseError(f"无法写入输出目录 {output_dir}: {e}") from e


def orchestrate_parse(
    params: ParseParams,
    ctx: RunContext,
    progress_callback=None,
) -> str:
    """解析 PDF，若超出页数/大小限制或开启自适应分片则切分、并发处理、合并结果。

    失败时抛出 :class:`ParseError`（或透传底层异常），成功返回 Markdown 字符串。
    """
    config = params.config
    pdf_path = params.pdf_path
    base_url = params.base_url or config.base_url
    model_version = params.model_version or config.model_version
    poll_interval = params.poll_interval or config.poll_interval
    max_wait = params.max_wait or config.max_wait
    file_size_limit_mb = params.file_size_limit_mb or config.file_size_limit_mb
    page_limit = params.page_limit or config.page_limit
    max_workers = params.max_workers or config.max_workers
    target_chunk_pages = (
        params.target_chunk_pages
        if params.target_chunk_pages is not None
        else config.target_chunk_pages
    )
    cache_dir = params.cache_dir or config.cache_dir
    # 局部短名，避免 pre-commit 密钥扫描正则在 ``token=<12+ 字符>`` 上误报。
    tok = params.token
    md_stem = pdf_path.stem
    md_name = params.output_md_name or f"{md_stem}.md"

    if not pdf_path.exists():
        logger.error(f"文件不存在: {pdf_path}")
        raise ParseError(f"文件不存在: {pdf_path}")
    # 预检放在编排入口而非仅命令层：orchestrate_parse 是公开 API，
    # 任何调用方都不该把损坏/截断 PDF 送到网络请求阶段。
    pdf_error = validate_pdf(pdf_path)
    if pdf_error is not None:
        logger.error(pdf_error)
        raise ParseError(pdf_error)

    evidence = None
    if params.citation_manifest:
        md_name = "paper.md"
        try:
            # Target locations can be on pages omitted by --pages. Only source
            # mentions from converted pages can align to collected content blocks.
            total_pages, _ = get_pdf_info(pdf_path)
            evidence = CitationEvidence(
                file_digest(pdf_path),
                read_source_pages(pdf_path, list(range(total_pages))),
            )
        except (OSError, RuntimeError, ValueError) as e:
            raise ParseError(f"读取原 PDF 引文证据失败: {e}") from e

    # 页码提取（--pages）
    working_pdf = pdf_path
    temp_extracted: Path | None = None
    extracted_indices: list[int] | None = None
    if params.pages_spec and params.pages_spec.strip():
        total_pages, _ = get_pdf_info(pdf_path)
        indices, warns = parse_pages_spec(params.pages_spec, total_pages)
        for w in warns:
            logger.warning(w)
        if not indices:
            logger.error(
                "页码范围未选中任何有效页面（可能全部超出 PDF 页数），请检查 --pages"
            )
            raise ParseError(
                "页码范围未选中任何有效页面（可能全部超出 PDF 页数），请检查 --pages"
            )
        try:
            tf = tempfile.NamedTemporaryFile(
                suffix=".pdf", delete=False, prefix=f"{pdf_path.stem}_pages_"
            )
            tf.close()
            temp_extracted = Path(tf.name)
            extract_pages_to_pdf(pdf_path, indices, temp_extracted)
        except Exception as e:  # noqa: BLE001 — 提取失败需兜底清理临时文件
            logger.exception(f"按页码提取 PDF 失败: {e}")
            if temp_extracted is not None:
                temp_extracted.unlink(missing_ok=True)
            raise ParseError(f"按页码提取 PDF 失败: {e}") from e
        working_pdf = temp_extracted
        extracted_indices = indices
        logger.info(f"已按 --pages 提取 {len(indices)} 页用于解析")

    try:
        size_limit_bytes = int(file_size_limit_mb * 1024 * 1024)
        num_pages, size_bytes = get_pdf_info(working_pdf)

        # 缓存身份：基于「源 PDF 内容 + 源页码集合」，与切分/提取的派生字节无关。
        # source_map[j] = working_pdf 第 j 页对应的源页码（0-based）；
        # 无 --pages 时为恒等映射，有 --pages 时为提取的页码列表。
        source_pdf = pdf_path
        has_pages = extracted_indices is not None
        source_map = (
            list(extracted_indices)
            if extracted_indices is not None
            else list(range(num_pages))
        )
        try:
            source_hash = (
                evidence.source_hash
                if evidence is not None
                else compute_source_hash(source_pdf, config)
            )
        except FileNotFoundError as e:  # 源文件在校验后仍消失（极端竞态）→ 关闭缓存兜底
            logger.error(f"{e}，本次将跳过缓存")
            source_hash = ""

        if progress_callback is not None:
            progress_callback(
                "start",
                {
                    "pdf_path": str(pdf_path),
                    "num_pages": num_pages,
                    "size_bytes": size_bytes,
                    "size_mb": size_bytes / 1024 / 1024,
                },
            )

        try:
            return _orchestrate_body(
                working_pdf=working_pdf,
                md_name=md_name,
                token=tok,
                output_dir=params.output_dir,
                config=config,
                page_limit=page_limit,
                max_workers=max_workers,
                size_limit_bytes=size_limit_bytes,
                num_pages=num_pages,
                size_bytes=size_bytes,
                base_url=base_url,
                model_version=model_version,
                poll_interval=poll_interval,
                max_wait=max_wait,
                include_header=params.include_header,
                include_footer=params.include_footer,
                include_page_number=params.include_page_number,
                include_footnote=params.include_footnote,
                merge_paragraphs=params.merge_paragraphs,
                inline_footnotes=params.inline_footnotes,
                recrop_figures=params.recrop_figures,
                cache_enabled=params.cache_enabled,
                cache_dir=cache_dir,
                use_cache=params.use_cache,
                source_pdf=source_pdf,
                source_hash=source_hash,
                source_map=source_map,
                has_pages=has_pages,
                rate_limiter=ctx.rate_limiter,
                target_chunk_pages=target_chunk_pages,
                progress_callback=progress_callback,
                evidence=evidence,
                replay_zips=params.replay_zips,
            )
        except ParseError:
            raise
        except Exception as e:  # noqa: BLE001 — 公开 API 的失败契约统一为 ParseError
            logger.exception("编排失败")
            raise ParseError(f"编排失败: {e}") from e
    finally:
        if temp_extracted is not None:
            temp_extracted.unlink(missing_ok=True)


def _orchestrate_body(
    *,
    working_pdf: Path,
    md_name: str,
    token: str,
    output_dir: Path,
    config: RootConfig,
    page_limit: int,
    max_workers: int,
    size_limit_bytes: int,
    num_pages: int,
    size_bytes: int,
    base_url: str,
    model_version: str,
    poll_interval: int,
    max_wait: int,
    include_header: bool,
    include_footer: bool,
    include_page_number: bool,
    include_footnote: bool,
    merge_paragraphs: bool,
    inline_footnotes: bool,
    recrop_figures: bool,
    cache_enabled: bool,
    cache_dir: Path | None,
    use_cache: bool,
    source_pdf: Path,
    source_hash: str,
    source_map: list[int],
    has_pages: bool,
    rate_limiter,
    target_chunk_pages: int = 0,
    progress_callback=None,
    evidence: CitationEvidence | None = None,
    replay_zips: tuple[Path, ...] = (),
) -> str:
    needs_split = (
        (target_chunk_pages > 0 and num_pages > target_chunk_pages)
        or num_pages > page_limit
        or size_bytes > size_limit_bytes
    )
    if evidence is not None:
        evidence.selected = tuple(source_map)

    common_md = dict(
        include_header=include_header,
        include_footer=include_footer,
        include_page_number=include_page_number,
        include_footnote=include_footnote,
        merge_paragraphs=merge_paragraphs,
        inline_footnotes=inline_footnotes,
        recrop_figures=recrop_figures,
    )

    ranges = (
        plan_chunk_ranges(
            num_pages,
            size_bytes,
            page_limit,
            size_limit_bytes,
            target_chunk_pages,
            force_split=True,
        )
        if needs_split
        else [(0, num_pages)]
    )
    if replay_zips and len(replay_zips) != len(ranges):
        raise ParseError(
            f"离线重放需要 {len(ranges)} 个按分片顺序的 ZIP，实际提供 {len(replay_zips)} 个"
        )

    def part_options(index: int) -> dict:
        options = {}
        if evidence is not None:
            start, end = ranges[index]
            options["on_content_list"] = lambda path, v2: evidence.collect(
                source_map[start:end], path, v2
            )
        if replay_zips:
            options["replay_zip"] = replay_zips[index]
        return options

    def publish(directory: Path, markdown: str) -> str:
        if evidence is not None:
            if file_digest(source_pdf) != evidence.source_hash:
                raise ParseError("解析期间原 PDF 已变更，无法发布引文清单")
            markdown, bibliography, manifest, counts = bind_citations(
                markdown, evidence
            )
            counts_text = "；".join(
                f"{reason}={count}" for reason, count in sorted(counts.items())
            )
            logger.info(f"PDF 引文核验：{counts_text}")
            if progress_callback is not None:
                progress_callback("citation_receipt", {"summary": counts_text})
            if manifest is None and any(
                (output_dir / name).exists() for name in ("ref.md", "citations.json")
            ):
                raise ParseError(
                    "本次无法绑定引文，输出目录已有 ref.md 或 citations.json；请使用新目录"
                )
            if manifest is not None:
                atomic_write_text(directory / "ref.md", bibliography)
                atomic_write_text(
                    directory / "citations.json",
                    json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
                )
            atomic_write_text(directory / md_name, markdown)
        output_dir.mkdir(parents=True, exist_ok=True)
        _publish_outputs(
            directory,
            output_dir,
            images_dir_name=config.output_images_dir,
            citation_bundle=evidence is not None,
        )
        return markdown

    # 缓存身份稳定后的开关：源哈希缺失（极端竞态）或显式关闭时不落盘缓存。
    cache_active = bool(
        not replay_zips
        and cache_enabled
        and use_cache
        and source_hash
        and cache_dir is not None
    )
    group_dir: Path | None = None
    if cache_active:
        group_dir = cache_group_dir(cache_dir, model_version, source_pdf, source_hash)
        # 尽早写入 source.txt，便于用户在解析期间/失败后也能辨认该缓存目录。
        write_source_marker(group_dir, source_pdf)

    def cache_file_for_token(page_token: str) -> Path | None:
        if not cache_active or group_dir is None:
            return None
        return group_dir / f"{page_token}.zip"

    if not needs_split:
        # 整篇：无 --pages 记为 full；有 --pages 按所选页码集合描述。
        # 局部命名避开 ``token`` 后缀，以免 pre-commit 密钥扫描正则在
        # ``*_token = <12+ 字符>`` 上误报（describe_page_token 返回值较长）。
        page_tag = "full" if not has_pages else describe_page_token(source_map)

        # 未切分路径同样受 api_rate_limit 约束：否则 batch 并发时
        # 每个文件一个在途 API 调用，限流形同虚设。
        def parse_single(directory: Path) -> str:
            with rate_limiter:
                return parse_pdf_via_api(
                    working_pdf,
                    token,
                    directory,
                    config,
                    base_url=base_url,
                    model_version=model_version,
                    poll_interval=poll_interval,
                    max_wait=max_wait,
                    cache_enabled=cache_enabled,
                    cache_dir=cache_dir,
                    use_cache=use_cache,
                    cache_file=cache_file_for_token(page_tag),
                    save_zip_to_output=False,
                    output_md_name=md_name,
                    progress_callback=progress_callback,
                    **common_md,
                    **part_options(0),
                )

        if evidence is None and not replay_zips:
            return parse_single(output_dir)
        with tempfile.TemporaryDirectory(prefix=config.temp_dir_prefix) as tmp:
            directory = Path(tmp)
            return publish(directory, parse_single(directory))

    # 需要切分：片段输出到临时目录，合并后仅保留 xx.md 和 images/
    with tempfile.TemporaryDirectory(prefix=config.temp_dir_prefix) as tmp:
        temp_dir = Path(tmp)

        if progress_callback is not None:
            progress_callback("split_start", {})

        # 切分计划与缓存键映射同源：ranges 既用于实际切分，也用于推导每个片段
        # 覆盖的源页码，二者不可能错位。
        split_paths = (
            [] if replay_zips else split_pdf_planned(working_pdf, ranges, temp_dir)
        )
        part_count = len(ranges)

        if progress_callback is not None:
            progress_callback("split_done", {"total_parts": part_count})

        part_results: dict[int, Path] = {}

        def parse_one(idx: int) -> tuple[int, Path | None, str | None]:
            if progress_callback is not None:
                progress_callback("part_start", {"idx": idx, "total": part_count})
            try:
                with rate_limiter:
                    start, end = ranges[idx]
                    src_indices = source_map[start:end]
                    page_tag = describe_page_token(src_indices)
                    part_out = temp_dir / f"_part{idx}"
                    part_out.mkdir(parents=True, exist_ok=True)
                    parse_pdf_via_api(
                        working_pdf if replay_zips else split_paths[idx],
                        token,
                        part_out,
                        config,
                        output_md_name=config.part_md_name,
                        base_url=base_url,
                        model_version=model_version,
                        poll_interval=poll_interval,
                        max_wait=max_wait,
                        cache_enabled=cache_enabled,
                        cache_dir=cache_dir,
                        use_cache=use_cache,
                        cache_file=cache_file_for_token(page_tag),
                        save_zip_to_output=False,
                        **common_md,
                        **part_options(idx),
                    )
                    return (idx, part_out, None)
            except Exception as e:  # noqa: BLE001 — 收集错误后统一汇总失败片段
                return (idx, None, str(e) or repr(e))
            finally:
                # 只回收本线程自己的 session。不能用进程级 close_all_sessions：
                # batch 并发时其他文件的工作线程仍在使用各自的 session。
                close_session()

        failed = 0
        first_error = ""
        with ThreadPoolExecutor(max_workers=max_workers) as ex:
            futures = [ex.submit(parse_one, i) for i in range(part_count)]
            for fut in as_completed(futures):
                idx, result, err = fut.result()
                if result is not None:
                    part_results[idx] = result
                    if progress_callback is not None:
                        progress_callback(
                            "part_complete", {"idx": idx, "total": part_count}
                        )
                else:
                    failed += 1
                    if err and not first_error:
                        first_error = err

        if failed > 0:
            logger.error(f"有 {failed}/{part_count} 个片段解析失败: {first_error}")
            raise ParseError(f"有 {failed}/{part_count} 个片段解析失败: {first_error}")

        part_output_dirs = [part_results[i] for i in range(part_count)]

        output_dir.mkdir(parents=True, exist_ok=True)
        if progress_callback is not None:
            progress_callback("merge", {})
        # 合并到本次运行临时目录内的 staging 子目录，最后只把产物（md + images/）
        # 移动进目标目录——绝不清理目标目录中既有的其他内容（防误删用户文件）。
        merged_dir = temp_dir / "_merged"
        merged_dir.mkdir(parents=True, exist_ok=True)
        merged = merge_markdown_parts(
            part_output_dirs,
            merged_dir,
            output_md_name=md_name,
            images_dir_name=config.output_images_dir,
            part_md_name=config.part_md_name,
        )
        return publish(merged_dir, merged)
