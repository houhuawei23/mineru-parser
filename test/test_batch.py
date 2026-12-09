"""批量并发编排（run_batch）单元测试。"""

from __future__ import annotations

import threading
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from mineru_parser.core.batch import run_batch
from mineru_parser.errors import ParseError
from mineru_parser.models.config import ApiConfig, CacheConfig, RootConfig
from mineru_parser.models.params import ParseParams, RunContext


def _setup(tmp_path: Path, names: list[str]):
    cfg = RootConfig(
        api=ApiConfig(token="t"), cache=CacheConfig(dir=tmp_path / "cache")
    )
    tasks = [
        ParseParams(
            pdf_path=tmp_path / f"{n}.pdf",
            token="t",
            output_dir=tmp_path / n,
            config=cfg,
        )
        for n in names
    ]
    ctx = RunContext(
        config=cfg,
        rate_limiter=threading.Semaphore(5),
        log_path=tmp_path / "run.log",
        run_started_at=datetime(2026, 12, 10),
    )
    return tasks, ctx


def test_run_batch_success_aligned_by_index(tmp_path: Path) -> None:
    tasks, ctx = _setup(tmp_path, ["a", "b", "c"])

    def fake_orch(params, ctx):
        return f"# {params.pdf_path.stem}"

    with patch("mineru_parser.core.batch.orchestrate_parse", side_effect=fake_orch):
        results = run_batch(tasks, ctx, batch_concurrency=3)

    assert [r.success for r in results] == [True, True, True]
    assert [r.markdown for r in results] == ["# a", "# b", "# c"]
    assert [r.md_path.name for r in results] == ["a.md", "b.md", "c.md"]


def test_run_batch_single_failure_does_not_abort_others(tmp_path: Path) -> None:
    tasks, ctx = _setup(tmp_path, ["a", "b", "c"])

    def fake_orch(params, ctx):
        name = params.pdf_path.stem
        if name == "b":
            raise ParseError("业务失败")
        if name == "c":
            raise RuntimeError("崩溃")
        return "# a"

    with patch("mineru_parser.core.batch.orchestrate_parse", side_effect=fake_orch):
        results = run_batch(tasks, ctx, batch_concurrency=3)

    assert [r.success for r in results] == [True, False, False]
    assert "业务失败" in (results[1].error or "")
    assert "崩溃" in (results[2].error or "")


def test_run_batch_on_complete_reports_every_task(tmp_path: Path) -> None:
    tasks, ctx = _setup(tmp_path, ["a", "b"])
    seen: list[tuple[int, bool]] = []

    with patch("mineru_parser.core.batch.orchestrate_parse", return_value="# md"):
        run_batch(
            tasks,
            ctx,
            batch_concurrency=2,
            on_complete=lambda idx, r: seen.append((idx, r.success)),
        )

    assert sorted(seen) == [(0, True), (1, True)]


def test_run_batch_closes_each_worker_session(tmp_path: Path) -> None:
    """每个任务结束只关闭自己线程的 session（不跨线程批量关闭）。"""
    tasks, ctx = _setup(tmp_path, ["a", "b", "c"])

    with (
        patch("mineru_parser.core.batch.orchestrate_parse", return_value="# md"),
        patch("mineru_parser.core.batch.close_session") as mock_close,
    ):
        run_batch(tasks, ctx, batch_concurrency=2)

    assert mock_close.call_count == 3
