# mineru-parser

一个面向本地工作流的 Python CLI：调用 MinerU API 解析 PDF，并输出结构化 Markdown。
支持单文件、批量处理、按页解析、结果缓存、自动分片（大文件/大页数）、断点续传以及从 JSON 再生 Markdown。

> 文档导航：规则与不变式见 [`CONVENTIONS.md`](CONVENTIONS.md)（冲突以它为准）；AI 协作入口见
> [`AGENTS.md`](AGENTS.md)（原 `CLAUDE.md` 已改名）；版本历史见 [`CHANGELOG.md`](CHANGELOG.md)；
> MinerU 官方接口参考见 `api-docs.md` / `api-docs-new.md`。

## 功能特性

- 解析本地 PDF 或 arXiv URL 到 Markdown
- 支持页眉、页脚、页码、脚注控制
- 大文件自动分片并发解析与合并
- **自适应分片**：按目标页数切分 PDF 并发调用 API，大幅加速解析
- **批量并发**：多文件同时处理，共享 API 速率限制
- **连接池优化**：HTTP 连接复用，提升批量处理性能
- **智能缓存**：基于「源 PDF 内容 + 页码集合」的稳定缓存键，避免重复调用 API；同一 PDF 的所有片段归入同一缓存目录，便于查看
- **并行图片处理**：CPU 密集型图片转换使用多进程加速
- **图形重裁剪**：修复服务端按 layout bbox 渲染导致的出血图切边（`markdown.recrop_figures`）
- **API 速率限制**：内置并发控制，防止触发 API 限流
- **断点续传**：批量任务支持 `--resume` 从中断处继续
- **模拟运行**：`--dry-run` 预览待处理内容，不消耗 API 额度
- **强制覆盖**：`parse` 命令支持 `-f/--force` 覆盖已有输出目录
- 图片后处理（仅保留被引用图片，统一重命名为 `image_xx.png`）
- 支持从 `content_list.json` / `content_list_v2.json` 重新生成 Markdown
- 对 MinerU 识别的 flowchart 图片自动保留 mermaid 代码块
- 自动将 MinerU 输出的 HTML `<table>` 转换为标准 Markdown 表格
- `parse` 命令实时显示解析进度、耗时与结果，避免长时间等待时看起来像卡死

## 项目结构

```text
mineru-parser/
├── mineru_parser/
│   ├── main.py               # Typer app 入口 + 全局回调 + bootstrap
│   ├── _version.py           # 版本号唯一事实源（pyproject 动态读取）
│   ├── console.py            # Rich 终端 UI（面板/表格/进度条）
│   ├── logging_setup.py      # loguru 每次运行日志（按天分子目录）
│   ├── errors.py             # 统一异常体系
│   ├── default_config.yml    # 默认配置（强制存在）
│   ├── models/               # Pydantic 配置与 DTO
│   │   ├── config.py         #   RootConfig + load_config
│   │   └── params.py         #   ParseParams / RunContext
│   ├── core/                 # 业务编排（loguru 记录日志）
│   │   ├── orchestrator.py   #   单 PDF 解析 + 自动分片
│   │   ├── api_client.py     #   MinerU HTTP 传输
│   │   ├── http.py           #   线程本地连接池
│   │   ├── batch.py          #   并发批处理
│   │   └── result.py         #   ParseResult
│   ├── commands/             # Typer 子命令（parse / batch / from-json）
│   └── engines/              # 可复用纯逻辑
│       ├── pdf_splitter.py   #   PDF 按页/大小切分 + 预检
│       ├── json_parser.py    #   content_list JSON -> Markdown
│       ├── markdown.py       #   Markdown 生成与合并
│       ├── image_processor.py#   图片重命名与格式转换
│       ├── figure_recrop.py  #   出血图形重裁剪
│       ├── cache.py          #   解析结果缓存
│       ├── state.py          #   批量状态（断点续传）
│       ├── fs.py             #   原子写入原语
│       ├── archives.py       #   zip 完整性校验
│       └── utils.py          #   URL 解析与下载
├── test/                     # 单元测试
├── config.yml                # 本地配置（不入库，请勿提交真实 token）
├── config.example.yml        # 配置示例
└── pyproject.toml
```

