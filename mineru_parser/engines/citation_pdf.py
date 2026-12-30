"""Original-PDF citation geometry, independent of rendered Markdown."""

from __future__ import annotations

import hashlib
import math
from dataclasses import dataclass
from pathlib import Path

import fitz


@dataclass(frozen=True)
class Destination:
    page: int
    point: tuple[float, float]
    name: str | None


@dataclass
class SourcePage:
    width: float
    height: float
    lines: list[tuple[str, list[fitz.Rect]]]
    links: list[tuple[fitz.Rect, Destination | None]]


def file_digest(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for chunk in iter(lambda: file.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _destination(doc, link, names) -> Destination | None:
    name = None
    if link["kind"] == fitz.LINK_GOTO:
        page, point = link.get("page"), link.get("to")
    elif link["kind"] == fitz.LINK_NAMED:
        name = link.get("nameddest") or link.get("name")
        target = names.get(name, {})
        page, point = target.get("page"), target.get("to")
        if type(page) is not int or not 0 <= page < doc.page_count or point is None:
            return None
        # Named destinations are returned in PDF user space, with bottom-left origin.
        point = fitz.Point(point) * doc[page].transformation_matrix
    else:
        return None
    if type(page) is not int or not 0 <= page < doc.page_count or point is None:
        return None
    target_page = doc[page]
    if target_page.rotation or point not in target_page.rect:
        return None
    return Destination(page, tuple(point), name)


def read_source_pages(pdf: Path, selected: list[int]) -> dict[int, SourcePage]:
    """Read source text and annotations before deriving any subset or split PDF."""
    pages = {}
    with fitz.open(pdf) as doc:
        resolve = getattr(doc, "resolve_names", None)
        names = resolve() if resolve else {}
        for index in selected:
            page = doc[index]
            if page.rotation:
                continue
            lines = []
            flags = fitz.TEXTFLAGS_RAWDICT & ~fitz.TEXT_PRESERVE_IMAGES
            for block in page.get_text("rawdict", flags=flags)["blocks"]:
                for line in block.get("lines", []):
                    if line["dir"] != (1.0, 0.0):
                        continue
                    chars = [char for span in line["spans"] for char in span["chars"]]
                    if chars and all(len(char["c"]) == 1 for char in chars):
                        lines.append(
                            (
                                "".join(char["c"] for char in chars),
                                [fitz.Rect(char["bbox"]) for char in chars],
                            )
                        )
            links = [
                (link["from"], _destination(doc, link, names))
                for link in page.get_links()
                if "from" in link
            ]
            pages[index] = SourcePage(page.rect.width, page.rect.height, lines, links)
    return pages


def covers(rect: fitz.Rect, char: fitz.Rect) -> bool:
    return char.tl + (char.br - char.tl) / 2 in rect


def normalized_box(bbox, page: SourcePage) -> fitz.Rect | None:
    if (
        not isinstance(bbox, list)
        or len(bbox) != 4
        or not all(
            type(n) in (int, float) and 0 <= n <= 1000 and math.isfinite(n)
            for n in bbox
        )
    ):
        return None
    x0, y0, x1, y1 = bbox
    if x0 >= x1 or y0 >= y1:
        return None
    return fitz.Rect(
        x0 * page.width / 1000,
        y0 * page.height / 1000,
        x1 * page.width / 1000,
        y1 * page.height / 1000,
    )
