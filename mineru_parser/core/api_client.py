"""MinerU API 传输层：申请上传链接、上传、轮询、下载。

这些函数仅负责与 MinerU HTTP 接口交互，不含分片/合并/缓存等编排逻辑。
所有 HTTP 调用复用线程本地的 ``requests.Session``（见 :mod:`mineru_parser.core.http`）。
"""

from __future__ import annotations

import random
import time
from pathlib import Path

import requests
from loguru import logger

from mineru_parser.core.http import get_session
from mineru_parser.errors import ParseError

# 同一业务错误码连续出现的容忍次数：超过即判定为持续性错误，快速失败而非烧满 max_wait
_POLL_SAME_CODE_LIMIT = 3
# 轮询瞬态错误的退避上限（秒）：指数退避但封顶，避免静默空转过久
_POLL_BACKOFF_CAP_S = 60


def _transient_backoff(poll_interval: int | float, failures: int) -> float:
    """轮询瞬态错误后的等待时长：``poll_interval`` 起步的指数退避，封顶 60s。

    封顶不低于正常轮询间隔：``poll_interval`` 配置得比上限还大时，
    退避不应反而比正常轮询更频繁。
    """
    cap = max(_POLL_BACKOFF_CAP_S, float(poll_interval))
    return min(float(poll_interval) * (2 ** min(max(failures, 1) - 1, 6)), cap)


def get_headers(token: str) -> dict[str, str]:
    """构造 MinerU API 请求头。"""
    return {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {token}",
    }


def apply_upload_urls(
    token: str,
    base_url: str,
    file_name: str,
    model_version: str,
    timeout: int,
    session: requests.Session | None = None,
) -> dict | None:
    """申请文件上传链接。

    返回 ``{"batch_id": "...", "file_urls": [...], "upload_headers": [...]}``
    或 ``None``。``upload_headers`` 为每个文件对应的 OSS 签名请求头，上传时必须原样携带。
    """
    url = f"{base_url}/file-urls/batch"
    data = {"files": [{"name": file_name}], "model_version": model_version}
    _session = session or get_session()
    try:
        resp = _session.post(
            url, headers=get_headers(token), json=data, timeout=timeout
        )
        if resp.status_code != 200:
            logger.error(f"申请上传链接失败: HTTP {resp.status_code}")
            return None
        try:
            body = resp.json()
        except ValueError as e:
            logger.error(f"申请上传链接响应非 JSON: {e}")
            return None
        if not isinstance(body, dict):
            logger.error("申请上传链接响应格式异常（非对象）")
            return None
        if body.get("code") != 0:
            logger.error(
                f"申请上传链接失败: code={body.get('code')}, msg={body.get('msg')}"
            )
            return None
        data_obj = body.get("data")
        if not isinstance(data_obj, dict):
            logger.error("响应中缺少 data 对象")
            return None
        file_urls = data_obj.get("file_urls") or data_obj.get("files")
        batch_id = data_obj.get("batch_id")
        if (
            not batch_id
            or not isinstance(file_urls, list)
            or not file_urls
            or not all(isinstance(u, str) for u in file_urls)
        ):
            logger.error("响应中缺少 batch_id 或合法的 file_urls")
            return None
        raw_headers = data_obj.get("headers")
        upload_headers = (
            [h for h in raw_headers if isinstance(h, dict)]
            if isinstance(raw_headers, list)
            else []
        )
        return {
            "batch_id": batch_id,
            "file_urls": file_urls,
            "upload_headers": upload_headers,
        }
    except requests.RequestException as e:
        logger.error(f"申请上传链接异常: {e}")
        return None


