"""状态管理模块：用于批量处理的断点续传和任务追踪。

使用 SQLite 存储任务状态，支持：
- 任务状态追踪（pending/running/completed/failed）
- 断点续传（跳过已完成的任务）
- 失败重试计数
- 处理历史记录
"""

from __future__ import annotations

import sqlite3
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path

from loguru import logger


class JobStatus(str, Enum):
    """任务状态枚举。"""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass
class JobRecord:
    """任务记录数据类。"""

    file_path: str
    status: JobStatus
    retry_count: int
    created_at: str
    updated_at: str
    error_message: str | None = None


class BatchStateManager:
    """批量处理状态管理器。

    使用线程本地存储确保线程安全。
    每个批次有一个独立的 state 文件。
    """

    def __init__(self, state_file: Path):
        """
        初始化状态管理器。

        状态库损坏（进程中断导致的截断/非法页面等）时不让整个批次裸崩：
        将坏文件隔离为 ``.bak`` 后就地重建，代价只是丢一次断点信息。

        :param state_file: SQLite 状态文件路径
        """
        self.state_file = state_file
        self._local = threading.local()
        self._transition_lock = threading.Lock()
        try:
            self._ensure_db()
        except sqlite3.OperationalError as e:
            # 锁冲突（database is locked / busy）不是损坏：绝不能把健康库改名隔离
            msg = str(e).lower()
            if "locked" in msg or "busy" in msg:
                logger.error(
                    f"状态库被其他进程占用，请稍后重试: {self.state_file} ({e})"
                )
                raise
            self._close_local_connection()
            self._quarantine_corrupt_db(e)
        except sqlite3.DatabaseError as e:
            self._close_local_connection()
            self._quarantine_corrupt_db(e)

    def _close_local_connection(self) -> None:
        """关闭并丢弃当前线程可能已建立的（坏）连接。"""
        if hasattr(self._local, "connection"):
            try:
                self._local.connection.close()
            except sqlite3.Error:
                pass
            delattr(self._local, "connection")

    def _quarantine_corrupt_db(self, exc: sqlite3.DatabaseError) -> None:
        """将损坏的状态库（含 WAL/SHM 附属文件）改名隔离为 ``.bak`` 并重建。"""
        logger.warning(f"状态库损坏，将隔离为 .bak 并重建: {self.state_file} ({exc})")
        for suffix in ("", "-wal", "-shm"):
            src = Path(str(self.state_file) + suffix)
            if not src.exists():
                continue
            bak = Path(str(src) + ".bak")
            try:
                bak.unlink(missing_ok=True)
                src.replace(bak)
            except OSError as move_err:
                logger.error(f"隔离损坏状态库失败: {src} ({move_err})")
                raise
        self._ensure_db()

    def _parse_status(self, raw: str) -> JobStatus:
        """解析状态字符串；未知值（手改/旧版本残留）按 PENDING 处理而非抛 ValueError。"""
        try:
            return JobStatus(raw)
        except ValueError:
            logger.warning(
                f"状态库中存在未知状态 {raw!r}，按 pending 处理: {self.state_file}"
            )
            return JobStatus.PENDING

    def _get_connection(self) -> sqlite3.Connection:
        """获取线程本地的数据库连接。"""
        if not hasattr(self._local, "connection"):
            # timeout/busy_timeout：批量并发多线程写状态时等待锁而不是立刻抛
            # "database is locked"（默认仅 5s，长任务下偶发中断整个批次）。
            self._local.connection = sqlite3.connect(str(self.state_file), timeout=30)
            self._local.connection.row_factory = sqlite3.Row
            # 启用 WAL 模式以提升并发写入性能
            self._local.connection.execute("PRAGMA journal_mode=WAL")
            self._local.connection.execute("PRAGMA busy_timeout=30000")
        return self._local.connection

    def _ensure_db(self) -> None:
        """确保数据库表结构存在。"""
        with self._get_connection() as conn:
            conn.execute("""
                CREATE TABLE IF NOT EXISTS batch_jobs (
                    file_path TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    retry_count INTEGER DEFAULT 0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    error_message TEXT
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_status ON batch_jobs(status)
            """)
            conn.commit()

    def get_job(self, file_path: str) -> JobRecord | None:
        """
        获取任务记录。

        :param file_path: 文件路径
        :return: 任务记录或 None
        """
        with self._get_connection() as conn:
            cursor = conn.execute(
                "SELECT * FROM batch_jobs WHERE file_path = ?", (file_path,)
            )
            row = cursor.fetchone()
            if row:
                return JobRecord(
                    file_path=row["file_path"],
                    status=self._parse_status(row["status"]),
                    retry_count=row["retry_count"],
                    created_at=row["created_at"],
                    updated_at=row["updated_at"],
                    error_message=row["error_message"],
                )
            return None

    def create_job(self, file_path: str) -> None:
        """
        创建新任务记录。

        :param file_path: 文件路径
        """
        now = datetime.now().isoformat()
        with self._get_connection() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO batch_jobs
                (file_path, status, retry_count, created_at, updated_at)
                VALUES (?, ?, 0, ?, ?)
                """,
                (file_path, JobStatus.PENDING.value, now, now),
            )
            conn.commit()

    def update_job(
        self,
        file_path: str,
        status: JobStatus,
        error_message: str | None = None,
    ) -> None:
        """
        更新任务状态。

        :param file_path: 文件路径
        :param status: 新状态
        :param error_message: 错误信息（可选）
        """
        now = datetime.now().isoformat()
        with self._get_connection() as conn:
            if status == JobStatus.FAILED:
                conn.execute(
                    """
                    UPDATE batch_jobs
                    SET status = ?, updated_at = ?, retry_count = retry_count + 1,
                        error_message = ?
                    WHERE file_path = ?
                    """,
                    (status.value, now, error_message, file_path),
                )
            else:
                conn.execute(
                    """
                    UPDATE batch_jobs
                    SET status = ?, updated_at = ?, error_message = ?
                    WHERE file_path = ?
                    """,
                    (status.value, now, error_message, file_path),
                )
            conn.commit()

    def reclaim_stale_running(self, max_age_hours: float) -> int:
        """
        将 RUNNING 且长时间未更新的任务标记为 FAILED（进程崩溃遗留）。

        :param max_age_hours: RUNNING 状态的最大容忍时长（小时）；
            ``<= 0`` 时禁用回收并返回 0。
        :return: 回收（重置）的任务数量
        """
        if max_age_hours <= 0:
            return 0
        cutoff = datetime.now() - timedelta(hours=max_age_hours)
        reclaimed = 0
        with self._get_connection() as conn:
            rows = conn.execute(
                "SELECT file_path, updated_at FROM batch_jobs WHERE status = ?",
                (JobStatus.RUNNING.value,),
            ).fetchall()
            for row in rows:
                try:
                    updated = datetime.fromisoformat(row["updated_at"])
                except (TypeError, ValueError):
                    updated = None
                if updated is None or updated < cutoff:
                    # FAILED 分支会 retry_count+1，符合「可重试的中断」语义
                    conn.execute(
                        """
                        UPDATE batch_jobs
                        SET status = ?, updated_at = ?,
                            retry_count = retry_count + 1, error_message = ?
                        WHERE file_path = ?
                        """,
                        (
                            JobStatus.FAILED.value,
                            datetime.now().isoformat(),
                            "进程中断（自动回收）",
                            row["file_path"],
                        ),
                    )
                    reclaimed += 1
            conn.commit()
        return reclaimed

    def try_start_job(
        self, file_path: str, resume: bool = True, force: bool = False
    ) -> bool:
        """
        原子化地检查任务是否应被处理并将其标记为 RUNNING。

        用 ``BEGIN IMMEDIATE`` 事务 + 条件读写，跨线程**和跨进程**都不会双重认领
        （实例内另有 ``_transition_lock`` 串行化）。

        :param file_path: 文件路径
        :param resume: 是否启用断点续传模式
        :param force: 强制模式：连 RUNNING 也允许重新认领（用户显式 -f）
        :return: 是否成功认领该任务
        """
        with self._transition_lock:
            conn = self._get_connection()
            conn.execute("BEGIN IMMEDIATE")
            try:
                row = conn.execute(
                    "SELECT status, retry_count FROM batch_jobs WHERE file_path = ?",
                    (file_path,),
                ).fetchone()
                now = datetime.now().isoformat()
                claim = False
                if row is None:
                    conn.execute(
                        """
                        INSERT INTO batch_jobs
                        (file_path, status, retry_count, created_at, updated_at)
                        VALUES (?, ?, 0, ?, ?)
                        """,
                        (file_path, JobStatus.RUNNING.value, now, now),
                    )
                    claim = True
                else:
                    status = self._parse_status(row["status"])
                    if not resume:
                        # 非续传模式：允许重新处理；RUNNING 仅 -f 可覆盖
                        claim = force or status != JobStatus.RUNNING
                    elif status in (JobStatus.COMPLETED, JobStatus.RUNNING):
                        claim = False
                    elif status == JobStatus.FAILED and row["retry_count"] >= 3:
                        # 失败的任务最多重试 3 次
                        claim = False
                    else:
                        # PENDING 或可重试的 FAILED：认领
                        claim = True
                    if claim:
                        conn.execute(
                            "UPDATE batch_jobs SET status = ?, updated_at = ? "
                            "WHERE file_path = ?",
                            (JobStatus.RUNNING.value, now, file_path),
                        )
                conn.commit()
                return claim
            except Exception:
                conn.rollback()
                raise

    def get_summary(self) -> dict:
        """
        获取批次摘要统计。

        :return: 状态统计字典
        """
        with self._get_connection() as conn:
            cursor = conn.execute("""
                SELECT status, COUNT(*) as count
                FROM batch_jobs
                GROUP BY status
            """)
            summary = {status.value: 0 for status in JobStatus}
            for row in cursor.fetchall():
                # 未知状态（手改/旧版本残留）也计数展示，不能让汇总表 KeyError
                status = row["status"]
                summary[status] = summary.get(status, 0) + row["count"]
            return summary

    def reset_failed(self) -> int:
        """
        重置失败任务为待处理状态。

        :return: 重置的任务数量
        """
        now = datetime.now().isoformat()
        with self._get_connection() as conn:
            cursor = conn.execute(
                """
                UPDATE batch_jobs
                SET status = ?, updated_at = ?, retry_count = 0, error_message = NULL
                WHERE status = ?
                """,
                (JobStatus.PENDING.value, now, JobStatus.FAILED.value),
            )
            conn.commit()
            return cursor.rowcount

    def close(self) -> None:
        """关闭数据库连接。"""
        if hasattr(self._local, "connection"):
            self._local.connection.close()
            delattr(self._local, "connection")

    def __enter__(self):
        """上下文管理器入口。"""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """上下文管理器出口。"""
        self.close()
        return False


def get_state_file(input_dir: Path, output_dir: Path) -> Path:
    """
    获取状态文件路径。

    状态文件保存在输出目录，命名为 .mineru_batch_state.db

    :param input_dir: 输入目录
    :param output_dir: 输出目录
    :return: 状态文件路径
    """
    return output_dir / ".mineru_batch_state.db"
