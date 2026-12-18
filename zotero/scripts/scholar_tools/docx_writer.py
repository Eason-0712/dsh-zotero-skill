"""Zero-dependency OOXML (.docx) writer and validator adapted from ResearchPilot."""

from __future__ import annotations

from io import BytesIO, StringIO
import os
from pathlib import Path
import re
import tempfile
from xml.etree import ElementTree as ET
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

W = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
CONTENT = "http://schemas.openxmlformats.org/package/2006/content-types"
RELS = "http://schemas.openxmlformats.org/package/2006/relationships"
OFFICE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/"
PARTS = {
    "[Content_Types].xml",
    "_rels/.rels",
    "word/document.xml",
    "word/styles.xml",
    "word/numbering.xml",
    "word/_rels/document.xml.rels",
}
NS = {"w": W}
LIST_LEVELS = 3
REFERENCE_LEFT = 600
HANGING = 360
ET.register_namespace("w", W)

_FENCE = re.compile(r" {0,3}(`{3,}|~{3,})([^\n]*)")
_ATX = re.compile(r" {0,3}(#{1,6})(?:[ \t]+(.*))?")
_HEADING_END = re.compile(r"(?:^|[ \t]+)#+[ \t]*$")
_BIBLIOGRAPHY_TITLES = {"参考文献", "references", "bibliography", "已有文献的不足"}
_REF_TITLES = {"参考文献", "references", "bibliography"}
REFERENCE_ENTRY = re.compile(r"[ \t]*\[(\d{1,8})\][ \t]+(.+)")
_ITEM = re.compile(r"^(\s*)([-+*]|\d{1,8}[.)])\s+(.+)$")
_HTML_COMMENT = re.compile(r"^\s*<!--.*?-->\s*$")
_MD_LINK = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_INLINE_TOKEN = re.compile(r"(\*\*[^*\n]+?\*\*|`[^`\n]+`|\\([\\`*_\[\]#|<>]))")


def _node(parent: ET.Element, tag: str, **attrs: Any) -> ET.Element:
    qualified = {f"{{{W}}}{key}": str(value) for key, value in attrs.items()}
    return ET.SubElement(parent, f"{{{W}}}{tag}", qualified)


def _root(tag: str) -> ET.Element:
    return ET.Element(f"{{{W}}}{tag}")


def _xml(element: ET.Element) -> bytes:
    return b'<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n' + ET.tostring(element, encoding="utf-8")


def _fonts(run_props: ET.Element) -> None:
    _node(run_props, "rFonts", ascii="Times New Roman", hAnsi="Times New Roman", eastAsia="宋体")


def _styles() -> ET.Element:
    doc = _root("styles")
    default = _node(doc, "style", type="paragraph", default=1, styleId="Normal")
    _node(default, "name", val="Normal")
    _fonts(_node(default, "rPr"))
    for level, size in ((1, 36), (2, 30), (3, 26)):
        heading = _node(doc, "style", type="paragraph", styleId=f"Heading{level}")
        _node(heading, "name", val=f"heading {level}")
        _node(heading, "basedOn", val="Normal")
        _node(heading, "next", val="Normal")
        rules = _node(heading, "pPr")
        _node(rules, "keepNext")
        _node(rules, "outlineLvl", val=level - 1)
        run = _node(heading, "rPr")
        _fonts(run)
        _node(run, "b")
        _node(run, "sz", val=size)
    listing = _node(doc, "style", type="paragraph", styleId="ListParagraph")
    _node(listing, "name", val="List Paragraph")
    _node(listing, "basedOn", val="Normal")
    style = _node(doc, "style", type="table", styleId="TableGrid")
    _node(style, "name", val="Table Grid")
    borders = _node(_node(style, "tblPr"), "tblBorders")
    for side in ("top", "left", "bottom", "right", "insideH", "insideV"):
        _node(borders, side, val="single", sz=4, color="auto")
    return doc


