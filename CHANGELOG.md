# Changelog

## Unreleased

### Fixed

- **`validate_pdf` 拦截截断 PDF**：新版 pymupdf 会静默「修复」截断文件并报告页数 ≥ 1，
  导致「打开 + 页数」检查对截断文件失效。新增尾部 1024 字节 `%%EOF` 检查（完整 PDF 必有），
  截断文件在预检阶段即报「不是有效的 PDF 文件（结尾缺少 %%EOF，可能被截断）」。
- **并发收尾不再跨线程关闭 HTTP session**：`close_all_sessions(exclude_current=True)` 会关闭
  其他并发文件线程仍在使用的 session；改为每个 worker 在 `finally` 中只 `close_session()`
  （进程级 `close_all_sessions` 仅留给 `atexit`）。
- **轮询计数与超时**：同一业务错误码的连续计数在健康响应后重置（非连续错误不再误判快失败）；
  `poll_interval > 60` 时退避封顶不低于轮询间隔；等待不越过 `max_wait` 截止时间。
- **下载重试**：`download.max_retries=0` 仍至少尝试一次；401/403 立即失败；失败日志包含最后
  HTTP 状态而非 `None`。
- **`parse --dry-run` 真正生效**：只预览参数与页数/大小，不创建输出目录、不调用 API；
  `parse` / `batch` 的 dry-run 均不再要求 token。
- **Token 脱敏补全**：`-t<值>` / `-t=<值>` 连写形式也掩码；loguru `diagnose` 永远关闭，
  debug 模式不再把异常帧局部变量（含 token）打到终端。
- **状态库**：锁冲突（database is locked）不再被误判为损坏并隔离重建；`try_start_job` 改为
  `BEGIN IMMEDIATE` 事务，跨进程也不会双重认领；`-f` 可覆盖新鲜的 RUNNING；
  `get_summary` 容忍未知状态。
- **`--pages` 临时 PDF** 在后续步骤（`get_pdf_info` / 进度回调）异常时也会清理。
- **损坏的下载结果**：非 zip 内容在解包前被拦截并抛 `ParseError`（不再裸抛 `BadZipFile`）；
  Markdown 构建失败不再写入缓存（坏结果不会被永久复用）。
- **图片处理**：先转换到 staging 目录再原子搬入，失败不会先删掉上一轮可用图片；
  只清理本工具产出的 `image_XX.png`。
- **`target_chunk_pages=0`** 可显式覆盖配置中的非零值（关闭自适应分片）。
- **未切分路径也受 `api_rate_limit` 约束**：此前 batch 并发时该路径完全绕过限流。
- **畸形外部数据不再崩溃**：`layout.json` 根节点/页条目类型错误、非对象的 content_list
  条目、非数字 `colspan/rowspan`、非字符串 caption/content、非 int `page_idx/level` 等
  一律降级或跳过。
- **原子落盘**：PDF 切分片段、下载的 PDF、缓存 zip、输出 md、图片、zip 副本统一走
  `engines/fs.py`；中途失败不留下半个文件。
- **递归批量同名 PDF 互相覆盖**：递归输入现在镜像相对目录（`<out>/<子目录>/<stem>/`），
  并对任何仍映射到同一输出目录的文件明确报错，而不是静默覆盖。
- **路径穿越**：`figure_recrop` 的 `image_path` 现在被限制在解压目录内（拒绝绝对路径与 `..`），
  不会覆写任意可写文件。
- **预检不再误杀**：截断检测改为 `startxref` + `%%EOF` + 偏移范围校验（64KB 窗口），
  合法 PDF 带尾随数据时仍可通过。
- **API 响应形状校验**：非对象 JSON、`data=null`、非法 `file_urls`、畸形 `extract_result`
  不再裸抛 `AttributeError/KeyError`；轮询中的畸形响应按瞬态错误退避重试。
- **content_list 类型漂移**：`text_level` 非数字、v2 列表项 `content=null` 等不再 TypeError。
- **`-c` 文件根节点非字典**：明确报 `ConfigError`，不再静默使用默认配置。
- **临时解压目录**：每次运行使用唯一目录，绝不再删除输出目录中用户预存的 `_temp_extract/`。
- **合并完整性**：片段缺 md 时抛错，不再静默产出缺内容的合并文档；发布顺序为
  「images 先、md 最后」，并清理本轮未产出的旧 `image_XX.png`。
