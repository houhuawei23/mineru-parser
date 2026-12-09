"""批量状态管理（断点续传）单元测试。"""

from __future__ import annotations

from pathlib import Path

from mineru_parser.engines.state import (
    BatchStateManager,
    JobStatus,
    get_state_file,
)


def test_state_file_path(tmp_path: Path) -> None:
    sf = get_state_file(tmp_path / "in", tmp_path / "out")
    assert sf.name == ".mineru_batch_state.db"
    assert sf.parent == tmp_path / "out"


def test_create_and_get_job(tmp_path: Path) -> None:
    with BatchStateManager(tmp_path / "state.db") as state:
        state.create_job("/x/a.pdf")
        job = state.get_job("/x/a.pdf")
        assert job is not None
        assert job.status is JobStatus.PENDING
        assert job.retry_count == 0


def test_update_job_status(tmp_path: Path) -> None:
    with BatchStateManager(tmp_path / "state.db") as state:
        state.create_job("/x/a.pdf")
        state.update_job("/x/a.pdf", JobStatus.COMPLETED)
        assert state.get_job("/x/a.pdf").status is JobStatus.COMPLETED

        state.create_job("/x/b.pdf")
        state.update_job("/x/b.pdf", JobStatus.RUNNING)
        state.update_job("/x/b.pdf", JobStatus.FAILED, "boom")
        job_b = state.get_job("/x/b.pdf")
        assert job_b.status is JobStatus.FAILED
        assert job_b.retry_count == 1
        assert job_b.error_message == "boom"


def test_reclaim_stale_running(tmp_path: Path) -> None:
    """RUNNING 且 updated_at 早于阈值 -> 回收为 FAILED（retry_count+1）；新鲜的保留。"""
    from datetime import datetime, timedelta

    with BatchStateManager(tmp_path / "state.db") as state:
        # 陈旧 RUNNING
        state.create_job("/x/stale.pdf")
        stale_ts = (datetime.now() - timedelta(hours=12)).isoformat()
        state.update_job("/x/stale.pdf", JobStatus.RUNNING)
        with state._get_connection() as conn:
            conn.execute(
                "UPDATE batch_jobs SET updated_at = ? WHERE file_path = ?",
                (stale_ts, "/x/stale.pdf"),
            )
            conn.commit()
        # 新鲜 RUNNING
        state.create_job("/x/fresh.pdf")
        state.update_job("/x/fresh.pdf", JobStatus.RUNNING)

        n = state.reclaim_stale_running(max_age_hours=6.0)
        assert n == 1
        stale_job = state.get_job("/x/stale.pdf")
        assert stale_job.status is JobStatus.FAILED
        assert stale_job.retry_count == 1
        assert "回收" in (stale_job.error_message or "")
        # 回收后的 FAILED 可被 --resume 重新认领
        assert state.try_start_job("/x/stale.pdf", resume=True) is True
        # 新鲜 RUNNING 未被回收，仍被跳过
        assert state.get_job("/x/fresh.pdf").status is JobStatus.RUNNING
        assert state.try_start_job("/x/fresh.pdf", resume=True) is False


def test_reclaim_disabled_when_non_positive(tmp_path: Path) -> None:
    with BatchStateManager(tmp_path / "state.db") as state:
        state.create_job("/x/a.pdf")
        state.update_job("/x/a.pdf", JobStatus.RUNNING)
        assert state.reclaim_stale_running(max_age_hours=0) == 0
        assert state.get_job("/x/a.pdf").status is JobStatus.RUNNING


def test_try_start_job_atomic_claim(tmp_path: Path) -> None:
    with BatchStateManager(tmp_path / "state.db") as state:
        state.create_job("/x/a.pdf")
        # 首次认领成功
        assert state.try_start_job("/x/a.pdf", resume=True) is True
        # 已 RUNNING，再次认领失败（避免重复处理）
        assert state.try_start_job("/x/a.pdf", resume=True) is False


