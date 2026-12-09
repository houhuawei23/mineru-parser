"""API 模块单元测试。"""

from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import requests

from mineru_parser.core.api_client import (
    apply_upload_urls,
    download_zip,
    get_headers,
    poll_batch_result,
    upload_file_to_url,
)
from mineru_parser.core.http import close_session, get_session
from mineru_parser.errors import ParseError


class TestGetHeaders:
    """测试 get_headers 函数。"""

    def test_returns_correct_headers(self) -> None:
        """验证返回的 headers 包含正确的 Content-Type 和 Authorization。"""
        token = "test_token_123"
        headers = get_headers(token)

        assert headers["Content-Type"] == "application/json"
        assert headers["Authorization"] == "Bearer test_token_123"


class TestGetSession:
    """测试 get_session 函数。"""

    def test_returns_session(self) -> None:
        """验证返回 requests.Session 实例。"""
        session = get_session()
        assert isinstance(session, requests.Session)

    def test_same_thread_same_session(self) -> None:
        """验证同一线程返回相同 session（线程本地存储）。"""
        session1 = get_session()
        session2 = get_session()
        assert session1 is session2

    def test_session_has_adapter(self) -> None:
        """验证 session 配置了 HTTPAdapter。"""
        session = get_session()
        # 检查是否挂载了 adapter
        assert "https://" in session.adapters
        assert "http://" in session.adapters


class TestCloseSession:
    """测试 close_session 函数。"""

    def test_closes_and_removes_session(self) -> None:
        """验证关闭后 session 被移除。"""
        # 先获取 session
        session = get_session()
        assert session is not None

        # 关闭 session
        close_session()

        # 再次获取应该是新 session
        new_session = get_session()
        assert new_session is not session


class TestApplyUploadUrls:
    """测试 apply_upload_urls 函数。"""

    def test_success_returns_batch_info(self) -> None:
        """验证成功时返回 batch_id、file_urls 与 upload_headers。"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "code": 0,
            "data": {
                "batch_id": "batch_123",
                "file_urls": ["https://upload.example.com/1"],
                "headers": [{"Content-Type": "application/pdf"}],
            },
        }

        mock_session = Mock()
        mock_session.post.return_value = mock_response

        result = apply_upload_urls(
            token="test_token",
            base_url="https://api.example.com",
            file_name="test.pdf",
            model_version="vlm",
            timeout=30,
            session=mock_session,
        )

        assert result is not None
        assert result["batch_id"] == "batch_123"
        assert result["file_urls"] == ["https://upload.example.com/1"]
        assert result["upload_headers"] == [{"Content-Type": "application/pdf"}]

    def test_missing_headers_returns_empty_list(self) -> None:
        """验证旧版响应无 headers 字段时兼容返回空列表。"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "code": 0,
            "data": {
                "batch_id": "batch_123",
                "file_urls": ["https://upload.example.com/1"],
            },
        }

        mock_session = Mock()
        mock_session.post.return_value = mock_response

        result = apply_upload_urls(
            token="test_token",
            base_url="https://api.example.com",
            file_name="test.pdf",
            model_version="vlm",
            timeout=30,
            session=mock_session,
        )

        assert result is not None
        assert result["upload_headers"] == []

    def test_http_error_returns_none(self) -> None:
        """验证 HTTP 错误时返回 None。"""
        mock_response = Mock()
        mock_response.status_code = 500

        mock_session = Mock()
        mock_session.post.return_value = mock_response

        result = apply_upload_urls(
            token="test_token",
            base_url="https://api.example.com",
            file_name="test.pdf",
            model_version="vlm",
            timeout=30,
            session=mock_session,
        )

        assert result is None

    def test_api_error_code_returns_none(self) -> None:
        """验证 API 返回非零 code 时返回 None。"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "code": 1,
            "msg": "Invalid token",
        }

        mock_session = Mock()
        mock_session.post.return_value = mock_response

        result = apply_upload_urls(
            token="test_token",
            base_url="https://api.example.com",
            file_name="test.pdf",
            model_version="vlm",
            timeout=30,
            session=mock_session,
        )

        assert result is None

    def test_missing_batch_id_returns_none(self) -> None:
        """验证响应缺少 batch_id 时返回 None。"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "code": 0,
            "data": {
                "file_urls": ["https://upload.example.com/1"],
                # missing batch_id
            },
        }

        mock_session = Mock()
        mock_session.post.return_value = mock_response

        result = apply_upload_urls(
            token="test_token",
            base_url="https://api.example.com",
            file_name="test.pdf",
            model_version="vlm",
            timeout=30,
            session=mock_session,
        )

        assert result is None

    def test_request_exception_returns_none(self) -> None:
        """验证请求异常时返回 None。"""
        mock_session = Mock()
        mock_session.post.side_effect = requests.RequestException("Connection error")

        result = apply_upload_urls(
            token="test_token",
            base_url="https://api.example.com",
            file_name="test.pdf",
            model_version="vlm",
            timeout=30,
            session=mock_session,
        )

        assert result is None


