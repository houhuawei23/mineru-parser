"""``parse`` 子命令：解析单个 PDF 或 URL。"""

from __future__ import annotations

import time
from pathlib import Path

import typer
from loguru import logger

from mineru_parser.commands._shared import (
    build_md_options,
    fail_run,
    resolve_subcommand_config,
    validate_token,
)
from mineru_parser.console import (
    RichProgressReporter,
    console,
    make_progress_callback,
    print_error,
    render_result_panel,
    render_run_header,
)
from mineru_parser.core.orchestrator import orchestrate_parse
from mineru_parser.engines.cache import cache_group_dir, compute_source_hash
from mineru_parser.engines.pdf_splitter import get_pdf_info, validate_pdf
from mineru_parser.engines.utils import resolve_input_to_pdf
from mineru_parser.logging_setup import log_run_result
from mineru_parser.models.params import ParseParams, RunContext


def parse_cmd(
    ctx: typer.Context,
    input_path: Path = typer.Argument(
        ..., path_type=Path, help="PDF 文件路径或 arXiv 链接"
    ),
    output: Path | None = typer.Option(
        None,
        "-o",
        "--output",
        path_type=Path,
        help="输出目录或 Markdown 路径（默认：{stem}/full.md）",
    ),
    token: str | None = typer.Option(
        None, "-t", "--token", help="MinerU API Token（覆盖配置文件）"
    ),
    model: str | None = typer.Option(
        None,
        "-m",
        "--model",
        help="解析模型：vlm（默认，可能切分大图）或 pipeline（不切分大图）",
    ),
    header: bool = typer.Option(False, "--header", help="添加页眉"),
    footer: bool = typer.Option(False, "--footer", help="添加页脚"),
    page_number: bool = typer.Option(False, "--page-number", help="添加页码"),
    no_footnote: bool = typer.Option(False, "--no-footnote", help="关闭脚注"),
    pages: str | None = typer.Option(
        None,
        "--pages",
        help="仅解析指定页码（从 1 计数），多个区间用逗号分隔，例如 10-20,30-40；超出总页数会自动裁剪并告警",
    ),
    target_chunk_pages: int | None = typer.Option(
        None,
        "--target-chunk-pages",
        help="自适应分片目标页数（0=仅超限切分，默认从配置读取；>0=始终切分到此大小以并发加速）",
    ),
    config_path: Path | None = typer.Option(
        None,
        "-c",
        "--config",
        path_type=Path,
        help="覆盖配置（YAML）；优先级高于主命令 -c",
    ),
    force: bool = typer.Option(False, "-f", "--force", help="强制覆盖已存在的输出目录"),
    no_cache: bool = typer.Option(
        False, "--no-cache", help="禁用缓存，强制重新调用 API 解析"
    ),
    citation_manifest: bool = typer.Option(
        False,
        "--citation-manifest",
        help="输出 paper.md，并为可核实的 PDF 引文生成 ref.md 与 citations.json",
    ),
    replay_zip: list[Path] | None = typer.Option(
        None,
        "--replay-zip",
        help="离线复用 MinerU 结果 ZIP；按分片顺序重复指定，不调用 API",
    ),
) -> None:
    """解析单个 PDF 或 URL。"""
    rc: RunContext = ctx.obj
    resolve_subcommand_config(rc, config_path)
    cfg = rc.config
    # dry-run 不需要凭据；其余模式先校验 token（保持「配置先于输入」的既有语义）
    if not rc.dry_run and not replay_zip:
        validate_token(token or cfg.token, quiet=rc.quiet)

    # 子命令 --no-cache 与全局 --no-cache 取并集
    disable_cache = rc.no_cache or no_cache

    # 判断 URL 还是本地文件，并推导输出目录与 md 文件名
    s = str(input_path)
    if s.startswith(("http://", "https://")):
        if replay_zip:
            fail_run("--replay-zip 要求提供本地原 PDF", rc, 0.0)
        # PDF 一律先下载到当前工作目录（与 -o 输出语义解耦）；
        # -o 语义与本地文件统一：.md 路径 → <parent>/<stem>_parsed/，目录 → 直接作为输出目录
        result = resolve_input_to_pdf(s, Path.cwd(), timeout=cfg.pdf_download_timeout)
        if not result[0]:
            print_error(f"下载失败: {s}", quiet=rc.quiet)
            log_run_result(False, None, 0.0)
            raise typer.Exit(1)
        pdf_path, stem = result
        # 下载内容预检：避免把 HTML 错误页当 PDF 上传后才在轮询阶段失败
        err = validate_pdf(pdf_path)
        if err is not None:
            print_error(f"下载的内容不是有效 PDF — {err}", quiet=rc.quiet)
            log_run_result(False, None, 0.0)
            raise typer.Exit(1)
        if output is None:
            output_dir = Path.cwd() / stem
            md_name = "full.md"
        elif output.suffix == ".md":
            output_dir = output.parent / f"{stem}{cfg.output_parsed_suffix}"
            md_name = f"{stem}.md"
        else:
            output_dir = output
            md_name = f"{stem}.md"
    else:
        p = Path(input_path)
        if not p.exists():
            print_error(f"文件不存在: {p}", quiet=rc.quiet)
            log_run_result(False, None, 0.0)
            raise typer.Exit(1)
        if p.suffix.lower() != ".pdf":
            print_error("输入不是 PDF 文件", quiet=rc.quiet)
            log_run_result(False, None, 0.0)
            raise typer.Exit(1)
        # 预检：文件为空 / 缺少 %PDF 头 / 无法解析页数时，在任何网络调用前报错
        err = validate_pdf(p)
        if err is not None:
            print_error(err, quiet=rc.quiet)
            log_run_result(False, None, 0.0)
            raise typer.Exit(1)
        pdf_path = p
        if output:
            if output.suffix == ".md":
                output_dir = output.parent / f"{p.stem}{cfg.output_parsed_suffix}"
            else:
                output_dir = output
            md_name = f"{p.stem}.md"
        else:
            output_dir = p.parent / p.stem
            md_name = "full.md"

    if (
        output is not None
        and output.exists()
        and output.is_file()
        and output.suffix != ".md"
    ):
        print_error(
            f"-o 指向的是文件而非目录: {output}（输出 Markdown 文件请用 .md 后缀）",
            quiet=rc.quiet,
        )
        log_run_result(False, None, 0.0)
        raise typer.Exit(1)

    if citation_manifest:
        md_name = "paper.md"

    md_opts = build_md_options(
        rc,
        cfg,
        header=header,
        footer=footer,
        page_number=page_number,
        no_footnote=no_footnote,
    )
    model_version = model or cfg.model_version
    chunk_pages = (
        target_chunk_pages if target_chunk_pages is not None else cfg.target_chunk_pages
    )

    # 计算该 PDF 的缓存组目录路径（用于在运行头/结果面板展示，便于用户进入查看）。
    # 仅在启用缓存时计算；compute_source_hash 按 mtime/size 复用，开销可忽略。
    cache_group: Path | None = None
    if cfg.cache_enabled and not disable_cache and not replay_zip:
        try:
            source_hash = compute_source_hash(pdf_path, cfg)
            cache_group = cache_group_dir(
                cfg.cache_dir, model_version, pdf_path, source_hash
            )
        except FileNotFoundError:
            cache_group = None

    # dry-run：只预览，不创建输出目录、不校验 token、不调用 API、不消耗额度
    if rc.dry_run:
        console.print(
            render_run_header(
                input_path=str(input_path),
                model=model_version,
                output_dir=output_dir,
                pages=pages,
                target_chunk_pages=chunk_pages,
                dry_run=True,
                log_path=rc.log_path,
                cache_dir=cache_group,
            )
        )
        try:
            num_pages, size_bytes = get_pdf_info(pdf_path)
            console.print(
                f"[muted]共 {num_pages} 页，{size_bytes / 1024 / 1024:.1f} MB；"
                "未实际调用 API[/]"
            )
        except Exception as e:  # noqa: BLE001 — 预览信息失败不影响 dry-run 本身
            logger.warning(f"读取 PDF 信息失败: {e}")
        log_run_result(True, None, 0.0)
        raise typer.Exit(0)

    # -f 强制语义（真正生效）：输出目录已存在且非空时，未加 -f 直接报错退出。
    # 即便加了 -f，编排层也只覆盖本轮产物（md/images），不会删除目录中其他文件。
    if output_dir.exists() and any(output_dir.iterdir()) and not (force or rc.force):
        print_error(
            f"输出目录已存在且非空: {output_dir}（使用 -f/--force 强制覆盖）",
            quiet=rc.quiet,
        )
        log_run_result(False, None, 0.0)
        raise typer.Exit(1)
    output_dir.mkdir(parents=True, exist_ok=True)

    params = ParseParams(
        pdf_path=pdf_path,
        token=token or cfg.token,
        output_dir=output_dir,
        config=cfg,
        base_url=cfg.base_url,
        model_version=model_version,
        poll_interval=cfg.poll_interval,
        max_wait=cfg.max_wait,
        cache_enabled=cfg.cache_enabled,
        cache_dir=cfg.cache_dir,
        use_cache=not disable_cache,
        pages_spec=pages,
        target_chunk_pages=chunk_pages,
        output_md_name=md_name,
        citation_manifest=citation_manifest,
        replay_zips=tuple(replay_zip or ()),
        **md_opts,
    )

    console.print(
        render_run_header(
            input_path=str(input_path),
            model=model_version,
            output_dir=output_dir,
            pages=pages,
            target_chunk_pages=chunk_pages,
            dry_run=rc.dry_run,
            log_path=rc.log_path,
            cache_dir=cache_group,
        )
    )

    reporter = RichProgressReporter(desc=f"解析 {pdf_path.name}", quiet=rc.quiet)
    progress_callback = make_progress_callback(reporter)
    start = time.perf_counter()
    try:
        try:
            markdown = orchestrate_parse(
                params, rc, progress_callback=progress_callback
            )
        except Exception as e:  # noqa: BLE001 — 失败原因已随异常携带，安全网兜底
            logger.opt(exception=True).debug("解析失败")
            fail_run(str(e) or type(e).__name__, rc, time.perf_counter() - start)
            return  # pragma: no cover — fail_run 必然抛出
    finally:
        reporter.close()

    elapsed = time.perf_counter() - start
    md_path = output_dir / md_name
    if markdown:
        console.print(
            render_result_panel(
                success=True,
                md_path=md_path,
                md_len=len(markdown),
                elapsed=elapsed,
                cache_dir=cache_group,
            )
        )
        log_run_result(True, md_path, elapsed)
    else:
        console.print(
            render_result_panel(success=False, md_path=None, md_len=0, elapsed=elapsed)
        )
        log_run_result(False, None, elapsed)
        raise typer.Exit(1)