- **图片引用正则**：路径含成对括号（`fig(1).jpg`）不再被截断。
- **孤立代理项**：`sanitize_text` 移除 `\ud800-\udfff`，避免最后写盘 `UnicodeEncodeError`。
- **`-o` 指向普通文件**：`parse` / `batch` 给出可读错误而非 `NotADirectoryError` /
  `FileExistsError` 裸 traceback。
- **`batch -i` 路径不存在**：退出码 1，不再当作「没有 PDF」成功。
- **下载临时文件**：`.part` 使用唯一文件名，并发下载同一 URL 互不破坏。
- **同日同秒的运行日志**：文件名自动加序号，不再共用同一日志文件。
- **`cache.dir` 默认值**：直接构造配置时也展开 `~`（不再可能创建字面 `~` 目录）。

### Changed

- **版本号单一事实源**：`mineru_parser/_version.py`，`pyproject.toml` 动态读取。
- **切分计划单一事实源**：`plan_chunk_ranges` 同时供实际切分与缓存键映射，二者不可能错位。
- 新增 `engines/fs.py`（原子写入）与 `engines/archives.py`（zip 完整性校验），消除多处重复实现。
- 分层规范澄清：`engines/` 允许 loguru 日志，仍禁止 CLI/Rich/人机输出；新增
  `test/test_architecture.py` 用 AST 自动守护分层与无环依赖、版本号单一来源。
- 移除未使用的 `config.default_filename`、`MarkdownOptions` 别名、`RootConfig.get`、
  `quiet_console`。**注意**：用户 `config.yml` 若显式写了 `config.default_filename`，
  因 `extra="forbid"` 会校验失败，删除该项即可。
- `.githooks/pre-commit` 纳入版本管理（`.gitignore` 放行），并增加 `ruff check`。
- README 精简：版本历史统一见本文件；配置示例与默认值同步。
- 测试：补 `test_fs.py`、`test_utils.py` 及并发/session、状态库原子认领、畸形输入、
  dry-run、token 脱敏、损坏 zip 契约等回归用例。

### Added

- **图形重裁剪（`markdown.recrop_figures`，默认开启）**：MinerU 服务端按 layout
  bbox（被钳制到正文栏宽）渲染 image/chart/table 图片，「出血式」排版的图形
  （箭头、色块延伸到栏外）会被切边。现依据 zip 内 `layout.json`（pt 坐标 bbox +
  嵌套 caption 子块）与 `*_origin.pdf` 本地修复：
  1. 按原 bbox 渲染并检测「内容贴边」（边界带非白像素占比超阈值，疑似被切）；
  2. 贴边时以更大区域重渲染——每侧扩张受相邻 block（含内嵌 caption）与页面
     边界约束，绝不侵入 caption/正文；
  3. 白边内收到真实内容边界后回补安全 padding（最终框 = 内容 bbox + padding，
     只可能多留白，绝不切内容）。
  未贴边图形保持字节不变；`from-json` 目录含 layout.json + origin.pdf 时同样
  生效。新增 `engines/figure_recrop.py` 与 `test/test_figure_recrop.py`。

## v2.2.1 (2026-10-29)

### Changed

- **`batch.batch_concurrency` 默认 1 → 3**：实测批量 5 篇论文顺序处理耗时 25 分钟
  （单篇约 5 分钟，瓶颈在远端 VLM API 推理），并发 3 可约 3 倍提速。
  总在途 API 调用仍受 `split.api_rate_limit`（默认 5）全局信号量约束，
  多文件并发与分片并发共享配额，默认值 3 不会触发 API 限流。
  需要旧行为时设 `--concurrency 1` 或配置文件中改回 `batch_concurrency: 1`。
- 同步修改三处默认值：`default_config.yml`、`BatchConfig` 模型默认、
  `run_batch()` 签名默认，行为一致。

## v2.2.0 (2026-09-15)

基于批量下载论文实战复盘（download-papers-playbook §四）的四阶段改进。

### Breaking Changes

- **batch 输出布局**：`<out>/<stem>_parsed/<stem>.md` → `<out>/<stem>/<stem>.md`，
  与 `parse` 默认布局对齐，消除「目录套目录」。旧 `*_parsed/` 目录不会被删除；
  配合 `--resume` 时因新路径无输出会自动重新解析到新位置（一次性成本）。