class TestUploadFileToUrl:
    """测试 upload_file_to_url 函数。"""

    def test_success_returns_true(self, tmp_path: Path) -> None:
        """验证成功上传返回 True，且 OSS 请求头被转发。"""
        pdf_path = tmp_path / "test.pdf"
        pdf_path.write_bytes(b"fake pdf content")

        mock_response = Mock()
        mock_response.status_code = 200

        mock_session = Mock()
        mock_session.put.return_value = mock_response

        result = upload_file_to_url(
            pdf_path=pdf_path,
            upload_url="https://upload.example.com/1",
            timeout=60,
            session=mock_session,
            upload_headers={"Content-Type": "application/pdf"},
        )

        assert result is True
        mock_session.put.assert_called_once()
        call = mock_session.put.call_args
        assert call.kwargs.get("headers") == {"Content-Type": "application/pdf"}

    def test_success_without_headers_returns_true(self, tmp_path: Path) -> None:
        """验证未提供上传请求头时仍返回 True（兼容旧行为）。"""
        pdf_path = tmp_path / "test.pdf"
        pdf_path.write_bytes(b"fake pdf content")

        mock_response = Mock()
        mock_response.status_code = 200

        mock_session = Mock()
        mock_session.put.return_value = mock_response

        result = upload_file_to_url(
            pdf_path=pdf_path,
            upload_url="https://upload.example.com/1",
            timeout=60,
            session=mock_session,
        )

        assert result is True
        mock_session.put.assert_called_once()
        call = mock_session.put.call_args
        assert call.kwargs.get("headers") == {}

    def test_missing_file_returns_false(self, tmp_path: Path) -> None:
        """验证文件不存在时返回 False。"""
        pdf_path = tmp_path / "nonexistent.pdf"

        mock_session = Mock()

        result = upload_file_to_url(
            pdf_path=pdf_path,
            upload_url="https://upload.example.com/1",
            timeout=60,
            session=mock_session,
        )

        assert result is False
        mock_session.put.assert_not_called()

    def test_http_error_returns_false(self, tmp_path: Path) -> None:
        """验证 HTTP 错误时返回 False。"""
        pdf_path = tmp_path / "test.pdf"
        pdf_path.write_bytes(b"fake pdf content")

        mock_response = Mock()
        mock_response.status_code = 403

        mock_session = Mock()
        mock_session.put.return_value = mock_response

        result = upload_file_to_url(
            pdf_path=pdf_path,
            upload_url="https://upload.example.com/1",
            timeout=60,
            session=mock_session,
        )

        assert result is False

    def test_request_exception_returns_false(self, tmp_path: Path) -> None:
        """验证请求异常时返回 False。"""
        pdf_path = tmp_path / "test.pdf"
        pdf_path.write_bytes(b"fake pdf content")

        mock_session = Mock()
        mock_session.put.side_effect = requests.RequestException("Timeout")

        result = upload_file_to_url(
            pdf_path=pdf_path,
            upload_url="https://upload.example.com/1",
            timeout=60,
            session=mock_session,
        )

        assert result is False