def upload_file_to_url(
    pdf_path: Path,
    upload_url: str,
    timeout: int,
    session: requests.Session | None = None,
    upload_headers: dict[str, str] | None = None,
) -> bool:
    """将本地 PDF 用 PUT 上传到 ``upload_url``。

    :param upload_headers: OSS 签名请求头，必须与 ``upload_url`` 一一对应，
        否则 OSS 会返回 403 SignatureDoesNotMatch。
    """
    if not pdf_path.exists():
        logger.error(f"文件不存在: {pdf_path}")
        return False
    _session = session or get_session()
    try:
        with open(pdf_path, "rb") as f:
            resp = _session.put(
                upload_url,
                data=f,
                headers=upload_headers or {},
                timeout=timeout,
            )
        if resp.status_code != 200:
            logger.error(f"上传失败: HTTP {resp.status_code}")
            return False
        return True
    except requests.RequestException as e:
        logger.error(f"上传异常: {e}")
        return False


def poll_batch_result(
    token: str,
    base_url: str,
    batch_id: str,
    poll_interval: int,
    max_wait: int,
    timeout: int,
    session: requests.Session | None = None,
    progress_callback=None,
) -> dict:
    """轮询批量任务结果，直到 ``state=done``。

    失败或超时抛出 :class:`ParseError`（携带服务端 ``err_msg``），成功返回结果 dict。

    快速失败策略（避免对注定失败的任务静默烧满 ``max_wait``）：
    - HTTP 401/403：Token 无效或无权限，立即失败；
    - 同一业务错误码连续出现 :data:`_POLL_SAME_CODE_LIMIT` 次：判定为持续性错误，失败；
    - 其余瞬态错误（非 200、非 JSON、网络异常）：按 :func:`_transient_backoff` 指数退避重试。
    """
    url = f"{base_url}/extract-results/batch/{batch_id}"
    _session = session or get_session()
    start = time.time()
    deadline = start + max_wait

    def _pause(seconds: float) -> None:
        """等待，但不越过 max_wait 截止时间（避免退避/长间隔显著突破超时）。"""
        time.sleep(max(0.0, min(seconds, deadline - time.time())))

    last_state = ""
    transient_failures = 0
    last_err_code = None
    same_code_count = 0
    while time.time() - start < max_wait:
        try:
            resp = _session.get(url, headers=get_headers(token), timeout=timeout)
        except requests.RequestException as e:
            transient_failures += 1
            logger.warning(f"轮询异常: {e}")
            _pause(_transient_backoff(poll_interval, transient_failures))
            continue
        if resp.status_code in (401, 403):
            logger.error(f"鉴权失败: HTTP {resp.status_code}")
            raise ParseError(
                f"鉴权失败（HTTP {resp.status_code}）：Token 无效或无权限，请检查 api.token"
            )
        if resp.status_code != 200:
            transient_failures += 1
            _pause(_transient_backoff(poll_interval, transient_failures))
            continue
        try:
            body = resp.json()
        except ValueError as e:
            transient_failures += 1
            logger.warning(f"轮询响应非 JSON: {e}")
            _pause(_transient_backoff(poll_interval, transient_failures))
            continue
        if not isinstance(body, dict):
            transient_failures += 1
            logger.warning("轮询响应格式异常（非对象）")
            _pause(_transient_backoff(poll_interval, transient_failures))
            continue
        if body.get("code") != 0:
            code = body.get("code")
            if code == last_err_code:
                same_code_count += 1
            else:
                last_err_code, same_code_count = code, 1
            if same_code_count >= _POLL_SAME_CODE_LIMIT:
                logger.error(
                    f"轮询持续返回业务错误 code={code}, msg={body.get('msg')}"
                    f"（连续 {same_code_count} 次）"
                )
                raise ParseError(
                    f"轮询持续返回业务错误 code={code}, msg={body.get('msg')}"
                    f"（连续 {same_code_count} 次）"
                )
            transient_failures += 1
            _pause(_transient_backoff(poll_interval, transient_failures))
            continue
        data_obj = body.get("data")
        extract = data_obj.get("extract_result") if isinstance(data_obj, dict) else None
        if not isinstance(extract, list) or not extract:
            transient_failures += 1
            _pause(_transient_backoff(poll_interval, transient_failures))
            continue
        first = extract[0]
        if not isinstance(first, dict):
            transient_failures += 1
            logger.warning("轮询响应 extract_result 条目格式异常")
            _pause(_transient_backoff(poll_interval, transient_failures))
            continue
        transient_failures = 0  # 健康响应：重置退避
        last_err_code = None  # 也重置「同一错误码连续计数」
        same_code_count = 0
        state = first.get("state", "")
        last_state = state
        if state == "done":
            zip_url = first.get("full_zip_url")
            if zip_url:
                return first
            logger.error("state=done 但无 full_zip_url")
            raise ParseError("state=done 但返回结果缺少 full_zip_url")
        if state == "failed":
            err_msg = first.get("err_msg") or "未知原因"
            logger.error(f"解析失败: {err_msg}")
            raise ParseError(f"解析失败: {err_msg}")
        progress = first.get("extract_progress", {})
        poll_info: dict = {"state": state, "elapsed": time.time() - start}
        if progress:
            extracted = progress.get("extracted_pages")
            total = progress.get("total_pages")
            poll_info["extracted_pages"] = extracted
            poll_info["total_pages"] = total
            logger.debug(f"状态: {state}, {extracted or '?'}/{total or '?'}")
        if progress_callback is not None:
            progress_callback("poll", poll_info)
        _pause(poll_interval)
    logger.error("轮询超时")
    raise ParseError(f"解析超时（等待 {max_wait}s，最后状态: {last_state or '未知'}）")