### Bug Fixes

- **崩溃不再卡死 `--resume`**：任务状态改为每文件完成时即时回写（`on_complete` 内），
  进程中断不再遗留 RUNNING；`--resume` 启动时还会回收超过
  `batch.stale_running_hours`（新增配置，默认 6 小时）的陈旧 RUNNING 任务。
- **纯空白 token 不再抛裸 traceback**：与缺失 token 同样渲染错误面板并以码 1 退出。
- **`batch -o` 指向不存在的目录不再崩溃**：打开状态库前先创建输出目录。
- **`output.images_dir` 在单文件路径生效**：原先 `process_images` 硬编码 `images/`
  导致配置被忽略；现全路径透传，并新增校验（必须是单路径段）。
- **quiet 模式失败原因可见**：错误统一输出到 stderr（`print_error`），
  `-q` 下为单行纯文本，不再被进度报告器吞掉。

### Features

- **PDF 预检**（`validate_pdf`）：解析/批量前校验文件非空、含 `%PDF` 头、可打开且页数 > 0；
  HTML 伪装的 .pdf 毫秒级报错，不再上传后数分钟才发现。batch 中无效文件警告跳过。
- **解析失败原因透传**：`poll_batch_result` 失败/超时抛 `ParseError`（携带服务端
  `err_msg`），`orchestrate_parse` 失败改为抛异常（成功返回 str），CLI 退出码 1
  且终端/日志显示具体原因而非「解析失败或超时」。退出码保持 0/1 二元。
- **batch 磁盘级断点跳过**：`--resume` 时输出 md 已存在且非空的文件自动跳过
  （磁盘真值先于状态库），全局 `-f` 强制重跑；汇总显示跳过数。
- **分块进度补全**：补发 `part_start` 事件，切分解析时可见每个在途片段。


## v2.1.0 (2026-07-02)

### Bug Fixes

- **修复大 PDF / `--pages` 场景缓存恒失效**：缓存键原本取「切分/提取后派生 PDF 的字节
  SHA256」，而 PyMuPDF `save()` 每次写入都嵌入随机 `/ID` 与时间戳，导致派生字节每次都变、
  缓存永远 miss。改为基于「**源 PDF 内容 SHA256 + 源页码集合**」的稳定标识
  （`compute_source_hash` + `describe_page_token`），与派生文件字节的随机性彻底解耦。
  相同 PDF 连续两次解析现在第二次直接命中缓存、跳过 API。

### Features

- **同一 PDF 的所有片段缓存归入同一目录**，便于查看与管理：
  ```
  <cache_dir>/<model>/<safe_stem>_<hash8>/
      full.zip / p1-50.zip / p51-55.zip / p10-20.zip / h<12hex>.zip
      source.txt   # 记录源文件名，便于人眼辨认
  ```
  目录名含可读文件名前缀与内容短哈希，既好辨认又能区分同名不同内容。
- **命令行输出缓存目录路径**：`parse` 的运行参数面板与结果面板均展示该 PDF 的缓存组目录，
  方便直接进入查看原始 zip；`batch` 汇总表追加缓存根目录。

### Breaking Changes

- 缓存公共函数签名调整（基于已解析路径，移除内部哈希计算）：
  - `get_cached_zip(cache_file: Path) -> bytes | None`
  - `save_to_cache(cache_file: Path, zip_content: bytes) -> Path | None`
  - 新增 `compute_source_hash` / `describe_page_token` / `cache_group_dir` / `cache_zip_path` /
    `write_source_marker`；移除未使用的 `get_default_cache_dir`。
- `parse_pdf_via_api` 新增 `cache_file: Path | None` 参数（编排层按源身份计算后注入）。
- **旧版扁平缓存（`<model>/<hash[:2]>/<hash>.zip`）不会自动迁移**；因缓存本就失效，
  基本无可挽救内容，可手动清理 `~/.cache/mineru_parser/<model>/`。

## v2.0.0 (2026-06-30)

**破坏性重构**：按「专业、健壮、易用、可维护」目标全面分层重写，终端 UI 与日志系统专业化。

### Breaking Changes