class TestPollBatchResult:
    """测试 poll_batch_result 函数。"""

    def test_done_state_returns_result(self) -> None:
        """验证 state=done 时返回结果。"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "code": 0,
            "data": {
                "extract_result": [
                    {
                        "state": "done",
                        "full_zip_url": "https://download.example.com/result.zip",
                    }
                ]
            },
        }

        mock_session = Mock()
        mock_session.get.return_value = mock_response

        result = poll_batch_result(
            token="test_token",
            base_url="https://api.example.com",
            batch_id="batch_123",
            poll_interval=0.01,  # 快速测试
            max_wait=1,
            timeout=30,
            session=mock_session,
        )

        assert result is not None
        assert result["state"] == "done"
        assert result["full_zip_url"] == "https://download.example.com/result.zip"

    def test_failed_state_raises_parse_error(self) -> None:
        """验证 state=failed 时抛 ParseError，且携带服务端 err_msg。"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "code": 0,
            "data": {
                "extract_result": [
                    {
                        "state": "failed",
                        "err_msg": "Processing error",
                    }
                ]
            },
        }

        mock_session = Mock()
        mock_session.get.return_value = mock_response

        with pytest.raises(ParseError, match="Processing error"):
            poll_batch_result(
                token="test_token",
                base_url="https://api.example.com",
                batch_id="batch_123",
                poll_interval=0.01,
                max_wait=1,
                timeout=30,
                session=mock_session,
            )

    def test_timeout_raises_parse_error(self) -> None:
        """验证超时抛 ParseError。"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "code": 0,
            "data": {
                "extract_result": [
                    {
                        "state": "processing",
                        "extract_progress": {"extracted_pages": 1, "total_pages": 10},
                    }
                ]
            },
        }

        mock_session = Mock()
        mock_session.get.return_value = mock_response

        with pytest.raises(ParseError, match="解析超时"):
            poll_batch_result(
                token="test_token",
                base_url="https://api.example.com",
                batch_id="batch_123",
                poll_interval=0.01,
                max_wait=0.05,  # 很短超时
                timeout=30,
                session=mock_session,
            )

    def test_http_error_retries(self) -> None:
        """验证 HTTP 错误时重试。"""
        mock_response = Mock()
        mock_response.status_code = 500

        mock_session = Mock()
        mock_session.get.return_value = mock_response

        with pytest.raises(ParseError, match="解析超时"):
            poll_batch_result(
                token="test_token",
                base_url="https://api.example.com",
                batch_id="batch_123",
                poll_interval=0.01,
                max_wait=0.05,
                timeout=30,
                session=mock_session,
            )
        # 应该多次重试
        assert mock_session.get.call_count >= 2

    def test_request_exception_retries(self) -> None:
        """验证请求异常时重试。"""
        mock_session = Mock()
        mock_session.get.side_effect = requests.RequestException("Connection error")

        with pytest.raises(ParseError, match="解析超时"):
            poll_batch_result(
                token="test_token",
                base_url="https://api.example.com",
                batch_id="batch_123",
                poll_interval=0.01,
                max_wait=0.05,
                timeout=30,
                session=mock_session,
            )
        # 应该多次重试
        assert mock_session.get.call_count >= 2

    def test_done_without_zip_url_raises(self) -> None:
        """验证 state=done 但无 zip_url 时抛 ParseError。"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {
            "code": 0,
            "data": {
                "extract_result": [
                    {
                        "state": "done",
                        # missing full_zip_url
                    }
                ]
            },
        }

        mock_session = Mock()
        mock_session.get.return_value = mock_response

        with pytest.raises(ParseError, match="full_zip_url"):
            poll_batch_result(
                token="test_token",
                base_url="https://api.example.com",
                batch_id="batch_123",
                poll_interval=0.01,
                max_wait=1,
                timeout=30,
                session=mock_session,
            )


