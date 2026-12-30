# CONVENTIONS.md — mineru-parser 唯一权威规范

> 受众：本仓库开发者与 AI 协作 agent。与 `README.md` / `AGENTS.md` / `CONTRIBUTING.md` 冲突时以本文为准。
> 只写规则、不变式与机制说明，不写操作教程；命令见 `AGENTS.md`，参数细节以 `mineru-parse --help` 为准。

## 一、范围

- **进本仓库**：调用 MinerU API 把 PDF 解析为 Markdown 的 CLI 及其编排 / 引擎 / 缓存 / 状态代码。
- **不进**：真实 Token、本地缓存、解析产物、批量状态库（`config.yml` / `.mineru_batch_state.db` 均不入库）。
- MinerU 官方接口参考留在 `api-docs.md` / `api-docs-new.md`，只读。

## 二、命名与结构

### 2.1 分层（v2.0.0+）

包按单一职责分层，不可越界：

| 层 | 职责 | 禁令 |
|---|---|---|
| `main.py` + `commands/` | Typer + Rich，只做人的 I/O；命令函数保持薄：解析参数 → 解析配置 → 调编排 → Rich 渲染 → 记日志 | 不写业务逻辑 |
| `core/` | 业务编排：HTTP 传输、单 PDF 解析 + 自动分片、并发批处理 | 使用 loguru，**从不使用 Rich** |
| `models/` | Pydantic v2 配置与 DTO（`ParseParams` / `RunContext` / `ParseResult`） | — |
| `engines/` | 可复用纯逻辑：splitter / json_parser / markdown / images / figure_recrop / cache / state / fs / archives / utils | 不耦合 CLI / Rich / 人机输出（loguru 日志可用） |
| `console.py` | Rich `Console` 单例与渲染助手（`render_run_header` / `render_result_panel` / `render_dry_run_table` / `render_batch_summary` 等）及 `RichProgressReporter`（取代 tqdm） | — |
| `logging_setup.py` | loguru 按次文件 sink：`~/.cache/mineru_parser/logs/YYYY-MM-DD/YYYY-MM-DD_HHMMSS.log`，含 `=== RUN START ===` / `=== RUN END ===` 与分阶段耗时 | — |
| `errors.py` | `MineruError` 异常层次 | — |

### 2.2 配置系统（`models/config.py`）

Pydantic v2 模型（`RootConfig` 聚合 `ApiConfig` / `SplitConfig` / `CacheConfig` / `MarkdownConfig` / `OutputConfig` / `BatchConfig` / `PdfDownloadConfig` / `DownloadConfig` / `ConfigMeta`），**严格优先级**（后者覆盖前者）：

1. `mineru_parser/default_config.yml`（打包默认，必需，唯一默认值来源）
2. 当前目录 `config.yml`（用户项目配置）
3. 环境变量 `MINERU_TOKEN`
4. 命令行 `-c/--config` 指定文件（可多层：主命令在前、子命令在后，依次叠加）
5. 命令行 `-t/--token`（仅 token）

Pydantic 校验类型与正整数、展开 `cache.dir` 中的 `~`、拒绝未知键（`extra="forbid"`）。`RootConfig` 暴露约 30 个扁平 `@property`（如 `cfg.cache_dir`、`cfg.api_rate_limit`），让 engines / 编排层读取点保持简单。**模型字段默认值必须与 `default_config.yml` 一致**；README 不复述具体数值。版本号唯一事实源为 `mineru_parser/_version.py`（`pyproject.toml` 动态读取）。

### 2.3 CLI 结构

Typer app 在 `main.py`；三个命令在 `commands/{parse,batch,from_json}.py`。`main_callback()` 构造 `RunContext` 存于 `ctx.obj`（config、rate_limiter、log_path、force / no_cache / dry_run / quiet 标志）。共享助手 `build_parse_params` / `resolve_output_dir` / `build_md_options` / `validate_token` 在 `commands/_shared.py`。`-q/--quiet`、`-d/--debug`、`--verbose` 控制 loguru stderr sink 级别。

## 三、流程

### 3.1 单文件处理链