def _numbering() -> ET.Element:
    doc = _root("numbering")
    for kind, definition in (("bullet", 1), ("ordered", 2), ("reference", 3)):
        abstract = _node(doc, "abstractNum", abstractNumId=definition)
        _node(abstract, "multiLevelType", val="singleLevel" if kind == "reference" else "multilevel")
        for index in range(1 if kind == "reference" else LIST_LEVELS):
            level = _node(abstract, "lvl", ilvl=index)
            _node(level, "start", val=1)
            _node(level, "numFmt", val="bullet" if kind == "bullet" else "decimal")
            if kind == "reference":
                _node(level, "suff", val="tab")
            label = "•◦▪"[index] if kind == "bullet" else f"%{index + 1}."
            _node(level, "lvlText", val="[%1]" if kind == "reference" else label)
            _node(level, "lvlJc", val="right" if kind == "reference" else "left")
            rules = _node(level, "pPr")
            if kind == "reference":
                _node(_node(rules, "tabs"), "tab", val="num", pos=REFERENCE_LEFT)
            left = REFERENCE_LEFT if kind == "reference" else (index + 1) * 420
            _node(rules, "ind", left=left, hanging=HANGING)
            _fonts(_node(level, "rPr"))
    return doc


def _instance(numbering: ET.Element, kind: str, start: int, level: int) -> int:
    number = len(numbering) - 2
    instance = _node(numbering, "num", numId=number)
    _node(instance, "abstractNumId", val={"bullet": 1, "ordered": 2, "reference": 3}[kind])
    if start != 1:
        _node(_node(instance, "lvlOverride", ilvl=level), "startOverride", val=start)
    return number


def _strip_links(text: str) -> str:
    return _MD_LINK.sub(r"\1", text)


def _inline_runs(text: str, *, table_cell: bool = False, force_bold: bool = False) -> list[tuple[str, bool]]:
    clean = _strip_links(text)
    if table_cell:
        clean = clean.replace(r"\|", "|")
    runs: list[tuple[str, bool]] = []
    pos = 0
    for match in _INLINE_TOKEN.finditer(clean):
        if match.start() > pos:
            runs.append((clean[pos:match.start()], force_bold))
        token = match.group(1)
        escaped = match.group(2)
        if escaped is not None:
            runs.append((escaped, force_bold))
        elif token.startswith("**") and token.endswith("**"):
            runs.append((token[2:-2], True))
        elif token.startswith("`") and token.endswith("`"):
            inner = token[1:-1]
            if table_cell:
                inner = inner.replace(r"\|", "|")
            runs.append((inner, force_bold))
        pos = match.end()
    if pos < len(clean):
        runs.append((clean[pos:], force_bold))
    return runs or [("", force_bold)]


def _paragraph(
    parent: ET.Element,
    text: str,
    *,
    style: str = "Normal",
    numbering: int | None = None,
    level: int = 0,
    reference: bool = False,
    bold: bool = False,
    quote: bool = False,
    literal: bool = False,
    table_cell: bool = False,
) -> None:
    paragraph = _node(parent, "p")
    rules = _node(paragraph, "pPr")
    _node(rules, "pStyle", val=style)
    if numbering is not None:
        number = _node(rules, "numPr")
        _node(number, "ilvl", val=level)
        _node(number, "numId", val=numbering)
    if reference:
        _node(rules, "ind", left=REFERENCE_LEFT, hanging=HANGING)
    elif quote:
        _node(rules, "ind", left=480)
    runs = [(text, bold)] if literal else _inline_runs(text, table_cell=table_cell, force_bold=bold)
    for chunk, is_bold in runs:
        run = _node(paragraph, "r")
        properties = _node(run, "rPr")
        _fonts(properties)
        if is_bold:
            _node(properties, "b")
        value = _node(run, "t")
        value.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
        value.text = chunk


def _cells(line: str) -> list[str]:
    return [cell.strip() for cell in re.split(r"(?<!\\)\|", line.strip()[1:-1])]


def _is_row(line: str) -> bool:
    stripped = line.strip()
    return stripped.startswith("|") and stripped.endswith("|") and len(stripped) >= 3