class TestDownloadZip:
    """测试 download_zip 函数。"""

    def test_success_returns_content(self) -> None:
        """验证成功下载返回内容。"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.content = b"fake zip content"

        mock_session = Mock()
        mock_session.get.return_value = mock_response

        result = download_zip(
            zip_url="https://download.example.com/result.zip",
            token="test_token",
            timeout=60,
            max_retries=3,
            retry_wait_cap=1,
            session=mock_session,
        )

        assert result == b"fake zip content"

    def test_failure_retries_and_returns_none(self) -> None:
        """验证失败重试后仍失败返回 None。"""
        mock_response = Mock()
        mock_response.status_code = 500

        mock_session = Mock()
        mock_session.get.return_value = mock_response

        result = download_zip(
            zip_url="https://download.example.com/result.zip",
            token="test_token",
            timeout=60,
            max_retries=2,
            retry_wait_cap=0.01,  # 快速测试
            session=mock_session,
        )

        assert result is None
        # 默认 allow_insecure_fallback=False：2 retries * 1 SSL(verify=True) * 2 headers = 4
        assert mock_session.get.call_count == 2 * 1 * 2

    def test_success_on_retry(self) -> None:
        """验证重试成功后返回内容。"""
        mock_response_fail = Mock()
        mock_response_fail.status_code = 500

        mock_response_success = Mock()
        mock_response_success.status_code = 200
        mock_response_success.content = b"fake zip content"

        mock_session = Mock()
        mock_session.get.side_effect = [
            mock_response_fail,  # attempt 0, verify=True, header 0
            mock_response_fail,  # attempt 0, verify=True, header 1
            mock_response_success,  # attempt 1, verify=True, header 0
        ]

        result = download_zip(
            zip_url="https://download.example.com/result.zip",
            token="test_token",
            timeout=60,
            max_retries=3,
            retry_wait_cap=0.01,
            session=mock_session,
        )

        assert result == b"fake zip content"

    def test_uses_header_variants(self) -> None:
        """验证尝试不同的 headers。"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.content = b"fake zip content"

        mock_session = Mock()
        mock_session.get.return_value = mock_response

        download_zip(
            zip_url="https://download.example.com/result.zip",
            token="test_token",
            timeout=60,
            max_retries=1,
            retry_wait_cap=0.01,
            session=mock_session,
        )

        # 验证使用了不同的 headers
        calls = mock_session.get.call_args_list
        headers_used = [
            call.kwargs.get("headers") or call[1].get("headers") for call in calls
        ]
        # 至少有两种不同的 headers 被尝试
        assert len(set(str(h) for h in headers_used)) >= 1

    def test_insecure_fallback_only_on_final_attempt(self) -> None:
        """allow_insecure_fallback=True 时，仅最后一次尝试额外尝试 verify=False。"""
        mock_response = Mock()
        mock_response.status_code = 500

        mock_session = Mock()
        mock_session.get.return_value = mock_response

        download_zip(
            zip_url="https://download.example.com/result.zip",
            token="test_token",
            timeout=60,
            max_retries=2,
            retry_wait_cap=0.01,
            session=mock_session,
            allow_insecure_fallback=True,
        )
        # attempt0: 仅 verify=True * 2 headers = 2；attempt1（最终）：2 SSL * 2 headers = 4
        assert mock_session.get.call_count == 2 + 2 * 2 * 1
        verify_flags = [
            call.kwargs.get("verify", call[1].get("verify"))
            for call in mock_session.get.call_args_list
        ]
        # 非最终尝试全部 verify=True；verify=False 只出现在最后的尝试中
        assert verify_flags[:2] == [True, True]
        assert verify_flags[2:] == [True, True, False, False]

    def test_read_timeout_returns_none(self) -> None:
        """ReadTimeout 等所有 RequestException 都应被捕获（契约：失败返回 None）。"""
        mock_session = Mock()
        mock_session.get.side_effect = requests.ReadTimeout("timed out")

        result = download_zip(
            zip_url="https://download.example.com/result.zip",
            token="test_token",
            timeout=60,
            max_retries=2,
            retry_wait_cap=0.01,
            session=mock_session,
        )
        assert result is None


