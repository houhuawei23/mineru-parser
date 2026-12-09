"""配置模块单元测试。"""

from pathlib import Path

import pytest

from mineru_parser.models.config import ConfigError, load_config


def test_load_config_defaults(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """从 default_config.yml 加载配置（无当前目录 config.yml 干扰）。"""
    monkeypatch.chdir(tmp_path)
    cfg = load_config(None)
    assert cfg.base_url == "https://mineru.net/api/v4"
    assert cfg.model_version == "vlm"
    assert cfg.markdown.include_footnote is True
    assert cfg.markdown.include_header is False
    assert cfg.page_limit == 50
    assert cfg.max_workers == 20
    assert cfg.target_chunk_pages == 0
    assert cfg.api_rate_limit == 5
    assert cfg.batch_concurrency == 3


def test_load_config_explicit_missing_raises() -> None:
    """命令行 -c 指向不存在的文件时抛出 ConfigError。"""
    with pytest.raises(ConfigError, match="配置文件不存在"):
        load_config(Path("/nonexistent/user_config.yaml"))


class TestImagesDirValidation:
    """output.images_dir 必须是单路径段（Phase 4b）。"""

    def test_default_valid(self) -> None:
        from mineru_parser.models.config import OutputConfig

        assert OutputConfig().images_dir == "images"

    def test_custom_valid(self) -> None:
        from mineru_parser.models.config import OutputConfig

        assert OutputConfig(images_dir="pics").images_dir == "pics"

    def test_path_separators_rejected(self) -> None:
        import pytest

        from mineru_parser.models.config import OutputConfig

        for bad in ("a/b", "a\\b", ".", "..", ""):
            with pytest.raises(Exception):  # noqa: B017 — pydantic ValidationError
                OutputConfig(images_dir=bad)


def test_config_precedence(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """优先级：默认 < 当前目录 config.yml < 环境变量 < -c 文件。"""
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yml").write_text("api:\n  token: from_cwd\n", encoding="utf-8")
    cli = tmp_path / "cli.yml"
    cli.write_text("api:\n  token: from_cli\n", encoding="utf-8")
    monkeypatch.setenv("MINERU_TOKEN", "from_env")

    assert load_config(None).token == "from_env"
    assert load_config(cli).token == "from_cli"

    monkeypatch.delenv("MINERU_TOKEN")
    assert load_config(None).token == "from_cwd"
    assert load_config(cli).token == "from_cli"


def test_subcommand_config_rebuilds_rate_limiter(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """子命令 -c 重载配置后，rate_limiter 必须按新的 api_rate_limit 重建。"""
    import threading
    from datetime import datetime

    from mineru_parser.commands._shared import resolve_subcommand_config
    from mineru_parser.models.params import RunContext

    monkeypatch.chdir(tmp_path)
    rc = RunContext(
        config=load_config(None),
        rate_limiter=threading.Semaphore(2),
        log_path=tmp_path / "run.log",
        run_started_at=datetime.now(),
    )
    cli = tmp_path / "cli.yml"
    cli.write_text("split:\n  api_rate_limit: 7\n", encoding="utf-8")

    assert resolve_subcommand_config(rc, cli) is rc
    assert rc.config.api_rate_limit == 7
    assert rc.rate_limiter._value == 7


def test_subcommand_config_layers_on_main_config(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """子命令 -c 叠加在主命令 -c 之上，而不是从零重载丢掉主层。"""
    import threading
    from datetime import datetime

    from mineru_parser.commands._shared import resolve_subcommand_config
    from mineru_parser.models.params import RunContext

    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("MINERU_TOKEN", raising=False)
    main_c = tmp_path / "main.yml"
    main_c.write_text(
        "api:\n  token: from_main\n  base_url: https://main.example/api\n",
        encoding="utf-8",
    )
    sub_c = tmp_path / "sub.yml"
    sub_c.write_text("markdown:\n  include_header: true\n", encoding="utf-8")

    rc = RunContext(
        config=load_config(main_c),
        rate_limiter=threading.Semaphore(5),
        log_path=tmp_path / "run.log",
        run_started_at=datetime.now(),
        cli_config_path=main_c,
    )
    resolve_subcommand_config(rc, sub_c)

    assert rc.config.token == "from_main"
    assert rc.config.base_url == "https://main.example/api"
    assert rc.config.markdown.include_header is True


def test_non_dict_yaml_root_raises(tmp_path: Path) -> None:
    """-c 文件根节点不是字典：明确报错，而不是静默使用默认配置。"""
    bad = tmp_path / "bad.yml"
    bad.write_text("- 1\n- 2\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="根节点必须为字典"):
        load_config(bad)


def test_model_defaults_match_default_config_yaml() -> None:
    """Pydantic 默认值必须与 default_config.yml 一致（防止「改一处漏三处」漂移）。"""
    import yaml

    from mineru_parser.models.config import RootConfig, _find_default_config

    raw = yaml.safe_load(_find_default_config().read_text(encoding="utf-8"))
    cfg = RootConfig()
    for section, values in raw.items():
        if not isinstance(values, dict):
            continue
        sub = getattr(cfg, section)
        for key, expected in values.items():
            actual = getattr(sub, key)
            if isinstance(actual, Path):
                expected = Path(expected).expanduser()
            assert actual == expected, (
                f"{section}.{key}: 模型 {actual!r} != YAML {expected!r}"
            )