def _table(body: ET.Element, rows: list[list[str]]) -> None:
    table = _node(body, "tbl")
    properties = _node(table, "tblPr")
    _node(properties, "tblStyle", val="TableGrid")
    _node(properties, "tblW", w=0, type="auto")
    grid = _node(table, "tblGrid")
    columns = len(rows[0])
    width = max(600, 9000 // max(columns, 1))
    for _ in rows[0]:
        _node(grid, "gridCol", w=width)
    for i, row in enumerate(rows):
        tr = _node(table, "tr")
        if i == 0:
            _node(_node(tr, "trPr"), "tblHeader")
        for col_idx in range(columns):
            text = row[col_idx] if col_idx < len(row) else ""
            cell = _node(tr, "tc")
            _node(_node(cell, "tcPr"), "tcW", w=width, type="dxa")
            _paragraph(cell, text, bold=(i == 0), table_cell=True)


def _atx_heading(line: str) -> tuple[int, str] | None:
    match = _ATX.fullmatch(line)
    if match is None:
        return None
    return len(match[1]), _HEADING_END.sub("", match[2] or "").strip()


def _fenced_lines(text: str):
    opener = None
    for line in StringIO(text):
        match = _FENCE.fullmatch(line.removesuffix("\n"))
        if opener is None:
            if match and (match[1][0] == "~" or "`" not in match[2]):
                opener = match[1]
                yield line, "delimiter"
            else:
                yield line, "normal"
        elif match and match[1].startswith(opener) and not match[2].strip(" \t"):
            opener = None
            yield line, "delimiter"
        else:
            yield line, "literal"


def _document(markdown: str, numbering: ET.Element) -> ET.Element:
    doc = _root("document")
    body = _node(doc, "body")
    normalized = markdown.replace("\r\n", "\n").replace("\r", "\n")
    lines = [(line.removesuffix("\n"), role) for line, role in _fenced_lines(normalized)]
    bibliography_level: int | None = None
    ordered_ref: tuple[int, int] | None = None
    active_lists: dict[int, tuple[str, int]] = {}
    i = 0
    while i < len(lines):
        line, role = lines[i]
        i += 1
        if role != "normal":
            active_lists.clear()
            if role == "literal":
                _paragraph(body, line, literal=True)
            continue
        if not line.strip() or _HTML_COMMENT.match(line):
            continue
        heading = _atx_heading(line)
        if heading:
            level, title = heading
            if title.casefold() in _REF_TITLES:
                bibliography_level = level
                ordered_ref = None
            elif bibliography_level is not None and level <= bibliography_level:
                bibliography_level = None
                ordered_ref = None
            _paragraph(body, title, style=f"Heading{min(level, 3)}")
            active_lists.clear()
            continue
        if i < len(lines) and lines[i][1] == "normal" and _is_row(line) and _is_row(lines[i][0]):
            columns = _cells(line)
            divider = _cells(lines[i][0])
            if len(divider) == len(columns) and all(re.fullmatch(r":?-{3,}:?", item) for item in divider):
                rows = [columns]
                i += 1
                while i < len(lines) and lines[i][1] == "normal" and _is_row(lines[i][0]):
                    values = _cells(lines[i][0])
                    if len(values) != len(columns):
                        break
                    rows.append(values)
                    i += 1
                _table(body, rows)
                active_lists.clear()
                continue
        reference = REFERENCE_ENTRY.fullmatch(line) if bibliography_level is not None else None
        if reference:
            number = int(reference[1])
            if ordered_ref is None or ordered_ref[1] != number:
                ordered_ref = (_instance(numbering, "reference", number, 0), number)
            _paragraph(body, reference[2], style="ListParagraph", numbering=ordered_ref[0], reference=True)
            ordered_ref = (ordered_ref[0], number + 1)
            continue
        if line.lstrip().startswith(">"):
            active_lists.clear()
            quote_text = line.lstrip()[1:].lstrip()
            if quote_text:
                _paragraph(body, quote_text, quote=True)
            continue
        item = _ITEM.match(line)
        if item:
            indent = len(item[1].expandtabs(4))
            for deeper in [depth for depth in active_lists if depth > indent]:
                del active_lists[deeper]
            level = min(sum(depth < indent for depth in active_lists), LIST_LEVELS - 1)
            marker = item[2]
            ordered = marker[0].isdigit()
            kind = "ordered" if ordered else "bullet"
            delimiter = marker[-1]
            if indent not in active_lists or active_lists[indent][0] != delimiter:
                start = int(marker[:-1]) if ordered else 1
                active_lists[indent] = (delimiter, _instance(numbering, kind, start, level))
            _paragraph(body, item[3], style="ListParagraph", numbering=active_lists[indent][1], level=level)
            continue
        active_lists.clear()
        _paragraph(body, line)
    section = _node(body, "sectPr")
    _node(section, "pgSz", w=11906, h=16838)
    _node(section, "pgMar", top=1440, right=1440, bottom=1440, left=1440, header=720, footer=720, gutter=0)
    return doc


def _content_types() -> ET.Element:
    doc = ET.Element("Types", xmlns=CONTENT)
    ET.SubElement(doc, "Default", Extension="rels", ContentType="application/vnd.openxmlformats-package.relationships+xml")
    ET.SubElement(doc, "Default", Extension="xml", ContentType="application/xml")
    for name, kind in (("document", "document.main"), ("styles", "styles"), ("numbering", "numbering")):
        ET.SubElement(
            doc,
            "Override",
            PartName=f"/word/{name}.xml",
            ContentType=f"application/vnd.openxmlformats-officedocument.wordprocessingml.{kind}+xml",
        )
    return doc


def _relationships(*entries: tuple[str, str]) -> ET.Element:
    doc = ET.Element("Relationships", xmlns=RELS)
    for i, (kind, path) in enumerate(entries, 1):
        ET.SubElement(doc, "Relationship", Id=f"rId{i}", Type=OFFICE + kind, Target=path)
    return doc


def validate_docx(data: bytes) -> None:
    """Verify the generated OOXML package structure and internal references."""
    with ZipFile(BytesIO(data)) as package:
        if set(package.namelist()) != PARTS or len(package.namelist()) != len(PARTS) or package.testzip() is not None:
            raise ValueError("Invalid ZIP or OOXML parts")
        xml = {part: ET.fromstring(package.read(part)) for part in PARTS}
    document = xml["word/document.xml"]
    styles = xml["word/styles.xml"]
    numbering = xml["word/numbering.xml"]

    def values(element: ET.Element, pattern: str, attr: str) -> set[str | None]:
        return {item.get(f"{{{W}}}{attr}") for item in element.findall(pattern, NS)}

    style_refs = values(document, ".//w:pStyle", "val") | values(document, ".//w:tblStyle", "val")
    if not style_refs <= values(styles, "w:style", "styleId"):
        raise ValueError("Undefined Word style")
    if not values(document, ".//w:numId", "val") <= values(numbering, "w:num", "numId") or not values(
        numbering, "w:num/w:abstractNumId", "val"
    ) <= values(numbering, "w:abstractNum", "abstractNumId"):
        raise ValueError("Undefined Word numbering")
    part_names = {
        item.attrib["PartName"].lstrip("/")
        for item in xml["[Content_Types].xml"].findall(f"{{{CONTENT}}}Override")
    }
    if part_names != {"word/document.xml", "word/styles.xml", "word/numbering.xml"}:
        raise ValueError("Missing content type")
    for part, directory in (("_rels/.rels", ""), ("word/_rels/document.xml.rels", "word/")):
        targets = {directory + item.attrib["Target"] for item in xml[part].findall(f"{{{RELS}}}Relationship")}
        expected = {"word/styles.xml", "word/numbering.xml"} if directory else {"word/document.xml"}
        if targets != expected:
            raise ValueError("Invalid relationship target")


def markdown_to_docx(markdown_text: str) -> bytes:
    """Convert Markdown text into a validated OOXML .docx byte stream."""
    numbering = _numbering()
    parts = {
        "[Content_Types].xml": _content_types(),
        "_rels/.rels": _relationships(("officeDocument", "word/document.xml")),
        "word/document.xml": _document(markdown_text, numbering),
        "word/styles.xml": _styles(),
        "word/numbering.xml": numbering,
        "word/_rels/document.xml.rels": _relationships(("styles", "styles.xml"), ("numbering", "numbering.xml")),
    }
    out = BytesIO()
    with ZipFile(out, "w") as package:
        for part, element in parts.items():
            package.writestr(ZipInfo(part), _xml(element), compress_type=ZIP_DEFLATED)
    data = out.getvalue()
    validate_docx(data)
    return data


def write_docx(markdown_text: str, out_path: str | Path) -> Path:
    """Atomically write a validated .docx file from Markdown text."""
    target = Path(out_path).expanduser().resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    data = markdown_to_docx(markdown_text)
    fd, temp = tempfile.mkstemp(prefix=".dsh-docx-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(temp, target)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)
    return target
