"""Pure-stdlib Chinese academic export parser (CNKI / Wanfang / VIP: RefWorks, EndNote, NoteExpress, RIS)."""

from __future__ import annotations

import re
from typing import Any

SUPPORTED_FORMATS = ("refworks", "endnote", "noteexpress", "ris")

_BOMS: tuple[tuple[bytes, str], ...] = (
    (b"\xff\xfe\x00\x00", "utf-32"),
    (b"\x00\x00\xfe\xff", "utf-32"),
    (b"\xef\xbb\xbf", "utf-8-sig"),
    (b"\xff\xfe", "utf-16"),
    (b"\xfe\xff", "utf-16"),
)

_RIS_LINE = re.compile(r"^([A-Z][A-Z0-9])\s+-\s?(.*)$")
_REFWORKS_LINE = re.compile(r"^([A-Z][A-Z0-9])(?:[ \t]+(.*))?$")
_PERCENT_LINE = re.compile(r"^%([0-9A-Za-z@])(?:[ \t]+(.*))?$")
_CJK_CONTIGUOUS = re.compile(r"[\u3001-\u303f\u3400-\u9fff\uff01-\uff0f\U00020000-\U000323af]{2}")
_AUTHOR_SPLIT = re.compile(r"[;；]")
_KW_SPLIT = re.compile(r"[;；,]")
_YEAR_RE = re.compile(r"\d{4}")


def decode_export_bytes(data: bytes) -> tuple[str, str, str]:
    """Decode bytes using BOM -> strict UTF-8 -> strict GB18030 fallback."""
    if not isinstance(data, (bytes, bytearray)):
        raise ValueError(f"Expected bytes, got {type(data).__name__}")
    raw = bytes(data)
    for bom, enc in _BOMS:
        if raw.startswith(bom):
            try:
                return raw.decode(enc), enc, "bom"
            except UnicodeDecodeError as exc:
                raise ValueError(f"Failed to decode with BOM encoding {enc}: {exc}") from exc
    if b"\x00" in raw:
        raise ValueError("Binary file rejected (contains NUL bytes without UTF-16/32 BOM)")
    if not raw:
        return "", "utf-8", "empty"
    try:
        text = raw.decode("utf-8", errors="strict")
        confidence = "ascii-subset" if raw.isascii() else "strict-multibyte"
        return text, "utf-8", confidence
    except UnicodeDecodeError as utf_exc:
        try:
            text_gb = raw.decode("gb18030", errors="strict")
            return text_gb, "gb18030", "fallback-guess"
        except UnicodeDecodeError as gb_exc:
            raise ValueError(
                "无法按 UTF-8 或 GB18030/GBK 解码该文件；请确认文件未损坏并在编辑器中另存为 UTF-8 后重试。"
                f" (utf8={utf_exc}; gb18030={gb_exc})"
            ) from gb_exc


def detect_export_format(text: str) -> str:
    """Detect export dialect from the first 60 non-empty lines."""
    head = [ln for ln in text.replace("\ufeff", "").splitlines()[:60] if ln.strip()]
    ris = sum(1 for ln in head if _RIS_LINE.match(ln))
    pct = sum(1 for ln in head if _PERCENT_LINE.match(ln))
    rtw = sum(1 for ln in head if _REFWORKS_LINE.match(ln))
    has_ty = any(ln.startswith("TY") and _RIS_LINE.match(ln) for ln in head)
    has_rt = any(ln.startswith("RT") and _REFWORKS_LINE.match(ln) for ln in head)
    if has_ty and ris >= pct:
        return "ris"
    if pct > 0 and pct >= rtw:
        return "endnote"
    if has_rt:
        return "refworks"
    return ""


def _join_continuation(prev: str, cont: str) -> str:
    left = prev.rstrip()
    right = cont.strip()
    if not left:
        return right
    if not right:
        return left
    adjacent_cjk = _CJK_CONTIGUOUS.fullmatch(left[-1:] + right[:1])
    return left + ("" if adjacent_cjk else " ") + right