```
CLI command (commands/parse.py)  →  构造 ParseParams + RunContext(ctx.obj)
orchestrate_parse(params, ctx) (core/orchestrator.py)
  → [自适应分片或超限] split_pdf_adaptive() / split_pdf_by_limits() (engines/pdf_splitter.py)
  → parse_pdf_via_api()（含缓存）
  → core/api_client.py: apply_upload_urls → upload_file_to_url → poll_batch_result → download_zip
  → build_markdown_from_zip() (engines/markdown.py)
  → [若分片] merge_markdown_parts() (engines/markdown.py)
```

批量并发（`batch_concurrency > 1`）：`commands/batch.py` → `run_batch(list[ParseParams], ctx)`（core/batch.py）→ `ThreadPoolExecutor(batch_concurrency)` → N × `orchestrate_parse()`；共享 `ctx.rate_limiter` 限制跨文件与分片的总 API 并发。

### 3.2 关键组件契约

- `orchestrate_parse(params, ctx)`：单 PDF + 自动分片（旧 25 位置参数已收进 `ParseParams`）；失败**抛 `ParseError`**，成功返回 Markdown 字符串（`str | None` 契约自 v2.2.0 起废除）；分片路径失败携带失败片段数与首条错误信息。
- `parse_pdf_via_api()`：单片段 upload→poll→download→build 并缓存；任何失败抛 `ParseError`（poll 的服务端 `err_msg` 向上传播）。
- `_publish_outputs(produced_dir, output_dir)`：只把本轮产物（md + images/）移入目标目录，**绝不删除**目标目录中的既有内容（防误删用户文件）；同名文件覆盖、`images/` 逐文件合并。
- `core/api_client.py` + `core/http.py`：`apply_upload_urls` / `upload_file_to_url` / `poll_batch_result` / `download_zip`（`allow_insecure_fallback`，不做全局警告抑制）。`poll_batch_result` 在 `state=failed`（带服务端 `err_msg`）、超时、`done` 但无 `full_zip_url` 时一律抛 `ParseError`，不再返回 `None`。
- `engines/pdf_splitter.py:validate_pdf(path) -> str | None`：预检（大小、`%PDF` 魔数、可打开且 >0 页），在 `parse` / `batch` 任何网络调用前接线。
- `get_session()` / `close_session()`：线程本地 `requests.Session()` + `HTTPAdapter` 连接池；`atexit` 注册清理。所有 HTTP 函数接受可选 `session` 参数复用连接；瞬时错误用指数退避 + 抖动重试。
- `core/batch.py:run_batch(tasks, ctx, batch_concurrency, on_complete)`：返回 `list[ParseResult]`，共享 `ctx.rate_limiter`。
- `engines/pdf_splitter.py`：`split_pdf_by_limits()` / `split_pdf_adaptive()` / `parse_pages_spec()`（只返回 warnings，不在内部记日志）/ `extract_pages_to_pdf()`。
- `engines/markdown.py`：`build_markdown_from_zip()` / `regenerate_markdown_from_json()` / `merge_markdown_parts()`。
- PDF 引文导出由 `engines/citation_pdf.py` 从原件读取原生链接与 PDF 点坐标，`engines/citations.py` 将链接和书目绑定到最终正文。只用实际渲染所用的 v1/v2 `content_list` 的千分比文本框与分片 `source_map` 对齐；`layout.json` 的 PDF 点坐标不得当成千分比坐标。仅可发布整组唯一并可渲染的链接，禁用显示数字补齐。新清单最后落盘，消费者须校验正文与书目摘要。
- `engines/figure_recrop.py:recrop_figures()`：修复 MinerU 服务端 layout-bbox 裁切导致的出血图。从结果 zip 内 `layout.json` + `*_origin.pdf` 检测触边内容，重渲染扩展区域（边界为相邻块，含嵌套 caption），再向内白边裁剪并留安全边距。`markdown.recrop_figures: false` 可关闭；未触及的图字节不变。

### 3.3 并发与速率限制

