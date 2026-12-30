"""Bind original PDF links and bibliography entries to the final Markdown."""

from __future__ import annotations

import hashlib
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

import fitz
from markdown_it import MarkdownIt

from mineru_parser._version import __version__
from mineru_parser.engines.citation_pdf import (
    Destination,
    SourcePage,
    covers,
    normalized_box,
)
from mineru_parser.engines.json_parser import (
    _extract_text_from_content_list_item as v1_text,
)
from mineru_parser.engines.json_parser import _get_text_from_content_v2 as v2_text

_HEADING = re.compile(
    r"^#{1,6}[ \t]+(?:References|Bibliography|参考文献)[ \t]*#*[ \t]*$", re.I | re.M
)
_ENTRY = re.compile(
    r"^(?:[-*+][ \t]+)?(?:\[(?P<bracket>[0-9]+)\]|(?P<ordered>[0-9]+)[.)])[ \t]+", re.M
)
_LEADING_ORDER_MARKER = re.compile(r"^[-*+][ \t]+")
_YEAR = re.compile(r"\b(?:19|20)[0-9]{2}[a-z]?\b")
_GROUP = re.compile(r"\[[0-9][0-9,; \t\-–—]*\]|\([^()\n]{1,180}\)")
_NUMBER_GROUP = re.compile(r"[0-9]+(?:\s*[,;]\s*[0-9]+)*")
_MD = MarkdownIt("commonmark", {"html": True}).enable("table")
_ANCHOR = re.compile(r'^<a id="(ref-src-[A-Za-z0-9_-]+)"></a>[ \t]*$', re.M)