def _split_blocks(text: str, fmt: str) -> list[dict[str, list[str]]]:
    line_re = _RIS_LINE if fmt == "ris" else _REFWORKS_LINE
    start_tag = "TY" if fmt == "ris" else "RT"
    blocks: list[dict[str, list[str]]] = []
    fields: dict[str, list[str]] = {}
    last_tag: str | None = None

    def flush() -> None:
        nonlocal fields, last_tag
        if fields:
            blocks.append(fields)
        fields, last_tag = {}, None

    for raw_line in text.splitlines():
        body = raw_line.rstrip("\r")
        if not body.strip():
            if fmt == "ris":
                continue
            flush()
            continue
        match = line_re.match(body)
        if match is None:
            if last_tag is not None and fields:
                fields[last_tag][-1] = _join_continuation(fields[last_tag][-1], body)
            continue
        tag, value = match.group(1), (match.group(2) or "").strip()
        if tag == start_tag and fields:
            flush()
        if fmt == "ris" and tag == "ER":
            flush()
            continue
        fields.setdefault(tag, []).append(value)
        last_tag = tag
    flush()
    return blocks


def _split_percent(text: str) -> list[dict[str, list[str]]]:
    """Split EndNote / NoteExpress % records while supporting indented multi-line continuations."""
    blocks: list[dict[str, list[str]]] = []
    fields: dict[str, list[str]] = {}
    last_tag: str | None = None
    lines = text.splitlines()

    def flush() -> None:
        nonlocal fields, last_tag
        if fields:
            blocks.append(fields)
        fields, last_tag = {}, None

    for idx, raw_line in enumerate(lines):
        body = raw_line.rstrip("\r")
        if not body.strip():
            following = lines[idx + 1] if idx + 1 < len(lines) else ""
            if last_tag and following.startswith((" ", "\t")) and following.strip() and not following.lstrip().startswith("%"):
                continue
            flush()
            continue
        match = _PERCENT_LINE.fullmatch(body)
        if match:
            tag, value = match.group(1), (match.group(2) or "").strip()
            if tag == "0" and fields:
                flush()
            fields.setdefault(tag, []).append(value)
            last_tag = tag
            continue
        stripped = body.strip()
        if last_tag and body.startswith((" ", "\t")) and not stripped.startswith("%"):
            fields[last_tag][-1] = _join_continuation(fields[last_tag][-1], stripped)
            continue
        last_tag = None
    flush()
    return blocks


def _values(fields: dict[str, list[str]], tag: str) -> list[str]:
    return [v.replace("\ufeff", "").strip() for v in fields.get(tag, []) if v.replace("\ufeff", "").strip()]


def _first(fields: dict[str, list[str]], tags: tuple[str, ...]) -> str:
    for tag in tags:
        vals = _values(fields, tag)
        if vals:
            return vals[0]
    return ""