- 包结构重构为分层架构：`core/`（业务编排 + loguru）、`commands/`（Typer + Rich）、
  `models/`（Pydantic 配置与 DTO）、`engines/`（可复用纯逻辑）。
  - `api.py` 拆分为 `core/{orchestrator,api_client,http,batch,result}.py`，已删除。
  - `config.py` 迁移为 `models/config.py`（Pydantic v2），已删除。
  - `cli.py` 拆分为 `main.py` + `commands/`，已删除。
  - `progress.py` 替换为 `console.py`（Rich），已删除。
  - 入口改为 `mineru_parser.main:app`。
- 公共 API 调整：单 PDF 解析由 `parse_pdf_via_api_with_auto_split(**25个参数)` 收拢为
  `orchestrate_parse(ParseParams, RunContext)`；批量由 `parse_pdfs_concurrent(list[dict])`
  收拢为 `run_batch(list[ParseParams], RunContext)`。
- 移除 `tqdm` 依赖，进度条统一由 Rich 承担。
- 配置层使用 Pydantic 校验：未知字段报错（`extra="forbid"`）、类型/正整数校验、
  `cache.dir` 自动 `~` 展开。

### Features

- **专业日志系统**：每次运行一个独立日志文件，按天分子目录
  `~/.cache/mineru_parser/logs/YYYY-MM-DD/YYYY-MM-DD_HHMMSS.log`；记录运行命令、起始时间、
  各阶段耗时（apply/upload/poll/download/build）、最终执行结果（`=== RUN START/END ===`）。
- **Rich 终端 UI**：运行参数面板、dry-run 文件清单表、批次结果表、断点续传面板、成功/失败面板、
  动态进度条（spinner + 阶段文本 + 进度），多线程分片下加锁安全。
- 新增 `--verbose` 在终端显示 INFO 级日志；`-q/--quiet/-d/--debug` 控制终端日志级别。
- 配置新增 `download.allow_insecure_fallback`（默认 false），显式控制 zip 下载的 SSL 降级；
  不再全局关闭 urllib3 警告。

### Refactor

- 删除遗留/重复文件：`.mineru_api_client.py`、`mineru_parse_pdf.py`、`demo.py`。
- 删除全局 API 信号量单例（`_api_semaphore`/`get_api_semaphore`/`reset_api_semaphore`），
  改为命令层一次性构造 `RunContext.rate_limiter` 显式注入，消除测试泄漏 workaround。
- `json_parser`：移除死代码 `_sort_items_by_reading_order`；每个 item 仅提取一次文本（原为两次）。
- `pdf_splitter.parse_pages_spec`：不再在函数内记录告警，由编排层统一转发。
- 全局统一 PEP 604 联合类型与 `from __future__ import annotations`；收窄多处裸 `except`。
- 新增测试：`test_logging.py`、`test_state.py`；重写 `test_progress.py`、`test_cli.py`、`test_api.py` 的 download_zip 用例。

### Dependencies

- 新增 `rich>=13.7.0`、`pydantic>=2.5.0`；移除 `tqdm`。

## v1.5.3 (2026-06-30)

### Fixed

- 修复脚注（footnote）被错误堆到 Markdown 文档末尾的问题：当 PDF 正文使用
  `<sup>N</sup>` 形式的脚注引用时（MinerU 对部分 PDF 的常见输出），脚注内容
  无法关联到引用位置，导致所有脚注统一输出到文档末尾，而非跟随引用段落。
  - 原因：`_extract_footnote_refs` 仅识别 Unicode 圆圈数字（①②…）与 LaTeX 上标
    （`$^{N}$`），未识别 HTML 上标 `<sup>N</sup>`，导致 `footnote_pairs` 为空、
    `has_inline_refs=False`，即便配置 `inline_footnotes: true` 也走兜底逻辑把脚注
    全部堆到末尾。
  - 修复：新增 `HTML_SUP_FOOTNOTE_REF_PATTERN`，`_extract_footnote_refs` 同时匹配
    `<sup>N</sup>`。配置 `inline_footnotes: true` 时，脚注会内联到引用段落后。
  - 效果（真实 PDF 验证）：脚注 1 从文档末尾（约第 68k 字符处）移至引用段落之后
    （约第 3.3k 字符处），v1/v2 两种 content_list 均生效。