## 环境要求

- Python 3.10+
- 能访问 MinerU API
- 有效的 MinerU Token

## 安装

```bash
git clone <your-repo-url>
cd mineru-parser
pip install -e .
```

开发依赖：

```bash
pip install -e ".[dev]"
```

## 快速开始

### 1) 配置 Token

推荐使用环境变量：

```bash
export MINERU_TOKEN="your_token_here"
```

或者复制配置文件并填写：

```bash
cp config.example.yml config.yml
# 编辑 config.yml，在 api.token 处填入你的 token
```

### 2) 解析单个 PDF

```bash
mineru-parse parse ./paper.pdf
```

### 3) 解析指定页码范围

```bash
mineru-parse parse ./paper.pdf --pages 10-20,30-40
```

### 4) 解析 arXiv 链接

```bash
mineru-parse parse "https://arxiv.org/abs/2402.03300"
```

### 5) 批量解析目录

```bash
# 基础批量处理
mineru-parse batch -i ./pdfs -o ./outputs -r

# 断点续传（从中断处继续）
mineru-parse batch -i ./pdfs -o ./outputs -r --resume

# 重置失败任务并重试
mineru-parse batch -i ./pdfs -o ./outputs -r --reset-failed

# 模拟运行（预览不实际调用 API）
mineru-parse batch -i ./pdfs -o ./outputs -r --dry-run

# 自适应分片加速（将 PDF 切分为 20 页片段并发解析）
mineru-parse parse ./paper.pdf --target-chunk-pages 20

# 批量并发（同时处理 3 个文件）
mineru-parse batch -i ./pdfs -o ./outputs --concurrency 3

# 自适应分片 + 批量并发组合使用
mineru-parse batch -i ./pdfs -o ./outputs --concurrency 3 --target-chunk-pages 20
```

### 6) 从 JSON 再生 Markdown

```bash
mineru-parse from-json ./paper_parsed -o ./paper_full.md
```

### 7) 导出可核实的 PDF 引文

```bash
mineru-parse parse ./source.pdf --citation-manifest -o ./citation-output
mineru-parse parse ./source.pdf --citation-manifest --target-chunk-pages 0 \
  --replay-zip ./full.zip -o ./citation-replay
mineru-parse parse ./source.pdf --citation-manifest --target-chunk-pages 20 \
  --replay-zip ./part1.zip --replay-zip ./part2.zip -o ./citation-replay-split
```

- `--citation-manifest` 输出 `paper.md`；识别出独立书目后，同时输出 `ref.md` 和 `citations.json`。引文组的每个成员都须有原 PDF 内链、唯一的书目目的地和唯一的最终正文位置。已识别书目且无可证实引文时，清单的 `mentions` 为空。终端回执和运行日志分别展示候选、已核实组数及弃判原因；候选数包含公式编号等表面相似文本，不代表论文的实际引文总数。
- `--replay-zip` 接收**同版原 PDF**和已保存的 MinerU ZIP（例如缓存中的 `full.zip` 或分片 ZIP）。分片时按原解析顺序重复传入 ZIP，使用相同的 `--pages`、分片参数及配置；示例中第二个命令需要一个未分片 ZIP，第三个命令假定原解析恰有两片。此模式无需 API Token，不访问网络，也不读写缓存。ZIP 顺序和来源由调用者提供；引文仍须通过本地 PDF 坐标、文本及最终 Markdown 核验。
- 无可独立分出的书目时保留完整 Markdown。扫描页、缺失文本坐标、未解析的目的地、跨行或范围型引文、非唯一对应会弃判；保留其显示文字。已有引文产物且本次无法绑定时，请改用空目录，以免误用旧清单。

## CLI 用法

查看帮助：

```bash
mineru-parse --help
mineru-parse parse --help
mineru-parse batch --help
mineru-parse from-json --help
```

### 全局参数

