"""
MinerU PDF 解析器：将 PDF 解析为 Markdown，支持页眉、页脚、页码、脚注。

分层结构见 ``CONVENTIONS.md``：``commands/``（Typer + Rich）、``core/``（业务编排）、
``engines/``（可复用纯逻辑）、``models/``（Pydantic 配置与 DTO）。
"""

from mineru_parser._version import __version__
from mineru_parser.core.batch import run_batch
from mineru_parser.core.orchestrator import orchestrate_parse, parse_pdf_via_api
from mineru_parser.core.result import ParseResult
from mineru_parser.engines.markdown import regenerate_markdown_from_json
from mineru_parser.errors import ConfigError
from mineru_parser.models.config import RootConfig as Config
from mineru_parser.models.config import load_config
from mineru_parser.models.params import ParseParams, RunContext

__all__ = [
    "__version__",
    "load_config",
    "Config",
    "ConfigError",
    "ParseParams",
    "RunContext",
    "ParseResult",
    "orchestrate_parse",
    "run_batch",
    "parse_pdf_via_api",
    "regenerate_markdown_from_json",
]
