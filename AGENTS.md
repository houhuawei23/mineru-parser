# AGENTS.md — mineru-parser AI 协作入口

> 面向 AI agent（Claude Code 等）的可机械执行子集。规则与不变式以 `CONVENTIONS.md` 为准；
> 设计原因与实现细节见 `CONVENTIONS.md` §二/§三；用户用法见 `README.md`；版本历史见 `CHANGELOG.md`。

## 目录指针

| 路径 | 作用 |
|---|---|
| `mineru_parser/main.py` + `commands/` | Typer app、全局回调、三个子命令（parse / batch / from-json） |
| `mineru_parser/core/` | 业务编排（orchestrator / api_client / http / batch / result） |
| `mineru_parser/models/` | Pydantic v2 配置与 DTO（`ParseParams` / `RunContext`） |
| `mineru_parser/engines/` | 可复用纯逻辑（splitter / json_parser / markdown / image / cache / state / utils） |
| `mineru_parser/console.py` / `logging_setup.py` / `errors.py` | Rich 终端 UI / loguru 按次日志 / 异常体系 |
| `mineru_parser/default_config.yml` | 打包默认配置（强制存在） |
| `test/` | pytest 套件（按主题分文件，清单见 `CONVENTIONS.md` §四） |
| `api-docs.md` / `api-docs-new.md` | MinerU 官方 API 参考（只读） |
| `CONTRIBUTING.md` | 贡献流程入口；代码规范以 `CONVENTIONS.md` 为准 |

## 硬性规则

1. **分层不可越界**：`commands/` 只做参数解析与 Rich 渲染；`core/` 只用 loguru 不用 Rich；`engines/` 不得耦合 CLI / Rich / 日志（详见 `CONVENTIONS.md` §二）。
2. **Token 零入库**：真实 Token 只经 `MINERU_TOKEN` / `-t` / 本地 `config.yml`，禁止提交（§四）。
3. **不改生成产物与状态库**：`config.yml`、`uv.lock`、`.mineru_batch_state.db`、缓存目录均不手工编辑（§四）。
4. **错误契约**：`orchestrate_parse` / `poll_batch_result` 失败一律抛 `ParseError`，不返回 `None`；退出码保持 0/1（§四）。
5. **不重置并发原语**：无全局信号量，`RunContext.rate_limiter` 每次 CLI 调用构造一次并共享（§三）。
6. **写输出逻辑必补测试**：缓存键、图片命名、输出布局等变更须有对应回归测试（§四）。
7. **健壮性不变式**：外部数据先校验、产物原子落盘、失败抛 `ParseError`、worker 只关自己的 session、切分计划单一事实源（详见 `CONVENTIONS.md` §4.1）。
8. **版本号单一事实源**：只改 `mineru_parser/_version.py`，不要在其他文件手写版本号。
9. git 边界：本目录是独立 git 仓库（`60_Scripts/projects/mineru-parser`）；提交信息用 conventional commits。

## 验证命令

```bash
pip install -e ".[dev]"          # 开发安装
git config core.hooksPath .githooks   # 启用 pre-commit（ruff 格式化/lint + 密钥扫描）
pytest -q                        # 全量测试（改完代码先跑这个）
ruff check .                     # 静态检查
ruff format --check .            # 格式门禁（pre-commit 会格式化）
pytest --cov=mineru_parser       # 覆盖率
mineru-parse --help              # CLI 参数细节的唯一权威
mineru-parse parse ./paper.pdf --dry-run   # 零 API 额度预览
```

`README.md` 的 CLI 参数表与 `api-docs*.md` 不替代 `--help`。