def _lf(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _compact(text: str) -> str:
    return "".join(text.split())


def _one(text: str, snippet: str) -> int | None:
    start = text.find(snippet)
    if start < 0 or text.find(snippet, start + 1) >= 0:
        return None
    return start


def _hrefs(markdown: str, *, inline: bool = False) -> list[str]:
    tokens = _MD.parseInline(markdown) if inline else _MD.parse(markdown)
    return [
        href
        for token in tokens
        for child in token.children or []
        if child.type == "link_open" and (href := child.attrGet("href")) is not None
    ]


def _split_bibliography(
    markdown: str,
) -> tuple[str, list[tuple[str | None, str]]] | None:
    heading_lines = [
        token.map[0]
        for token in _MD.parse(markdown)
        if token.type == "heading_open" and token.map
    ]
    offsets = [0] + [m.end() for m in re.finditer("\n", markdown)]
    headings = [
        (line, match)
        for line in heading_lines
        if (match := _HEADING.match(markdown, offsets[line]))
    ]
    if len(headings) != 1:
        return None
    line, heading = headings[0]
    end = next((offsets[n] for n in heading_lines if n > line), len(markdown))
    section = markdown[heading.end() : end].strip()
    labels = list(_ENTRY.finditer(section))
    if labels and labels[0].start() == 0:
        rows = [
            (
                match["bracket"] or match["ordered"],
                section[match.start() : stop].strip(),
            )
            for match, stop in zip(
                labels, [m.start() for m in labels[1:]] + [len(section)], strict=True
            )
        ]
    else:
        rows = [
            (None, row.strip())
            for row in re.split(r"\n[ \t]*\n", section)
            if row.strip()
        ]
        # A MinerU bibliography list can emit unnumbered entries as adjacent
        # Markdown bullets instead of separate paragraphs.
        bullet_lines = list(re.finditer(r"^[-*+][ \t]+", section, re.M))
        if bullet_lines and bullet_lines[0].start() == 0:
            rows = [
                (None, section[match.start() : stop].strip())
                for match, stop in zip(
                    bullet_lines,
                    [m.start() for m in bullet_lines[1:]] + [len(section)],
                    strict=True,
                )
            ]
        if not all(_YEAR.search(row) and len(row.split()) >= 4 for _, row in rows):
            return None
    if not rows or any(not re.search(r"[^\W\d_]", row) for _, row in rows):
        return None
    body = markdown[: heading.start()] + markdown[end:]
    return body, rows


@dataclass(frozen=True)
class Candidate:
    page: int
    rect: fitz.Rect
    block: str
    start: int
    end: int
    members: list[tuple[int, int, Destination]]


@dataclass
class CitationEvidence:
    source_hash: str
    pages: dict[int, SourcePage]
    selected: tuple[int, ...] = ()
    blocks: dict[int, list[tuple[str, fitz.Rect]]] = field(default_factory=dict)

    def collect(self, source_indices: list[int], path: Path, v2: bool) -> None:
        """Collect only text blocks from the content list used to render this part."""
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return
        if not isinstance(data, list):
            return
        if v2 and len(data) != len(source_indices):
            return
        items = (
            (
                (i, item)
                for i, page in enumerate(data)
                if isinstance(page, list)
                for item in page
            )
            if v2
            else (
                (item.get("page_idx"), item) for item in data if isinstance(item, dict)
            )
        )
        for local_index, item in items:
            if type(local_index) is not int or not 0 <= local_index < len(
                source_indices
            ):
                continue
            if not isinstance(item, dict) or item.get("type") != (
                "paragraph" if v2 else "text"
            ):
                continue
            index = source_indices[local_index]
            page = self.pages.get(index)
            if page is None or (rect := normalized_box(item.get("bbox"), page)) is None:
                continue
            try:
                text = v2_text(item.get("content", {})) if v2 else v1_text(item)
            except (TypeError, AttributeError):
                continue
            if text:
                self.blocks.setdefault(index, []).append((_lf(text), rect))

    def candidates(self, counts: Counter) -> list[Candidate]:
        candidates = []
        for index in self.selected:
            page = self.pages.get(index)
            if page is None:
                counts["不支持的原 PDF 页面坐标"] += 1
                continue
            if not page.lines:
                counts["无可用原生文本页"] += 1
            elif index not in self.blocks:
                counts["无可用转换文本坐标页"] += 1
            for line, chars in page.lines:
                for group in _GROUP.finditer(line):
                    pieces = _members(group[0])
                    if pieces is None:
                        if group[0].startswith("["):
                            counts["候选组"] += 1
                            counts["不支持的引文范围或分隔符"] += 1
                        continue
                    counts["候选组"] += 1
                    candidate, reason = self._align(index, line, chars, group, pieces)
                    if candidate is None:
                        counts[reason] += 1
                    else:
                        candidates.append(candidate)
        return candidates

    def _align(self, index, line, chars, group, pieces) -> tuple[Candidate | None, str]:
        links = [
            (rect, dest)
            for rect, dest in self.pages[index].links
            if any(covers(rect, char) for char in chars[group.start() : group.end()])
        ]
        if not links:
            return None, "无原生链接"
        members = []
        consumed = set()
        for start, end in pieces:
            member_chars = [
                chars[group.start() + i]
                for i in range(start, end)
                if group[0][i].isalnum()
            ]
            intersecting = [
                i
                for i, (rect, _) in enumerate(links)
                if any(covers(rect, c) for c in member_chars)
            ]
            if len(intersecting) != 1:
                return None, "整组链接缺失或不唯一"
            i = intersecting[0]
            rect, dest = links[i]
            if (
                i in consumed
                or dest is None
                or not all(covers(rect, c) for c in member_chars)
            ):
                return None, "整组链接缺失或不唯一"
            consumed.add(i)
            members.append((start, end, dest))
        if len(links) != len(members):
            return None, "整组链接缺失或不唯一"
        group_rect = _union([rect for rect, _ in links])
        if (
            not 0 <= group_rect.x0 < group_rect.x1 <= self.pages[index].width
            or not 0 <= group_rect.y0 < group_rect.y1 <= self.pages[index].height
        ):
            return None, "不支持的原 PDF 页面坐标"

        # Anchor to a PDF line's text *and* location inside the actual converter block.
        # Whitespace differences outside the group do not affect identity.
        left = _compact(line[: group.start()])
        right = _compact(line[group.end() :])
        if len(left) + len(right) < 8:
            return None, "缺少原文行上下文"
        locations = []
        for block, bbox in self.blocks.get(index, []):
            if not all(
                covers(bbox, char) for char in chars[group.start() : group.end()]
            ):
                continue
            for match in _GROUP.finditer(block):
                if (
                    match[0] == group[0]
                    and _compact(block[: match.start()]).endswith(left)
                    and _compact(block[match.end() :]).startswith(right)
                ):
                    locations.append((block, *match.span()))
        if len(locations) != 1:
            return None, "转换块对齐失败"
        return Candidate(index, group_rect, *locations[0], members), ""


def _union(rects: list[fitz.Rect]) -> fitz.Rect:
    return fitz.Rect(
        min(r.x0 for r in rects),
        min(r.y0 for r in rects),
        max(r.x1 for r in rects),
        max(r.y1 for r in rects),
    )


def _members(group: str) -> list[tuple[int, int]] | None:
    inner = group[1:-1]
    if _NUMBER_GROUP.fullmatch(inner):
        return [(m.start() + 1, m.end() + 1) for m in re.finditer(r"[0-9]+", inner)]
    if group.startswith("[") or "[" in inner or "]" in inner or "\\" in inner:
        return None
    pieces = list(re.finditer(r"[^;]+", inner))
    if not pieces or any(
        not (
            len(_YEAR.findall(m[0])) == 1
            and re.search(r"[^\W\d_]", _YEAR.sub("", m[0]))
        )
        for m in pieces
    ):
        return None
    if (
        any(not part.strip() for part in inner.split(";"))
        or len(pieces) != inner.count(";") + 1
    ):
        return None
    return [
        (
            m.start() + 1 + len(m[0]) - len(m[0].lstrip()),
            m.start() + 1 + len(m[0].rstrip()),
        )
        for m in pieces
    ]


def _target(
    dest: Destination, source_entries: dict[str, tuple[int, fitz.Rect]]
) -> str | None:
    x, y = dest.point
    matches = []
    for entry_id, (page, rect) in source_entries.items():
        if page != dest.page:
            continue
        # Fit to the opening line, allowing the conventional PDF anchor just
        # above glyph bounds. More than one possible line remains ambiguous.
        if (
            not rect.x0 - 24 <= x <= rect.x0 + 10
            or not rect.y0 - rect.height * 0.55 <= y <= rect.y1
        ):
            continue
        matches.append(entry_id)
    return matches[0] if len(matches) == 1 else None


def _entry_text(value: str) -> str:
    return _compact(_LEADING_ORDER_MARKER.sub("", _ENTRY.sub("", value, count=1)))


def _source_openings(
    pages: dict[int, SourcePage],
) -> dict[str, list[tuple[int, fitz.Rect]]]:
    openings: dict[str, list[tuple[int, fitz.Rect]]] = {}
    for page, source in pages.items():
        for text, chars in source.lines:
            key = _entry_text(text)
            if len(key) >= 12:
                openings.setdefault(key, []).append((page, _union(chars)))
    return openings


def _references(
    rows: list[tuple[str | None, str]], pages: dict[int, SourcePage]
) -> tuple[str, list[dict], dict[str, tuple[int, fitz.Rect]]]:
    bibliography = "# References\n\n"
    entries = []
    occurrences: Counter = Counter()
    openings = _source_openings(pages)
    source_entries = {}
    for label, raw in rows:
        text = _entry_text(raw)
        # Only a unique source opening supplies a target and coordinate-based ID.
        # The display label plays no role in matching the source opening.
        matches = [
            location
            for length in range(12, len(text) + 1)
            for location in openings.get(text[:length], ())
        ]
        if len(matches) == 1:
            page, rect = matches[0]
            source_key = f"p{page + 1}-{round(rect.x0 * 100)}-{round(rect.y0 * 100)}"
        else:
            source_key = _digest(text)
        occurrences[source_key] += 1
        key = f"pdf-{source_key}-{occurrences[source_key]}"
        entry_id = f"ref-src-{key}"
        if len(matches) == 1:
            source_entries[entry_id] = matches[0]
        bibliography += f'<a id="{entry_id}"></a>\n\n'
        start = len(bibliography)
        bibliography += raw
        entries.append(
            dict(
                id=entry_id,
                source_key=key,
                label=label,
                raw=raw,
                start=start,
                end=len(bibliography),
            )
        )
        bibliography += "\n\n"
    return bibliography, entries, source_entries


def _render_group(group: str, members: list[tuple[int, int, str]]) -> str:
    # Inner plain-text labels remain clickable; outer square brackets are escaped
    # so CommonMark cannot reinterpret them as an outer label or reference.
    cursor = 0
    result = []
    for start, end, target in members:
        result.extend((group[cursor:start], f"[{group[start:end]}](ref.md#{target})"))
        cursor = end
    result.append(group[cursor:])
    rendered = "".join(result)
    if group.startswith("["):
        rendered = r"\[" + rendered[1:-1] + r"\]"
    return rendered


def bind_citations(
    markdown: str, evidence: CitationEvidence
) -> tuple[str, str | None, dict | None, Counter]:
    """Export verified mentions only; leave all other source text unlinked."""
    markdown = _lf(markdown)
    counts: Counter = Counter()
    section = _split_bibliography(markdown)
    if section is None:
        counts["无可独立分出的书目"] += 1
        without_text = sum(
            not evidence.pages[i].lines
            for i in evidence.selected
            if i in evidence.pages
        )
        if without_text:
            counts["无可用原生文本页"] = without_text
        return markdown, None, None, counts
    body, rows = section
    bibliography, entries, source_entries = _references(rows, evidence.pages)
    source_pages = [page for page, _ in source_entries.values()]
    if source_pages != sorted(source_pages):
        counts["书目顺序与原 PDF 不一致"] += 1
        return markdown, None, None, counts
    anchors = [
        match[1]
        for token in _MD.parse(bibliography)
        if (
            token.type == "html_block"
            or (
                token.type == "inline"
                and token.children
                and [child.type for child in token.children]
                == ["html_inline", "html_inline"]
            )
        )
        for match in _ANCHOR.finditer(token.content)
    ]
    if anchors != [entry["id"] for entry in entries] or anchors != _ANCHOR.findall(
        bibliography
    ):
        counts["书目锚点无法渲染"] += 1
        return markdown, None, None, counts
    if any(href.startswith("ref.md#") for href in _hrefs(body)):
        counts["正文已有书目跳转，无法绑定"] += 1
        return markdown, None, None, counts

    edits = []
    for candidate in evidence.candidates(counts):
        position = _one(body, candidate.block)
        if position is None:
            counts["最终正文对齐失败"] += 1
            continue
        start, end = position + candidate.start, position + candidate.end
        members = [
            (left, right, _target(dest, source_entries))
            for left, right, dest in candidate.members
        ]
        if any(target is None for _, _, target in members):
            counts["整组书目目标无法核实"] += 1
            continue
        edits.append((start, end, candidate, members))

    edits.sort(key=lambda edit: edit[:2])
    output = []
    mentions = []
    cursor = offset = 0
    furthest_previous_end = 0
    for index, (start, end, candidate, members) in enumerate(edits):
        overlap = start < furthest_previous_end or (
            index + 1 < len(edits) and edits[index + 1][0] < end
        )
        furthest_previous_end = max(furthest_previous_end, end)
        if overlap:
            counts["最终正文对齐失败"] += 1
            continue
        fragment = _render_group(body[start:end], members)
        between = body[cursor:start]
        mention_start = offset + len(between)
        offset = mention_start + len(fragment)
        output.extend((between, fragment))
        cursor = end
        mentions.append(
            dict(
                id=f"mention-{candidate.page + 1}-{start}",
                start=mention_start,
                end=offset,
                text=fragment,
                target_ids=[target for _, _, target in members],
                evidence="pdf_link",
                pdf=dict(
                    page=candidate.page + 1,
                    rect=list(candidate.rect),
                    destinations=[
                        dict(page=dest.page + 1, point=list(dest.point), name=dest.name)
                        for _, _, dest in candidate.members
                    ],
                ),
            )
        )
    output.append(body[cursor:])
    linked = "".join(output)
    expected = [
        f"ref.md#{target}" for mention in mentions for target in mention["target_ids"]
    ]
    inline_mismatch = any(
        _hrefs(mention["text"], inline=True)
        != [f"ref.md#{target}" for target in mention["target_ids"]]
        for mention in mentions
    )
    if (
        inline_mismatch
        or [href for href in _hrefs(linked) if href.startswith("ref.md#")] != expected
    ):
        counts["最终 Markdown 未按预期渲染"] += len(mentions)
        linked, mentions = body, []
    counts["书目条目"] = len(entries)
    counts["已核实引文组"] = len(mentions)
    manifest = dict(
        schema_version=1,
        source=dict(kind="pdf", version=None, sha256=evidence.source_hash),
        producer=dict(name="mineru-parser", version=__version__),
        body_sha256=_digest(linked),
        bibliography_sha256=_digest(bibliography),
        references=entries,
        mentions=mentions,
    )
    return linked, bibliography, manifest, counts
