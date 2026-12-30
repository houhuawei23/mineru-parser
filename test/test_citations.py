"""Reproducible, offline PDF citation fixtures exercised through the CLI."""

import hashlib
import json
from zipfile import ZipFile

import fitz
from typer.testing import CliRunner

from mineru_parser.main import app

FIRST = "Résumé: previous work [6, 11] is discussed here."
SECOND = "Replicated result [6] is discussed separately."
REFERENCE_LINES = [
    "[6] Ada Lovelace. Analytical Notes. 1843.",
    "[11] Grace Hopper. Compilers. 1952.",
]


def _pdf(path, *, missing=False, scanned=False, unlinked=False, body_first=True):
    with fitz.open() as doc:
        doc.new_page(width=600, height=800)
        doc.new_page(width=600, height=800)
        body_index, bib_index = (0, 1) if body_first else (1, 0)
        body, bib = doc[body_index], doc[bib_index]
        if scanned:
            body.draw_rect(fitz.Rect(20, 20, 500, 100), fill=(0.5, 0.5, 0.5))
            doc.save(path)
            return
        body.insert_text((40, 60), FIRST)
        body.insert_text((40, 95), SECOND)
        body.insert_text((40, 135), "Equation (6) is not a citation.")
        bib.insert_text((40, 60), "References")
        bib.insert_text((40, 100), REFERENCE_LINES[0])
        bib.insert_text((325, 100), REFERENCE_LINES[1])
        if not unlinked:
            # Intentionally reverse display label vs destination for the first occurrence.
            for text, rect in [("6", r) for r in body.search_for("6")[:2]] + [
                ("11", r) for r in body.search_for("11")
            ]:
                if missing and text == "11":
                    continue
                x = 325 if text == "6" and rect.y0 < 60 else 40
                body.insert_link(
                    {
                        "kind": fitz.LINK_GOTO,
                        "from": rect,
                        "page": bib_index,
                        "to": fitz.Point(x, 89),
                    }
                )
        doc.save(path)


def _item(text, page=0, *, heading=False, ref=False):
    item = dict(
        type="ref_text" if ref else "text",
        text=text,
        page_idx=page,
        bbox=[55, 40, 920, 160],
    )
    if heading:
        item["text_level"] = 1
    return item


def _zip(path, items, *, v2=False):
    with ZipFile(path, "w") as zip_file:
        zip_file.writestr(
            "content_list_v2.json" if v2 else "content_list.json", json.dumps(items)
        )
    return path


def _replay(tmp, pdf, zips, *extra):
    dest = tmp / "export"
    args = ["parse", str(pdf), "--citation-manifest", "-o", str(dest), *extra]
    for zip_path in zips:
        args.extend(("--replay-zip", str(zip_path)))
    return CliRunner().invoke(app, args), dest


def _manifest(dest):
    manifest = json.loads((dest / "citations.json").read_text())
    for filename, kind in [("paper.md", "body"), ("ref.md", "bibliography")]:
        text = (dest / filename).read_text()
        assert hashlib.sha256(text.encode()).hexdigest() == manifest[f"{kind}_sha256"]
        for row in manifest["mentions" if kind == "body" else "references"]:
            assert (
                text[row["start"] : row["end"]]
                == row["text" if kind == "body" else "raw"]
            )
    return manifest


def test_replay_whole_paper_verifies_groups_and_uses_destinations(
    tmp_path, monkeypatch
):
    def reject_network(*_args, **_kwargs):
        raise AssertionError("offline replay called the API")

    monkeypatch.setattr(
        "mineru_parser.core.orchestrator.apply_upload_urls", reject_network
    )
    pdf = tmp_path / "example.pdf"
    _pdf(pdf)
    archive = _zip(
        tmp_path / "full.zip",
        [
            _item(FIRST),
            _item(SECOND),
            _item("Equation (6) is not a citation."),
            _item("References", 1, heading=True),
            *[_item(line, 1, ref=True) for line in REFERENCE_LINES],
        ],
    )
    result, dest = _replay(tmp_path, pdf, [archive], "--target-chunk-pages", "0")
    assert result.exit_code == 0, result.output
    manifest = _manifest(dest)
    assert manifest["source"]["sha256"] == hashlib.sha256(pdf.read_bytes()).hexdigest()
    first, second = [r["id"] for r in manifest["references"]]
    assert [m["target_ids"] for m in manifest["mentions"]] == [[second, first], [first]]
    assert [d["page"] for d in manifest["mentions"][0]["pdf"]["destinations"]] == [2, 2]
    assert "Equation (6)" in (dest / "paper.md").read_text()
    assert "已核实引文组=2" in result.output