| 参数 | 说明 |
|------|------|
| `-c, --config` | 指定用户配置（覆盖默认配置） |
| `-f, --force` | 强制覆盖输出 |
| `--no-cache` | 禁用缓存 |
| `--no-merge-paragraphs` | 禁用跨页段落合并 |
| `--no-inline-footnotes` | 脚注放在页末而非段落后 |
| `-q, --quiet` | 静默模式 |
| `-d, --debug` | 调试模式 |
| `--verbose` | 在终端显示 INFO 级日志 |
| `--dry-run` | 模拟运行，不调用 API（`parse` / `batch` 均生效） |
| `--version` | 显示版本信息 |

### parse 命令参数

| 参数 | 说明 |
|------|------|
| `-o, --output` | 输出目录或 Markdown 路径 |
| `-t, --token` | 临时覆盖 Token |
| `-m, --model` | 解析模型：`vlm`（默认）或 `pipeline` |
| `--header` | 添加页眉 |
| `--footer` | 添加页脚 |
| `--page-number` | 添加页码 |
| `--no-footnote` | 关闭脚注 |
| `--pages` | 仅解析指定页（如 `10-20,30-40`） |
| `--target-chunk-pages` | 自适应分片目标页数（0=仅超限切分，>0=始终切分到此大小） |
| `-f, --force` | 强制覆盖已存在的输出目录 |

### batch 输出布局

自 v2.2.0 起，batch 输出与 `parse` 默认布局对齐：`<out>/<pdf_stem>/<pdf_stem>.md`
（不再多一层 `<stem>_parsed/` 嵌套）。递归处理（`-r`）时镜像输入目录结构：
`<out>/<相对子目录>/<pdf_stem>/<pdf_stem>.md`，不同子目录下的同名 PDF 不会互相覆盖。
旧的 `*_parsed/` 目录不会被删除或迁移；配合 `--resume` 时，因新路径下无输出文件会自动重新解析到新位置（一次性成本）。

### batch 断点与跳过

- `--resume`：优先看磁盘——目标输出 md 已存在且非空则跳过（并同步状态库）；
  状态库中上次崩溃遗留的 RUNNING 任务超过 `batch.stale_running_hours`（默认 6 小时）
  会被自动回收为可重试。
- `-f/--force`（全局）：配合 `--resume` 可强制重新解析已有输出的文件。
- 每个文件完成即回写状态，进程中断不再遗留 RUNNING。

### batch 命令参数

| 参数 | 说明 |
|------|------|
| `-i, --input` | 输入 PDF 文件或目录（必需） |
| `-o, --output` | 输出目录 |
| `-r, --recursive` | 递归处理子目录 |
| `-I, --include` | 包含的文件模式 |
| `-E, --exclude` | 排除的文件模式（正则） |
| `--resume` | 断点续传模式：跳过已完成与已有输出的文件 |
| `--reset-failed` | 重置失败任务状态 |
| `--concurrency` | 并发处理文件数（默认从配置读取，1=顺序） |
| `--target-chunk-pages` | 自适应分片目标页数（0=仅超限切分，>0=始终切分到此大小） |

## 配置说明

配置加载优先级（后者覆盖前者）的完整规则见 `CONVENTIONS.md` §2.2，此处不重复。

### 关键配置项

以下为常用项及默认值（完整默认值见 `mineru_parser/default_config.yml`）：

```yaml
api:
  token: ""                          # API Token（建议用 MINERU_TOKEN 环境变量）
  base_url: "https://mineru.net/api/v4"
  model_version: "vlm"               # 默认模型
  poll_interval: 10                  # 轮询间隔（秒）
  max_wait: 1200                     # 最大等待时间（秒）

download:
  max_retries: 5                     # 结果 zip 下载重试次数
  retry_wait_cap: 30
  allow_insecure_fallback: false     # 仅在信任网络下才建议开启

cache:
  enabled: true                      # 启用缓存
  dir: "~/.cache/mineru_parser"       # 缓存目录

split:
  page_limit: 50                     # 每片最大页数
  file_size_limit_mb: 200            # 文件大小限制（MB）
  max_workers: 20                    # 分片 I/O 并发线程数
  api_rate_limit: 5                  # API 并发限制（跨文件/分片共享）
  target_chunk_pages: 0              # 自适应分片目标页数（0=仅超限切分）

batch:
  include_pattern: "*.pdf"
  exclude_pattern: ""
  batch_concurrency: 3               # 批量并发文件数（1=顺序）
  stale_running_hours: 6             # 崩溃 RUNNING 的回收阈值

markdown:
  include_header: false              # 包含页眉
  include_footer: false              # 包含页脚
  include_page_number: false         # 包含页码
  include_footnote: true             # 包含脚注
  merge_paragraphs: true             # 合并跨页段落
  inline_footnotes: true             # 脚注内联到段落
  recrop_figures: true               # 出血图形重裁剪
```