def download_zip(
    zip_url: str,
    token: str,
    timeout: int,
    max_retries: int,
    retry_wait_cap: int,
    session: requests.Session | None = None,
    allow_insecure_fallback: bool = False,
) -> bytes | None:
    """下载 zip 内容，支持重试。

    SSL 行为：默认仅使用 ``verify=True``。仅当 ``allow_insecure_fallback=True`` 时，
    才在**最后一次尝试**中，于 ``verify=True`` 的所有 header 变体失败后降级尝试
    ``verify=False``（避免同一轮重试内瞬时失败即接受未校验响应）。
    不再全局关闭 urllib3 警告——降级时会显式 ``logger.warning``。
    """
    _session = session or get_session()
    header_variants = [
        get_headers(token),
        {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"},
    ]
    last_error: Exception | None = None
    last_status: int | None = None
    attempts = max(1, max_retries)  # 配置 0 次重试也应至少尝试一次

    for attempt in range(attempts):
        if attempt > 0:
            # 指数退避 + 随机抖动（抖动计入上限，等待不超过 cap），避免惊群
            wait = min(retry_wait_cap, 2**attempt + random.uniform(0, 1))
            logger.info(f"下载重试 {attempt + 1}/{attempts}，{wait:.1f}s 后重试...")
            time.sleep(wait)

        # 不安全降级仅允许在最终一次尝试生效
        final_attempt = attempt == attempts - 1
        verify_options = (
            [True, False] if (allow_insecure_fallback and final_attempt) else [True]
        )

        for verify_ssl in verify_options:
            for headers in header_variants:
                try:
                    resp = _session.get(
                        zip_url, headers=headers, timeout=timeout, verify=verify_ssl
                    )
                    last_status = resp.status_code
                    if resp.status_code in (401, 403):
                        logger.error(
                            f"下载结果鉴权失败: HTTP {resp.status_code}"
                            "（签名链接可能已过期），不再重试"
                        )
                        return None
                    if resp.status_code == 200:
                        if not verify_ssl:
                            logger.warning(
                                "已通过关闭 SSL 校验完成下载（仅最终尝试降级）"
                            )
                        return resp.content
                except requests.RequestException as e:
                    # 覆盖 SSLError/ConnectionError/ReadTimeout/RetryError 等，
                    # 维持「失败返回 None」的契约，不让网络异常裸抛
                    last_error = e
    if last_error is not None:
        detail = str(last_error)
    elif last_status is not None:
        detail = f"HTTP {last_status}"
    else:
        detail = "未知原因"
    logger.error(f"下载 zip 失败（已尝试 {attempts} 次）: {detail}")
    return None