- **没有全局信号量**。`RunContext.rate_limiter`（`threading.Semaphore(cfg.api_rate_limit)`）在 `main_callback()` 构造一次，注入 `RunContext`，由 `orchestrate_parse`（分片）与 `run_batch`（文件）共享；旧 `_api_semaphore` / `get_api_semaphore` / `reset_api_semaphore` 已移除。
- `api_rate_limit`（默认 5）限制所有文件与分片的总在途 API 调用；与 `max_workers`（分片 I/O 线程池，默认 20）相互独立。
- HTTP 会话存于 `threading.local()`，`HTTPAdapter(pool_size=10, max_pool=20)`；图片转换用 `ProcessPoolExecutor`（默认 4 worker）且**保持顺序**以保证 Markdown 引用映射正确，失败转换记日志并从引用中移除。

### 3.4 大文件 / 分片 / 页码

- 超过 `split.file_size_limit_mb`（默认 200MB）或 `split.page_limit`（默认 50 页）自动分片。
- **自适应分片**：`split.target_chunk_pages > 0` 时，页数超过该值的 PDF 总是分片（即使未超硬限制），以便并发加速。
- 合并结果时对图片重新编号避免冲突；切分优先 `pymupdf`，`pypdf` 仅作 fallback。
- `--pages` 在 CLI 用 1-based，内部转 0-based；越界页自动截断并告警；抽出页写入临时文件处理。

### 3.5 缓存与断点

- 缓存默认开启，`--no-cache` 关闭。**缓存身份 = 源 PDF 内容的 SHA256 + 源页码集合**（不是切分/抽出临时文件的字节——PyMuPDF `save()` 每次写入随机 `/ID`，会让片段字节不确定而击穿缓存）；见 `engines/cache.py:compute_source_hash` / `describe_page_token` / `cache_zip_path`。
- 同一源 PDF 的全部片段归一个目录，便于查看：

  ```
  <cache_dir>/<model>/<safe_stem>_<hash8>/
      full.zip        # 整篇未切分
      p1-50.zip       # 连续分片
      p10-20.zip      # --pages 子集（连续）
      h<12hex>.zip    # 非连续页码集（--pages 1-3,7）
      source.txt      # 记录源文件名，便于人工核对
  ```

  `compute_source_hash` 用 LRU 记忆（文件 mtime / size 变化自动失效）；命中缓存完全跳过 API 调用。缓存组目录在 `parse` 的运行头与结果面板展示。
- `--resume` **磁盘优先**：目标输出 `<out>/<stem>/<stem>.md` 已存在且非空则跳过并对齐状态库；全局 `-f/--force` 强制重处理。每个文件完成即由 worker 线程经 `on_complete` 回写状态，崩溃不再遗留 RUNNING。`BatchStateManager.reclaim_stale_running(cfg.batch_stale_running_hours)`（默认 6h）在 `--resume` 启动时把崩溃的 RUNNING 回收为可重试 FAILED；失败最多重试 3 次，`--reset-failed` 重置失败任务。状态库为 SQLite（WAL），`try_start_job()` 原子认领防竞争。
- **批量输出布局（v2.2.0，破坏性）**：`<out>/<stem>/<stem>.md`，不再有 `<stem>_parsed/` 嵌套；`output.parsed_suffix` 仅用于 `parse -o <file.md>`。旧 `*_parsed/` 目录不删除不迁移。

### 3.6 其他流程

- `--dry-run`：只预览文件数 / 总页数 / 总大小 / 模型 / 输出目录，不调用 API，用于核对批量配置与估算成本；`parse` / `batch` 均生效，不要求 token、不创建输出目录。
- `--replay-zip`：显式提供与同版源 PDF 及切分计划相符的 ZIP。重放复用日常解析的构建、拼接和引文核验；遇到缺片或坏 ZIP 时失败，不回退网络。
- 图片：只保留 Markdown 引用的图片，统一重命名 `image_XX.png`，存于 `{output_dir}/images/`；目录名由 `output.images_dir` 配置（v2.2.0 起所有路径生效，含单 PDF 构建路径），且必须是单一路径段。
- 错误呈现：命令层错误经 `console.print_error(msg, quiet=...)` 输出到 **stderr**（普通模式 Rich 面板，`-q` 下单行纯文本但仍显示失败原因）；`commands/_shared.py:fail_run(msg, rc, elapsed)` 为统一失败退出助手（打印 → `log_run_result` → `typer.Exit(1)`），退出码保持二值 0/1。

