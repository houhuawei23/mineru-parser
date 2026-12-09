"""工具函数单元测试：arXiv URL 解析与 PDF 下载。"""

from pathlib import Path
from unittest.mock import Mock, patch

import requests

from mineru_parser.engines.utils import arxiv_abs_to_pdf_url, download_pdf_from_url


class TestArxivUrl:
    def test_new_style_id_and_version(self) -> None:
        assert (
            arxiv_abs_to_pdf_url("https://arxiv.org/abs/2402.03300v2")
            == "https://arxiv.org/pdf/2402.03300.pdf"
        )

    def test_old_style_id(self) -> None:
        assert (
            arxiv_abs_to_pdf_url("https://arxiv.org/abs/cs/0301012")
            == "https://arxiv.org/pdf/cs/0301012.pdf"
        )

    def test_non_arxiv_url(self) -> None:
        assert arxiv_abs_to_pdf_url("https://example.com/paper.pdf") is None


def _fake_response(chunks: list[bytes]) -> Mock:
    """构造 requests.get 的上下文管理器 mock。"""
    resp = Mock()
    resp.raise_for_status.return_value = None
    resp.iter_content.return_value = chunks
    cm = Mock()
    cm.__enter__ = Mock(return_value=resp)
    cm.__exit__ = Mock(return_value=False)
    return cm


def test_download_success(tmp_path: Path) -> None:
    target = tmp_path / "a.pdf"
    payload = [b"%PDF-1.4\n", b"x" * 200]
    with patch(
        "mineru_parser.engines.utils.requests.get", return_value=_fake_response(payload)
    ):
        assert download_pdf_from_url("https://x/a.pdf", target) is True
    assert target.exists() and target.read_bytes().startswith(b"%PDF")
    assert list(target.parent.glob("*.part")) == []


def test_download_short_content_rejected(tmp_path: Path) -> None:
    target = tmp_path / "a.pdf"
    with patch(
        "mineru_parser.engines.utils.requests.get",
        return_value=_fake_response([b"tiny"]),
    ):
        assert download_pdf_from_url("https://x/a.pdf", target) is False
    assert not target.exists()
    assert list(target.parent.glob("*.part")) == []


def test_download_oversize_aborts(tmp_path: Path) -> None:
    target = tmp_path / "a.pdf"
    with patch(
        "mineru_parser.engines.utils.requests.get",
        return_value=_fake_response([b"y" * 100, b"z" * 100]),
    ):
        assert download_pdf_from_url("https://x/a.pdf", target, max_bytes=50) is False
    assert not target.exists()
    assert list(target.parent.glob("*.part")) == []


def test_download_request_error_cleans_part(tmp_path: Path) -> None:
    target = tmp_path / "a.pdf"
    with patch(
        "mineru_parser.engines.utils.requests.get",
        side_effect=requests.ConnectionError("boom"),
    ):
        assert download_pdf_from_url("https://x/a.pdf", target) is False
    assert list(target.parent.glob("*.part")) == []
