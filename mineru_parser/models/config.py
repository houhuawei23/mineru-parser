"""Pydantic v2 配置模型与加载。

配置加载优先级（后者覆盖前者）::

    包内 default_config.yml  <  当前目录 config.yml  <  环境变量 MINERU_TOKEN  <  -c 指定文件

所有配置项的类型校验、路径展开与未知字段拦截由 Pydantic 负责；
:class:`RootConfig` 同时暴露一组扁平 ``@property``，供编排层与引擎沿用旧读取点
（``cfg.cache_dir`` / ``cfg.api_rate_limit`` 等）而无需改动。
"""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from mineru_parser.errors import ConfigError

# 当前工作目录下自动加载的用户配置文件名（与包内 default_config.yml 区分）
LOCAL_USER_CONFIG_NAME = "config.yml"


def _deep_merge(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """深合并 ``overlay`` 到 ``base``，``overlay`` 优先。"""
    result = dict(base)
    for k, v in overlay.items():
        if k in result and isinstance(result[k], dict) and isinstance(v, dict):
            result[k] = _deep_merge(result[k], v)
        else:
            result[k] = v
    return result


def _find_default_config() -> Path:
    """定位包内 ``default_config.yml``（pyproject 强制作为 package-data 打包）。

    用户级覆盖统一走 ``config.yml`` / ``-c``，不再从 cwd 猜测同名文件。
    """
    pkg_dir = Path(__file__).resolve().parent.parent  # .../mineru_parser/
    default_path = pkg_dir / "default_config.yml"
    if default_path.exists():
        return default_path
    raise ConfigError(
        f"未找到 default_config.yml（安装包可能损坏）: {default_path}\n"
        "请重新安装 mineru-parser，或通过 -c/--config 指定完整配置。"
    )


# ==================== 子模型 ====================

_FORBID = ConfigDict(extra="forbid", protected_namespaces=())


class ApiConfig(BaseModel):
    model_config = _FORBID

    base_url: str = "https://mineru.net/api/v4"
    model_version: str = "vlm"
    token: str = ""
    request_timeout_apply: int = 60
    request_timeout_upload: int = 600
    request_timeout_poll: int = 60
    request_timeout_download: int = 300
    poll_interval: int = 10
    max_wait: int = 1200

    @field_validator("poll_interval", "max_wait")
    @classmethod
    def _positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("必须为正整数")
        return v


class DownloadConfig(BaseModel):
    model_config = _FORBID

    max_retries: int = 5
    retry_wait_cap: int = 30
    allow_insecure_fallback: bool = False

    @field_validator("max_retries")
    @classmethod
    def _non_negative(cls, v: int) -> int:
        if v < 0:
            raise ValueError("不能为负数")
        return v


class SplitConfig(BaseModel):
    model_config = _FORBID

    file_size_limit_mb: float = 200.0
    page_limit: int = 50
    max_workers: int = 20
    temp_dir_prefix: str = "mineru_split_"
    part_md_name: str = "full.md"
    target_chunk_pages: int = 0
    api_rate_limit: int = 5

    @field_validator("page_limit", "max_workers", "api_rate_limit")
    @classmethod
    def _positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("必须为正整数")
        return v


class CacheConfig(BaseModel):
    model_config = _FORBID

    enabled: bool = True
    # validate_default：默认值也要展开 ~，否则直接构造 RootConfig() 时
    # cache_dir 会带字面 ~，后续 mkdir 会创建名为 "~" 的目录。
    dir: Path = Field(default=Path("~/.cache/mineru_parser"), validate_default=True)
    hash_chunk_size: int = 8192

    @field_validator("dir", mode="before")
    @classmethod
    def _expand(cls, v: Any) -> Path:
        return Path(v).expanduser()

    @field_validator("hash_chunk_size")
    @classmethod
    def _positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("必须为正整数")
        return v


class MarkdownConfig(BaseModel):
    """Markdown 输出选项。"""

    model_config = _FORBID

    include_header: bool = False
    include_footer: bool = False
    include_page_number: bool = False
    include_footnote: bool = True
    merge_paragraphs: bool = True
    inline_footnotes: bool = True
    # 依据 zip 内 layout.json + origin.pdf 修复服务端 layout bbox 切边的图形
    recrop_figures: bool = True


class OutputConfig(BaseModel):
    model_config = _FORBID

    parsed_suffix: str = "_parsed"
    zip_suffix: str = "_parsed.zip"
    images_dir: str = "images"

    @field_validator("images_dir")
    @classmethod
    def _single_path_segment(cls, v: str) -> str:
        """images_dir 必须是单路径段，防止图片引用逃出 md 所在目录。"""
        if not v or v in (".", "..") or "/" in v or "\\" in v:
            raise ValueError("必须是单个路径段（不能含 / \\ . ..）")
        return v


class BatchConfig(BaseModel):
    model_config = _FORBID

    include_pattern: str = "*.pdf"
    exclude_pattern: str = ""
    batch_concurrency: int = 3
    # --resume 时 RUNNING 状态超过该时长视为进程崩溃遗留，自动回收为可重试
    stale_running_hours: float = 6.0

    @field_validator("batch_concurrency")
    @classmethod
    def _positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("必须为正整数")
        return v

    @field_validator("stale_running_hours")
    @classmethod
    def _non_negative(cls, v: float) -> float:
        if v < 0:
            raise ValueError("不能为负数")
        return v


class PdfDownloadConfig(BaseModel):
    model_config = _FORBID

    # URL/arXiv PDF 下载超时（秒），由 commands/parse.py 在解析 URL 输入时使用
    timeout: int = 120

    @field_validator("timeout")
    @classmethod
    def _positive(cls, v: int) -> int:
        if v <= 0:
            raise ValueError("必须为正整数")
        return v


class ConfigMeta(BaseModel):
    model_config = _FORBID

    env_token_var: str = "MINERU_TOKEN"


class RootConfig(BaseModel):
    """MinerU 解析器根配置。所有值来自配置文件，经 Pydantic 校验。"""

    model_config = _FORBID

    api: ApiConfig = Field(default_factory=ApiConfig)
    download: DownloadConfig = Field(default_factory=DownloadConfig)
    split: SplitConfig = Field(default_factory=SplitConfig)
    cache: CacheConfig = Field(default_factory=CacheConfig)
    markdown: MarkdownConfig = Field(default_factory=MarkdownConfig)
    output: OutputConfig = Field(default_factory=OutputConfig)
    batch: BatchConfig = Field(default_factory=BatchConfig)
    pdf_download: PdfDownloadConfig = Field(default_factory=PdfDownloadConfig)
    config: ConfigMeta = Field(default_factory=ConfigMeta)

    # -------- 扁平属性兼容（沿用旧 Config 的读取点） --------
    # api
    @property
    def token(self) -> str:
        return self.api.token

    @property
    def base_url(self) -> str:
        return self.api.base_url

    @property
    def model_version(self) -> str:
        return self.api.model_version

    @property
    def poll_interval(self) -> int:
        return self.api.poll_interval

    @property
    def max_wait(self) -> int:
        return self.api.max_wait

    @property
    def request_timeout_apply(self) -> int:
        return self.api.request_timeout_apply

    @property
    def request_timeout_upload(self) -> int:
        return self.api.request_timeout_upload

    @property
    def request_timeout_poll(self) -> int:
        return self.api.request_timeout_poll

    @property
    def request_timeout_download(self) -> int:
        return self.api.request_timeout_download

    # split
    @property
    def file_size_limit_mb(self) -> float:
        return self.split.file_size_limit_mb

    @property
    def page_limit(self) -> int:
        return self.split.page_limit

    @property
    def max_workers(self) -> int:
        return self.split.max_workers

    @property
    def temp_dir_prefix(self) -> str:
        return self.split.temp_dir_prefix

    @property
    def part_md_name(self) -> str:
        return self.split.part_md_name

    @property
    def target_chunk_pages(self) -> int:
        return self.split.target_chunk_pages

    @property
    def api_rate_limit(self) -> int:
        return self.split.api_rate_limit

    # cache
    @property
    def cache_enabled(self) -> bool:
        return self.cache.enabled

    @property
    def cache_dir(self) -> Path:
        return self.cache.dir

    @property
    def cache_hash_chunk_size(self) -> int:
        return self.cache.hash_chunk_size

    # output
    @property
    def output_parsed_suffix(self) -> str:
        return self.output.parsed_suffix

    @property
    def output_zip_suffix(self) -> str:
        return self.output.zip_suffix

    @property
    def output_images_dir(self) -> str:
        return self.output.images_dir

    # download
    @property
    def download_max_retries(self) -> int:
        return self.download.max_retries

    @property
    def download_retry_wait_cap(self) -> int:
        return self.download.retry_wait_cap

    @property
    def allow_insecure_fallback(self) -> bool:
        return self.download.allow_insecure_fallback

    # batch
    @property
    def batch_include_pattern(self) -> str:
        return self.batch.include_pattern

    @property
    def batch_exclude_pattern(self) -> str:
        return self.batch.exclude_pattern

    @property
    def batch_concurrency(self) -> int:
        return self.batch.batch_concurrency

    @property
    def batch_stale_running_hours(self) -> float:
        return self.batch.stale_running_hours

    # pdf_download
    @property
    def pdf_download_timeout(self) -> int:
        return self.pdf_download.timeout


def _read_yaml_dict(path: Path, *, label: str) -> dict[str, Any]:
    """读取 YAML 文件并要求根节点为字典，失败统一转 ConfigError。"""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        raise ConfigError(f"{label} 解析失败 {path}: {e}") from e
    except OSError as e:
        raise ConfigError(f"读取 {label} 失败 {path}: {e}") from e
    if data is None:
        return {}
    if not isinstance(data, dict):
        raise ConfigError(f"{label} 格式错误（根节点必须为字典）: {path}")
    return data


def load_config(config_path: Path | list[Path] | None = None) -> RootConfig:
    """加载配置：包内默认 → 当前目录 ``config.yml`` → 环境变量 → ``-c`` 文件（可多层）→ Pydantic 校验。

    :param config_path: 单个或多个 ``-c`` 配置文件；多个时按顺序后者覆盖前者
        （主命令 ``-c`` 在前、子命令 ``-c`` 在后即自然叠加）。
    """
    if config_path is None:
        cli_paths: list[Path] = []
    elif isinstance(config_path, Path):
        cli_paths = [config_path]
    else:
        cli_paths = list(config_path)

    data = _read_yaml_dict(_find_default_config(), label="default_config.yml")

    # 工作目录下的 config.yml（用户项目级配置）
    cwd_user = Path.cwd() / LOCAL_USER_CONFIG_NAME
    if cwd_user.exists():
        data = _deep_merge(data, _read_yaml_dict(cwd_user, label="用户配置文件"))

    # 先解析全部 -c 文件（它们的 config.env_token_var 也应生效），但 token 的
    # 注入顺序仍保持「env 低于 -c」：先注 env，再合并 -c。
    cli_layers = [
        _read_yaml_dict(p, label="用户配置文件") if p.exists() else None
        for p in cli_paths
    ]
    for p, layer in zip(cli_paths, cli_layers, strict=True):
        if layer is None:
            raise ConfigError(f"配置文件不存在: {p.resolve()}")

    env_var = "MINERU_TOKEN"
    for layer in [data, *(layer for layer in cli_layers if layer is not None)]:
        meta = layer.get("config")
        if isinstance(meta, dict) and meta.get("env_token_var"):
            env_var = str(meta["env_token_var"])
    env_tok = os.environ.get(env_var, "").strip()
    if env_tok:
        api = data.setdefault("api", {})
        if not isinstance(api, dict):
            raise ConfigError("配置格式错误：api 必须是字典（mapping）")
        api["token"] = env_tok

    # 命令行 -c 指定的文件（最高优先级，按出现顺序覆盖上述各层）
    for layer in cli_layers:
        if layer is not None:
            data = _deep_merge(data, layer)

    try:
        return RootConfig.model_validate(data)
    except ValidationError as e:
        raise ConfigError(f"配置校验失败:\n{e}") from e