def test_split_replay_maps_v2_local_page_and_preserves_incomplete_group(tmp_path):
    pdf = tmp_path / "example.pdf"
    _pdf(pdf, missing=True)
    body = []
    for text in (FIRST, SECOND, "Equation (6) is not a citation."):
        body.append(
            dict(
                type="paragraph",
                bbox=[55, 40, 920, 180],
                content=dict(paragraph_content=[dict(type="text", content=text)]),
            )
        )
    first = _zip(tmp_path / "p1.zip", [body], v2=True)
    second = _zip(
        tmp_path / "p2.zip",
        [
            _item("References", heading=True),
            *[_item(line, ref=True) for line in REFERENCE_LINES],
        ],
    )
    result, dest = _replay(tmp_path, pdf, [first, second], "--target-chunk-pages", "1")
    assert result.exit_code == 0, result.output
    manifest = _manifest(dest)
    assert len(manifest["mentions"]) == 1
    assert manifest["mentions"][0]["pdf"]["page"] == 1
    assert manifest["mentions"][0]["pdf"]["destinations"][0]["page"] == 2
    assert FIRST in (dest / "paper.md").read_text()
    assert "整组链接缺失或不唯一=1" in result.output


def test_selected_page_uses_original_page_index_and_position(tmp_path):
    pdf = tmp_path / "example.pdf"
    _pdf(pdf, body_first=False)
    # Keep the reference heading after the body in the rendered order by
    # selecting just the source body and supplying the archive for that page.
    archive = _zip(
        tmp_path / "page2.zip",
        [
            _item(FIRST),
            _item(SECOND),
            _item("References", heading=True),
            *[_item(line, ref=True) for line in REFERENCE_LINES],
        ],
    )
    result, dest = _replay(
        tmp_path, pdf, [archive], "--pages", "2", "--target-chunk-pages", "0"
    )
    assert result.exit_code == 0, result.output
    manifest = _manifest(dest)
    assert [mention["pdf"]["page"] for mention in manifest["mentions"]] == [2, 2]
    assert manifest["mentions"][0]["pdf"]["destinations"][0]["page"] == 1


def test_replay_rejects_missing_or_corrupt_fragment_without_calling_network(
    tmp_path, monkeypatch
):
    def reject_network(*_args, **_kwargs):
        raise AssertionError("offline replay called the API")

    monkeypatch.setattr(
        "mineru_parser.core.orchestrator.apply_upload_urls", reject_network
    )
    pdf = tmp_path / "example.pdf"
    _pdf(pdf)
    archive = tmp_path / "corrupt.zip"
    archive.write_bytes(b"not zip")
    result, dest = _replay(tmp_path, pdf, [archive], "--target-chunk-pages", "1")
    assert result.exit_code == 1 and "实际提供 1 个" in result.output
    result, dest = _replay(tmp_path, pdf, [archive], "--target-chunk-pages", "0")
    assert result.exit_code == 1 and "离线重放 ZIP 无效" in result.output
    assert not list(dest.iterdir())


def test_no_links_keeps_two_column_bibliography(tmp_path):
    pdf = tmp_path / "example.pdf"
    _pdf(pdf, unlinked=True)
    archive = _zip(
        tmp_path / "full.zip",
        [
            _item(FIRST),
            _item("References", 1, heading=True),
            *[_item(line, 1, ref=True) for line in REFERENCE_LINES],
        ],
    )
    result, dest = _replay(tmp_path, pdf, [archive], "--target-chunk-pages", "0")
    assert result.exit_code == 0, result.output
    manifest = _manifest(dest)
    assert not manifest["mentions"]
    assert [ref["raw"] for ref in manifest["references"]] == REFERENCE_LINES
    assert FIRST in (dest / "paper.md").read_text()
    assert "无原生链接=" in result.output


def test_image_only_pdf_abstains_even_when_ocr_includes_citations(tmp_path):
    pdf = tmp_path / "example.pdf"
    _pdf(pdf, scanned=True)
    archive = _zip(
        tmp_path / "full.zip",
        [
            _item(FIRST),
            _item("References", 1, heading=True),
            *[_item(line, 1, ref=True) for line in REFERENCE_LINES],
        ],
    )
    result, dest = _replay(tmp_path, pdf, [archive], "--target-chunk-pages", "0")
    assert result.exit_code == 0, result.output
    assert not _manifest(dest)["mentions"]
    assert "无可用原生文本页=2" in result.output


def test_replay_without_section_does_not_emit_stale_links(tmp_path):
    pdf = tmp_path / "example.pdf"
    _pdf(pdf)
    archive = _zip(tmp_path / "full.zip", [_item(FIRST)])
    result, dest = _replay(tmp_path, pdf, [archive], "--target-chunk-pages", "0")
    assert result.exit_code == 0, result.output
    assert {path.name for path in dest.iterdir()} == {"paper.md"}
    assert "无可独立分出的书目=1" in result.output
    (dest / "citations.json").write_text("old manifest")
    result, dest = _replay(
        tmp_path, pdf, [archive], "--target-chunk-pages", "0", "--force"
    )
    assert result.exit_code == 1
    assert "请使用新目录" in result.output
    assert (dest / "citations.json").read_text() == "old manifest"