def _authors(fields: dict[str, list[str]], tags: tuple[str, ...]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for tag in tags:
        for chunk in _values(fields, tag):
            for part in _AUTHOR_SPLIT.split(chunk):
                name = part.strip()
                if name and name not in seen:
                    seen.add(name)
                    out.append(name)
    return out


def _keywords(fields: dict[str, list[str]], tags: tuple[str, ...]) -> str:
    items: list[str] = []
    for tag in tags:
        for chunk in _values(fields, tag):
            for part in _KW_SPLIT.split(chunk):
                kw = part.strip()
                if kw and kw not in items:
                    items.append(kw)
    return "; ".join(items)


def _year(fields: dict[str, list[str]], tags: tuple[str, ...]) -> str:
    raw = _first(fields, tags)
    if not raw:
        return ""
    match = _YEAR_RE.search(raw)
    return match.group(0) if match else raw[:4]


def _abstract(fields: dict[str, list[str]], tags: tuple[str, ...]) -> str:
    for tag in tags:
        vals = _values(fields, tag)
        if vals:
            return "\n".join(vals)
    return ""


def _pages_sp_ep(fields: dict[str, list[str]]) -> str:
    start = _first(fields, ("SP",))
    end = _first(fields, ("EP",))
    if start:
        return f"{start}-{end}" if end else start
    return _first(fields, ("PG",))


def _map_refworks(fields: dict[str, list[str]]) -> dict[str, Any]:
    return {
        "title": _first(fields, ("T1", "T0")),
        "journal": _first(fields, ("JF", "JO", "T2")),
        "authors": _authors(fields, ("A1",)),
        "year": _year(fields, ("YR", "FD")),
        "volume": _first(fields, ("VO",)),
        "issue": _first(fields, ("IS",)),
        "pages": _pages_sp_ep(fields),
        "doi": _first(fields, ("DO",)),
        "abstract": _abstract(fields, ("AB",)),
        "keywords": _keywords(fields, ("K1",)),
        "type": _first(fields, ("RT",)),
        "url": _first(fields, ("UL", "UR")),
    }


def _map_percent(fields: dict[str, list[str]]) -> dict[str, Any]:
    return {
        "title": _first(fields, ("T",)),
        "journal": _first(fields, ("J", "B")),
        "authors": _authors(fields, ("A",)),
        "year": _year(fields, ("D",)),
        "volume": _first(fields, ("V",)),
        "issue": _first(fields, ("N",)),
        "pages": _first(fields, ("P",)),
        "doi": _first(fields, ("R",)),
        "abstract": _abstract(fields, ("X",)),
        "keywords": _keywords(fields, ("K",)),
        "type": _first(fields, ("0",)),
        "url": _first(fields, ("U",)),
    }


def _map_ris(fields: dict[str, list[str]]) -> dict[str, Any]:
    return {
        "title": _first(fields, ("TI", "T1")),
        "journal": _first(fields, ("JO", "JF", "T2")),
        "authors": _authors(fields, ("AU", "A1")),
        "year": _year(fields, ("PY", "Y1")),
        "volume": _first(fields, ("VL",)),
        "issue": _first(fields, ("IS",)),
        "pages": _pages_sp_ep(fields),
        "doi": _first(fields, ("DO",)),
        "abstract": _abstract(fields, ("AB", "N2")),
        "keywords": _keywords(fields, ("KW",)),
        "type": _first(fields, ("TY",)),
        "url": _first(fields, ("UR",)),
    }


_MAPPERS = {
    "refworks": _map_refworks,
    "endnote": _map_percent,
    "noteexpress": _map_percent,
    "ris": _map_ris,
}


def parse_export_text(text: str, fmt: str | None = None) -> tuple[str, list[dict[str, Any]], list[str]]:
    """Parse decoded export text into `(format, records, warnings)`."""
    clean_text = text.replace("\ufeff", "")
    detected = detect_export_format(clean_text)
    chosen = fmt if fmt and fmt != "auto" else detected
    if not chosen:
        raise ValueError(
            "无法识别导出格式。请在知网/万方/维普选择 RefWorks、EndNote、NoteExpress 或 RIS 格式重新导出。"
        )
    if chosen not in SUPPORTED_FORMATS:
        raise ValueError(f"Unsupported export format: {chosen}")
    blocks = _split_percent(clean_text) if chosen in ("endnote", "noteexpress") else _split_blocks(clean_text, chosen)
    mapper = _MAPPERS[chosen]
    records: list[dict[str, Any]] = []
    warnings: list[str] = []
    for idx, fields in enumerate(blocks, 1):
        rec = mapper(fields)
        if not rec["title"]:
            warnings.append(f"Record #{idx}: skipped because title is missing")
            continue
        records.append(rec)
    return chosen, records, warnings


def parse_export_bytes(data: bytes, fmt: str | None = None) -> dict[str, Any]:
    """Decode raw export bytes (UTF-8/16/32 or GB18030) and parse records."""
    text, encoding, confidence = decode_export_bytes(data)
    if not text.strip():
        raise ValueError("导出文件为空。")
    chosen, records, warnings = parse_export_text(text, fmt)
    if confidence == "fallback-guess":
        warnings.insert(0, "W_ENCODING_GUESS: UTF-8 解码失败，已按 GB18030/GBK 解码；请核对生僻字是否正常。")
    return {
        "format": chosen,
        "encoding": encoding,
        "encoding_confidence": confidence,
        "records": records,
        "warnings": warnings,
    }