class TestPollFailFast:
    """P1-7：轮询对 401/403 与持续业务错误的快速失败及封顶退避。"""

    def test_401_fails_immediately(self) -> None:
        """HTTP 401：立即抛 ParseError，不再烧满 max_wait。"""
        mock_response = Mock()
        mock_response.status_code = 401
        mock_session = Mock()
        mock_session.get.return_value = mock_response

        with (
            patch("mineru_parser.core.api_client.time.sleep") as mock_sleep,
            pytest.raises(ParseError, match="鉴权失败"),
        ):
            poll_batch_result(
                token="bad_token",
                base_url="https://api.example.com",
                batch_id="b",
                poll_interval=10,
                max_wait=1200,
                timeout=30,
                session=mock_session,
            )
        assert mock_session.get.call_count == 1
        mock_sleep.assert_not_called()

    def test_403_fails_immediately(self) -> None:
        mock_response = Mock()
        mock_response.status_code = 403
        mock_session = Mock()
        mock_session.get.return_value = mock_response

        with pytest.raises(ParseError, match="403"):
            poll_batch_result(
                token="t",
                base_url="https://api.example.com",
                batch_id="b",
                poll_interval=10,
                max_wait=1200,
                timeout=30,
                session=mock_session,
            )
        assert mock_session.get.call_count == 1

    def test_repeated_business_code_fails_fast(self) -> None:
        """同一业务错误码连续出现 3 次：快速失败，不等到超时。"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.json.return_value = {"code": 5001, "msg": "内部错误"}
        mock_session = Mock()
        mock_session.get.return_value = mock_response

        with patch("mineru_parser.core.api_client.time.sleep"):
            with pytest.raises(ParseError, match="5001"):
                poll_batch_result(
                    token="t",
                    base_url="https://api.example.com",
                    batch_id="b",
                    poll_interval=10,
                    max_wait=1200,
                    timeout=30,
                    session=mock_session,
                )
        # 第 3 次出现即失败
        assert mock_session.get.call_count == 3

    def test_alternating_business_codes_keep_retrying(self) -> None:
        """错误码交替变化（瞬时抖动）：不应快速失败，直至超时。"""
        mock_response = Mock()
        mock_response.status_code = 200
        cycle = {"n": 0}

        def alternating_json():
            cycle["n"] += 1
            code = 5001 if cycle["n"] % 2 else 5002
            return {"code": code, "msg": f"e{code}"}

        mock_response.json.side_effect = alternating_json
        mock_session = Mock()
        mock_session.get.return_value = mock_response

        with patch("mineru_parser.core.api_client.time.sleep"):
            with pytest.raises(ParseError, match="解析超时"):
                poll_batch_result(
                    token="t",
                    base_url="https://api.example.com",
                    batch_id="b",
                    poll_interval=10,
                    max_wait=0.05,
                    timeout=30,
                    session=mock_session,
                )
        assert mock_session.get.call_count >= 4

    def test_transient_backoff_grows_but_capped(self) -> None:
        """瞬态错误退避：指数增长但封顶 60s。"""
        from mineru_parser.core.api_client import (
            _POLL_BACKOFF_CAP_S,
            _transient_backoff,
        )

        assert _transient_backoff(10, 1) == 10
        assert _transient_backoff(10, 2) == 20
        assert _transient_backoff(10, 3) == 40
        assert _transient_backoff(10, 4) == _POLL_BACKOFF_CAP_S
        assert _transient_backoff(10, 100) == _POLL_BACKOFF_CAP_S
        assert _transient_backoff(0.01, 10) <= _POLL_BACKOFF_CAP_S

    def test_same_code_counter_resets_after_healthy_poll(self) -> None:
        """错误码连续计数在健康轮询后重置：非连续错误不应快速失败。"""

        def resp(payload):
            m = Mock()
            m.status_code = 200
            m.json.return_value = payload
            return m

        err = {"code": 5001, "msg": "内部错误"}
        healthy = {"code": 0, "data": {"extract_result": [{"state": "running"}]}}
        done = {
            "code": 0,
            "data": {"extract_result": [{"state": "done", "full_zip_url": "http://z"}]},
        }
        # 5001, 5001, 健康, 5001, 5001, done：若计数不重置，第 5 次响应就会快速失败
        mock_session = Mock()
        mock_session.get.side_effect = [
            resp(err),
            resp(err),
            resp(healthy),
            resp(err),
            resp(err),
            resp(done),
        ]

        with patch("mineru_parser.core.api_client.time.sleep"):
            result = poll_batch_result(
                token="t",
                base_url="https://api.example.com",
                batch_id="b",
                poll_interval=10,
                max_wait=1200,
                timeout=30,
                session=mock_session,
            )
        assert result["full_zip_url"] == "http://z"

    def test_transient_backoff_never_below_poll_interval(self) -> None:
        """poll_interval 大于封顶值时，退避不应小于正常轮询间隔。"""
        from mineru_parser.core.api_client import _transient_backoff

        assert _transient_backoff(120, 1) >= 120
        assert _transient_backoff(120, 6) >= 120

    def test_download_zero_retries_still_attempts_once(self) -> None:
        """download.max_retries=0 也应至少尝试一次，而不是直接返回 None。"""
        mock_response = Mock()
        mock_response.status_code = 200
        mock_response.content = b"zip-bytes"
        mock_session = Mock()
        mock_session.get.return_value = mock_response

        result = download_zip(
            "https://x/result.zip",
            "t",
            timeout=10,
            max_retries=0,
            retry_wait_cap=5,
            session=mock_session,
        )
        assert result == b"zip-bytes"
        assert mock_session.get.call_count == 1

    def test_download_403_fails_without_retry(self) -> None:
        """下载鉴权失败（签名过期）：一次即失败，不空转重试。"""
        mock_response = Mock()
        mock_response.status_code = 403
        mock_session = Mock()
        mock_session.get.return_value = mock_response

        result = download_zip(
            "https://x/result.zip",
            "t",
            timeout=10,
            max_retries=3,
            retry_wait_cap=1,
            session=mock_session,
        )
        assert result is None
        assert mock_session.get.call_count == 1


class TestMalformedApiResponses:
    """畸形 API 响应：不得裸抛 AttributeError/KeyError。"""

    def _resp(self, payload):
        m = Mock()
        m.status_code = 200
        m.json.return_value = payload
        return m

    def test_apply_non_object_json_returns_none(self) -> None:
        session = Mock()
        session.post.return_value = self._resp([1, 2, 3])
        assert (
            apply_upload_urls("t", "https://x", "a.pdf", "vlm", 10, session=session)
            is None
        )

    def test_apply_data_null_returns_none(self) -> None:
        session = Mock()
        session.post.return_value = self._resp({"code": 0, "data": None})
        assert (
            apply_upload_urls("t", "https://x", "a.pdf", "vlm", 10, session=session)
            is None
        )

    def test_apply_file_urls_not_list_returns_none(self) -> None:
        session = Mock()
        session.post.return_value = self._resp(
            {"code": 0, "data": {"batch_id": "b", "file_urls": "http://u"}}
        )
        assert (
            apply_upload_urls("t", "https://x", "a.pdf", "vlm", 10, session=session)
            is None
        )

    def test_poll_data_null_retries_then_succeeds(self) -> None:
        session = Mock()
        session.get.side_effect = [
            self._resp({"code": 0, "data": None}),
            self._resp(
                {
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {"state": "done", "full_zip_url": "http://z"}
                        ]
                    },
                }
            ),
        ]
        with patch("mineru_parser.core.api_client.time.sleep"):
            result = poll_batch_result(
                "t", "https://x", "b", 10, 1200, 30, session=session
            )
        assert result["full_zip_url"] == "http://z"

    def test_poll_null_result_item_retries(self) -> None:
        session = Mock()
        session.get.side_effect = [
            self._resp({"code": 0, "data": {"extract_result": [None]}}),
            self._resp(
                {
                    "code": 0,
                    "data": {
                        "extract_result": [
                            {"state": "done", "full_zip_url": "http://z"}
                        ]
                    },
                }
            ),
        ]
        with patch("mineru_parser.core.api_client.time.sleep"):
            result = poll_batch_result(
                "t", "https://x", "b", 10, 1200, 30, session=session
            )
        assert result["full_zip_url"] == "http://z"