### Tests

- 新增 `test_footnote_html_sup_ref_inline`：验证 `<sup>N</sup>` 引用在
  `inline_footnotes=True` 时内联到引用段落后、不再堆到文档末尾。
- 完整测试套件：138 个测试全部通过。

### Contributors

- mineru-parser contributors
- Claude（Anthropic）

## v1.5.2 (2026-06-30)

### Fixed

- 修复大 PDF 切分极慢的问题：复杂内部结构的 PDF 用 `pypdf` 切分每 50 页耗时约 37s，
  导致 622 页文档切分阶段总耗时约 8-10 分钟。
  - 原因：`pdf_splitter.py` 使用纯 Python 的 `pypdf` 切分，对部分真实 PDF（复杂资源树/对象流）
    的 `add_page` + `write` 走了极慢路径。实测同一真实 PDF：`pypdf` 切 50 页约 37s，
    `pymupdf`（MuPDF 的 C 绑定）仅约 0.11s。
  - 修复：切分改用 `pymupdf`（`fitz.insert_pdf`），`pypdf` 保留为 fallback。
    新增 `_save_page_range` / `_save_page_indices` 两个底层函数统一写入逻辑。
  - 效果：622 页文档切分从约 480s 降至约 1.5s（提速约 320 倍）。
- 修复切分进度提示时序反直觉的问题：原 `progress_callback("split")` 在切分**完成后**
  才发出，导致终端在 `开始解析` 后切分期间长时间沉默，随后才提示"PDF 需要切分"。
  - 修复：拆分为切分前 `split_start`（"PDF 较大，正在切分为多个片段..."）与切分后
    `split_done`（确切片段数）两个阶段，切分前即给用户反馈。

### Changed

- `pymupdf>=1.23.0` 加入运行时依赖（`pyproject.toml`），`pypdf` 保留作 fallback。

### Tests

- 新增 `test_pdf_splitter.py` 对切分实际输出的测试（此前仅覆盖 `parse_pages_spec` 字符串解析）：
  覆盖 `extract_pages_to_pdf`（连续/非连续页、越界）、`split_pdf_by_limits`（按页/按大小/无需切分）、
  `split_pdf_adaptive`（启用/禁用委托）、`get_pdf_info`，并用 `fitz` 重新打开校验页数与文本。
- 完整测试套件：137 个测试全部通过。

### Contributors

- mineru-parser contributors
- Claude（Anthropic）

## v1.5.1 (2026-06-28)

### Fixed

- 修复 MinerU `chart` 类型图表在最终 Markdown 中丢失的问题。
  - 原因：`content_list.json` / `content_list_v2.json` 将部分图片（如图表、折线图）标记为 `type: "chart"`，但 `json_parser.py` 仅处理 `type: "image"`。
  - 影响：Figure 2、3、4 等图表无法出现在 `full.md` 中。
  - 修复：将 `chart` 类型与 `image` 类型同等处理，支持 `chart_caption` 的读取与输出。
- 修复 `content_list_v2.json` 中 `table` 类型可能丢失的问题。
  - 原因：v2 表格内容位于 `content.html`，caption 位于 `content.table_caption`，但 `_get_text_from_content_v2` 未读取这些字段。
  - 修复：在 `_get_text_from_content_v2` 中提取 v2 table 的 HTML 与 caption，并统一转换为 Markdown 表格。

### Tests

- 新增 `test_chart_caption_as_body_paragraph`：验证 v1 `chart` 类型输出图片与 caption。
- 新增 `test_content_list_v2_chart_caption`：验证 v2 `chart` 类型输出图片与 caption。
- 新增 `test_content_list_v2_table`：验证 v2 `table` 类型保留 caption 与单元格内容。
- 完整测试套件：127 个测试全部通过。

### Contributors

- mineru-parser contributors
- kimi-code（Kimi AI Agent）
- kimi-k2.7（Kimi 大语言模型）

## v1.5.0 (2026-06-22)

### Changed

- `mineru-parse parse` 命令默认输出路径调整为 `{stem}/full.md`。
  - 输入 `table.pdf` 时，默认输出 `.examples/table/full.md`。
  - 使用 `-o/--output` 显式指定输出目录或 Markdown 路径时，保持原有 `{stem}.md` 文件名行为。