def test_summary_and_reset_failed(tmp_path: Path) -> None:
    with BatchStateManager(tmp_path / "state.db") as state:
        for f in ("/x/a.pdf", "/x/b.pdf", "/x/c.pdf"):
            state.create_job(f)
        state.update_job("/x/a.pdf", JobStatus.COMPLETED)
        state.update_job("/x/b.pdf", JobStatus.FAILED, "err")
        summary = state.get_summary()
        assert summary[JobStatus.COMPLETED.value] == 1
        assert summary[JobStatus.FAILED.value] == 1
        assert summary[JobStatus.PENDING.value] == 1

        reset = state.reset_failed()
        assert reset == 1
        assert state.get_job("/x/b.pdf").status is JobStatus.PENDING


# ==================== P1-9：损坏状态库恢复与非法状态 ====================


def test_corrupt_state_db_quarantined_and_rebuilt(tmp_path: Path) -> None:
    """损坏的 SQLite 文件：构造器不崩，坏文件隔离为 .bak，重建后可正常使用。"""
    state_file = tmp_path / "state.db"
    state_file.write_bytes(b"this is definitely not a sqlite database" * 10)

    with BatchStateManager(state_file) as state:
        # .bak 隔离文件存在且保留原坏内容
        bak = tmp_path / "state.db.bak"
        assert bak.exists()
        assert b"this is definitely not a sqlite database" in bak.read_bytes()
        # 重建后的库可正常读写
        state.create_job("/x/rebuilt.pdf")
        job = state.get_job("/x/rebuilt.pdf")
        assert job is not None
        assert job.status is JobStatus.PENDING


def test_corrupt_state_db_unknown_status_treated_as_pending(tmp_path: Path) -> None:
    """库中存在非法状态字符串：get_job 不抛 ValueError，按 pending 处理。"""
    import sqlite3

    state_file = tmp_path / "state.db"
    with BatchStateManager(state_file) as state:
        state.create_job("/x/weird.pdf")
        with state._get_connection() as conn:
            conn.execute(
                "UPDATE batch_jobs SET status = 'weird_status' WHERE file_path = ?",
                ("/x/weird.pdf",),
            )
            conn.commit()

    # 直接用 sqlite3 检查确实写入了非法值
    with sqlite3.connect(str(state_file)) as conn:
        row = conn.execute(
            "SELECT status FROM batch_jobs WHERE file_path = '/x/weird.pdf'"
        ).fetchone()
    assert row[0] == "weird_status"

    # 重新打开：非法状态不再裸崩
    with BatchStateManager(state_file) as state:
        job = state.get_job("/x/weird.pdf")
        assert job is not None
        assert job.status is JobStatus.PENDING


def test_summary_tolerates_unknown_status(tmp_path: Path) -> None:
    """状态库里有未知状态（手改/旧版本）时，汇总不应 KeyError。"""
    with BatchStateManager(tmp_path / "state.db") as state:
        state.create_job("/x/a.pdf")
        conn = state._get_connection()
        conn.execute(
            "UPDATE batch_jobs SET status = 'weird' WHERE file_path = ?", ("/x/a.pdf",)
        )
        conn.commit()
        summary = state.get_summary()
        assert summary["weird"] == 1


def test_try_start_job_atomic_across_instances(tmp_path: Path) -> None:
    """两个实例（模拟两个进程）同时认领同一任务：只能有一个成功。"""
    import threading

    db = tmp_path / "state.db"
    mgr_a = BatchStateManager(db)
    mgr_b = BatchStateManager(db)
    mgr_a.create_job("/x/race.pdf")

    results: dict[str, bool] = {}
    barrier = threading.Barrier(2)

    def claim(name: str, mgr: BatchStateManager) -> None:
        barrier.wait()
        results[name] = mgr.try_start_job("/x/race.pdf", resume=False)

    threads = [
        threading.Thread(target=claim, args=("a", mgr_a)),
        threading.Thread(target=claim, args=("b", mgr_b)),
    ]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(results.values()) == [False, True]


def test_force_can_reclaim_running(tmp_path: Path) -> None:
    """-f 强制模式允许覆盖新鲜的 RUNNING；非强制则跳过。"""
    with BatchStateManager(tmp_path / "state.db") as state:
        state.create_job("/x/a.pdf")
        state.update_job("/x/a.pdf", JobStatus.RUNNING)
        assert state.try_start_job("/x/a.pdf", resume=False, force=False) is False
        assert state.try_start_job("/x/a.pdf", resume=False, force=True) is True