## 四、边界与禁令

- Token 只可经配置文件、`MINERU_TOKEN`、`-t` 提供；**真实 Token 永不入库**，发布前确认 `config.yml` 的 `api.token` 为空，勿上传本地缓存 / 测试产物 / 解析结果，建议定期轮换。
- 不手工编辑 `config.yml`、`uv.lock`、`.mineru_batch_state.db` 与缓存目录里的产物。
- 不恢复全局信号量单例；并发只能经 `RunContext.rate_limiter`（未切分路径同样须获取）。
- 不把失败变成 `None` 返回或静默成功：失败必须抛 `ParseError` 并带服务端错误信息。
- 不在 `engines/` 引入 CLI / Rich / 日志耦合，不在 `core/` 使用 Rich，不把业务逻辑塞进 `commands/`。
- 修改文档输出逻辑、缓存键、图片命名、输出布局时**必须补或更新测试**（`test/` 下按主题分文件：`test_config.py`、`test_pdf_splitter.py`、`test_markdown.py`、`test_figure_recrop.py`、`test_json_parser.py`、`test_image_processor.py`、`test_api.py`、`test_orchestrator.py`、`test_batch.py`、`test_cli.py`、`test_cache.py`、`test_state.py`、`test_progress.py`、`test_logging.py`、`test_fs.py`、`test_utils.py`、`test_architecture.py`）。
- git：本目录是独立 git 仓库；提交用 conventional commits；密钥、缓存、解析产物禁止入库（见 `CONTRIBUTING.md` 与工作区密钥纪律）。

### 4.1 健壮性不变式（历次线上问题的统一防线）

外部数据一律先校验再使用，任何一处都不得把「库没报错」当成「数据有效」：

- **类型守卫**：API 响应、`content_list` JSON、`layout.json`、HTML 表格属性、zip 内容在进入业务逻辑前检查类型/字段；缺失或类型不符时降级、跳过或抛 `ParseError`，禁止裸抛 `KeyError` / `AttributeError` / `ValueError`。
- **结构完整性**：缓存与下载的 zip 必须经 `engines/archives.is_valid_zip`；PDF 必须经 `validate_pdf`（存在、`%PDF` 头、尾部 `%%EOF`、可打开且页数 > 0）。这两类检查放在编排入口，不只放在命令层。
- **原子落盘**：所有可能被复用的产物（缓存 zip、输出 md、下载 PDF、切分片段、图片、zip 副本）走 `engines/fs.py` 的 `atomic_write_bytes/text`；禁止直接 `write_bytes` 覆盖。
- **失败契约**：传输函数用 `None`/`False` 表示失败时，调用方必须立即以 `ParseError` 终止；不得把失败值继续传给下一步。
- **线程收尾**：worker 只关闭自己的线程 session（`close_session`）；进程级 `close_all_sessions` 仅限 `atexit`。
- **单一事实源**：切分边界只由 `plan_chunk_ranges` 产生（实际切分与缓存键映射同源）；版本号只在 `mineru_parser/_version.py`；配置默认值以 `default_config.yml` 为准，模型默认值必须与之一致，README 不复述具体数值。
- **日志安全**：可能含 token / 签名 URL 的文本进日志前必须脱敏（`scrub_sensitive_args`）；loguru `diagnose` 永远关闭。

## 五、变更记录

- 2026-12-10：新增 §4.1 健壮性不变式（外部数据校验、原子落盘、失败契约、线程收尾、单一事实源、日志安全）；测试模块清单补 `test_fs.py` / `test_utils.py`。
- 2026-11-25：`CLAUDE.md` 改名为 `AGENTS.md` 并按三件套模板改写；从原文件与 `README.md` 抽出规则、分层契约与机制说明新建本文；README 补文档导航与权威源指针。