### Tests

- 新增 `test/test_cli.py`：验证默认输出路径为 `{stem}_parsed/{stem}/full.md`，且 `output_md_name` 正确传递。
- 完整测试套件：124 个测试全部通过。

### Contributors

- mineru-parser contributors
- kimi-code（Kimi AI Agent）
- kimi-k2.7（Kimi 大语言模型）

## v1.4.0 (2026-06-22)

### Added

- 自动将 MinerU 输出的 HTML `<table>` 转换为标准 Markdown 表格格式。
  - 支持 `colspan` / `rowspan` 展开。
  - 支持 `<th>` 表头识别；无 `<th>` 时默认首行为表头。
  - 对单元格内的 `|` 进行转义。
- `mineru-parse parse` 命令新增详细进度与耗时显示。
  - 输出文件信息、缓存命中、上传、下载、Markdown 生成等阶段提示。
  - 轮询阶段使用 `tqdm` 进度条或动态计数，避免看起来像卡死。
  - 成功/失败时输出耗时（`耗时: X.Xs`）、Markdown 长度与保存路径。
- 新增 `mineru_parser/progress.py` 进度报告模块。
- 新增 `test/test_progress.py` 进度报告器单元测试。

### Changed

- 统一版本号：`pyproject.toml` 与 `mineru_parser/__init__.py` 同步为 `1.4.0`。
- 更新 README 功能列表、版本历史与 Contributors。

### Tests

- 新增 `test/test_json_parser.py`：HTML 表格转换相关测试（简单表格、`<th>`、管道符转义、`colspan`、`rowspan`、JSON 中 `table_body` 转换）。
- 新增 `test/test_cli.py`：`parse` 命令传递 `progress_callback`、`--quiet` 抑制中间进度。
- 完整测试套件：123 个测试全部通过。

### Contributors

- mineru-parser contributors
- kimi-code（Kimi AI Agent）
- kimi-k2.7（Kimi 大语言模型）

## v1.3.0 (2026-06-16)

### Added

- `mineru-parse parse` 命令新增 `-f/--force` 选项，用于强制覆盖已存在的输出目录。
- 对 MinerU 识别的 flowchart 类型图片，在最终 Markdown 中自动保留 ````mermaid` 代码块。

### Fixed

- 脚注位置与格式问题：
  - 扩展脚注引用识别，支持 `$^{N}$` LaTeX 上标格式。
  - 脚注按内容语言使用 `<!-- 脚注 -->`（中文）或 `<!-- footnote -->`（英文）HTML 注释包裹。

### Changed

- 统一版本号：`pyproject.toml` 与 `mineru_parser/__init__.py` 同步为 `1.3.0`。
- 更新 README 功能列表、参数说明、版本历史与 Contributors。
- 新增 `CHANGELOG.md`。

### Tests

- 新增 `test/test_cli.py`：`parse --help` 显示 `--force`、输出目录已存在警告、`-f` 抑制警告。
- 新增 `test/test_json_parser.py`：含/不含 mermaid 的图片提取测试。
- 新增 `test/test_image_processor.py`：图片后处理保留 mermaid 代码块测试。
- 完整测试套件：90 个测试全部通过，覆盖率 54%。

### Contributors

- mineru-parser contributors
- kimi-code（Kimi AI Agent）
- kimi-k2.7（Kimi 大语言模型）

## v1.2.1 (2026-05-29)

### Fixed

- PDF 解析时 `code` 类型块的标题（`code_caption`）丢失问题。
- v1 JSON 中 `code_body` 已包含代码块标记却被二次包裹，导致嵌套代码块的问题。

### Changed

- 代码清理：使用 ruff 修复未使用导入等 lint 问题。

### Tests

- 85 个测试全部通过。

## v1.2.0 (2025-04-15)

### Added

- 自适应分片（`--target-chunk-pages`）。
- 批量并发处理（`--concurrency`）。
- 共享 API 信号量、断点续传（`--resume`）、模拟运行（`--dry-run`）。

## v1.1.0 (2025-04-06)

### Added

- HTTP 连接池优化、PDF 哈希缓存、并行图片处理、API 速率限制。

## v1.0.0

### Added

- 初始版本：PDF 解析、批量处理、缓存、Markdown 生成。