建议：

- 生产/共享环境优先使用环境变量管理 Token
- 不要在仓库里提交真实 Token

## 输出说明

默认输出路径：`<pdf_stem>/full.md`

即输入 `paper.pdf` 时，默认生成：

```
paper/
├── full.md      # 最终 Markdown
└── images/      # 被 Markdown 引用的图片（统一为 PNG）
```

使用 `-o/--output` 显式指定输出目录或 Markdown 路径时，保持原有行为：输出文件名为 `<pdf_stem>.md`，并位于指定的输出目录下。

## 开发与测试

```bash
pip install -e ".[dev]"            # 或 uv sync
git config core.hooksPath .githooks   # 启用 pre-commit（ruff 格式化/lint + 密钥扫描）
pytest -q                          # 全部测试
pytest --cov=mineru_parser --cov-report=html   # 覆盖率
ruff check .                       # 静态检查
```

贡献约定见 `CONTRIBUTING.md`，代码规范与不变式见 `CONVENTIONS.md`。

## 性能优化说明

本版本包含多项性能优化：

1. **HTTP 连接池**：复用 TCP 连接，减少 SSL 握手开销
2. **哈希缓存**：PDF 文件哈希结果 LRU 缓存，避免重复计算
3. **并行图片处理**：图片格式转换使用多进程加速
4. **API 速率限制**：共享信号量控制跨文件/分片的总并发 API 调用数
5. **自适应分片**：按目标页数切分 PDF，多片段并发调用 API，单文件解析速度提升约 N 倍（N=min(分片数, api_rate_limit)）
6. **批量并发**：多文件同时处理，共享 API 信号量，批量处理速度提升约 batch_concurrency 倍
7. **高速切分**：PDF 切分使用 `pymupdf`（C 实现），复杂大 PDF 切分比纯 Python `pypdf` 快约数百倍

## 常见问题

- **提示未配置 Token**
  设置 `MINERU_TOKEN` 或在 `config.yml` / `-c` 中填入 `api.token`。

- **大图被切分**
  使用 `--model pipeline`，通常更适合保留完整图像。

- **解析很慢或超时**
  调整 `api.poll_interval`、`api.max_wait`，并检查网络连通性。

- **批量任务中断了如何恢复**
  使用 `--resume` 参数继续处理：`mineru-parse batch -i ./pdfs --resume`。
  已有输出 md 的文件会自动跳过；配合 `-f` 可强制全部重跑。中断遗留的任务超过
  `batch.stale_running_hours` 会自动回收重试。

- **输入文件是损坏/伪装的 PDF（如反爬站点返回的 HTML）**
  会在解析前被预检拦截并跳过（`parse` 直接报错退出，`batch` 警告后只处理有效文件），
  不再等到上传后才失败。

- **如何预览批量任务不消耗 API 额度**
  使用 `--dry-run` 参数：`mineru-parse batch -i ./pdfs --dry-run`

## 安全与开源发布建议

- 发布前确认 `config.yml` 中 `api.token` 为空
- 确保没有将本地缓存、测试产物、解析结果上传到公开仓库
- 建议定期轮换 Token

## 贡献

欢迎提交 Issue / PR，具体见 `CONTRIBUTING.md`。

### Contributors

- [mineru-parser contributors](https://github.com/houhuawei23/mineru-parser)
- [kimi-code](https://github.com/kimi-code) — AI 协作 agent（共同开发者）
- GLM-5.2 — AI 协作模型（共同开发者）
- kimi-code（Kimi AI Agent）
- kimi-k2.7（Kimi 大语言模型）

## License

MIT，见 `LICENSE`。
