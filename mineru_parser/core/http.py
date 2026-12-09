"""HTTP 连接池：线程本地的 ``requests.Session``，复用连接、内置重试退避。"""

from __future__ import annotations

import atexit
import threading

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

# 线程本地存储：每个线程一个 Session，保证线程安全
_thread_local = threading.local()

# 全部已创建 session 的注册表：用于工作线程池收尾时统一回收（线程本地引用
# 随线程消失后被 GC，但短命线程频繁创建时连接不能及时关闭）
_all_sessions: set[requests.Session] = set()
_sessions_lock = threading.Lock()


def get_session(
    pool_connections: int = 10,
    pool_maxsize: int = 20,
    max_retries: int = 3,
) -> requests.Session:
    """获取带连接池的 ``requests.Session``（线程本地、懒加载）。

    :param pool_connections: 保持的连接数
    :param pool_maxsize: 连接池最大大小
    :param max_retries: 重试次数（指数退避 + 抖动，针对 429/5xx）
    """
    if not hasattr(_thread_local, "session"):
        session = requests.Session()
        retry_strategy = Retry(
            total=max_retries,
            backoff_factor=1,
            status_forcelist=[429, 500, 502, 503, 504],
            # 默认只重试幂等方法；本客户端的所有请求（申请链接 POST、上传 PUT、
            # 轮询/下载 GET）都可安全重试，故放开方法限制。
            allowed_methods=None,
        )
        adapter = HTTPAdapter(
            pool_connections=pool_connections,
            pool_maxsize=pool_maxsize,
            max_retries=retry_strategy,
        )
        session.mount("http://", adapter)
        session.mount("https://", adapter)
        _thread_local.session = session
        with _sessions_lock:
            _all_sessions.add(session)
    return _thread_local.session


def close_session() -> None:
    """关闭当前线程的 session。"""
    if hasattr(_thread_local, "session"):
        session = _thread_local.session
        delattr(_thread_local, "session")
        with _sessions_lock:
            _all_sessions.discard(session)
        session.close()


def close_all_sessions(*, exclude_current: bool = False) -> int:
    """关闭所有已注册的 session，返回关闭数量。

    **仅用于进程退出**（``atexit``）：它会跨线程关闭 session，正在运行的线程
    若仍持有自己的 thread-local 引用会拿到已关闭对象。运行期收尾请在每个线程内
    调用 :func:`close_session`。

    :param exclude_current: 为 True 时保留当前线程的 session（其余线程的全部关闭）
    """
    current = getattr(_thread_local, "session", None)
    with _sessions_lock:
        sessions = list(_all_sessions)
        _all_sessions.clear()
    closed = 0
    for s in sessions:
        if exclude_current and s is current:
            continue
        s.close()
        closed += 1
    if exclude_current and current is not None:
        with _sessions_lock:
            _all_sessions.add(current)
    return closed


# 进程退出时回收全部 session（含已退出的工作线程遗留的），避免连接泄漏告警
atexit.register(close_all_sessions)
