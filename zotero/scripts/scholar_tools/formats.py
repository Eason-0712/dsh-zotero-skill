"""GB/T 7714-2015 bibliography formatter (pure Python stdlib)."""

from __future__ import annotations

import re
from typing import Any

_TYPES = {
    "article": "J",
    "journalarticle": "J",
    "jour": "J",
    "conferencepaper": "C",
    "conference": "C",
    "inproceedings": "C",
    "cpaper": "C",
    "book": "M",
    "booksection": "M",
    "bookchapter": "M",
    "incollection": "M",
    "thesis": "D",
    "dissertation": "D",
    "phdthesis": "D",
    "mastersthesis": "D",
    "report": "R",
    "techreport": "R",
    "standard": "S",
    "patent": "P",
    "webpage": "EB/OL",
    "preprint": "EB/OL",
}

_CJK_RE = re.compile(r"[\u3400-\u9fff]")


def _clean(value: Any) -> str:
    return " ".join(str(value).split()) if value is not None else ""


def _normalize_doi(raw: Any) -> str:
    doi = _clean(raw).lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "doi:"):
        if doi.startswith(prefix):
            doi = doi[len(prefix) :]
    return doi


def _extract_year(raw: Any) -> str:
    text = _clean(raw)
    if not text:
        return ""
    match = re.search(r"(\d{4})", text)
    return match.group(1) if match else ""


def _format_western_name(first_name: str, last_name: str) -> str:
    surname = _clean(last_name).upper()
    given = _clean(first_name)
    initials = "".join(part[0].upper() for part in re.findall(r"[^\W\d_]+", given) if part)
    return " ".join(part for part in (surname, initials) if part)


def _format_creator(creator: Any) -> str:
    if isinstance(creator, dict):
        single = _clean(creator.get("name"))
        if single:
            if _CJK_RE.search(single):
                return re.sub(r"\s+", "", single) if not re.search(r"[A-Za-z]", single) else single
            return single
        first = _clean(creator.get("firstName") or creator.get("given"))
        last = _clean(creator.get("lastName") or creator.get("family") or creator.get("surname"))
        if _CJK_RE.search(first + last):
            return f"{last}{first}"
        if last and re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿ'’ .-]+", last):
            return _format_western_name(first, last)
        return _clean(f"{first} {last}")

    raw = _clean(creator)
    if not raw:
        return ""
    if _CJK_RE.search(raw):
        return re.sub(r"\s+", "", raw) if not re.search(r"[A-Za-z]", raw) else raw
    if "," in raw:
        last, first = raw.split(",", 1)
        last = _clean(last)
        if re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿ'’ .-]+", last):
            return _format_western_name(first, last)
        return raw
    parts = raw.split()
    if len(parts) >= 2 and all(re.fullmatch(r"[A-Za-zÀ-ÖØ-öø-ÿ'’.-]+", p) for p in parts):
        if len(parts[-1]) <= 2 and parts[-1].isupper():
            # Already formatted as "SURNAME I"
            return f"{' '.join(parts[:-1]).upper()} {parts[-1]}"
        return _format_western_name(" ".join(parts[:-1]), parts[-1])
    return raw


def record_to_gbt_input(item_or_record: dict[str, Any]) -> dict[str, Any]:
    """Normalize a Zotero API item, CNKI record, or candidate dict for GB/T 7714 formatting."""
    data = item_or_record.get("data", item_or_record)
    creators = data.get("creators")
    if isinstance(creators, list) and creators:
        authors = creators
    else:
        authors = list(data.get("authors") or [])
    venue = (
        data.get("publicationTitle")
        or data.get("conferenceName")
        or data.get("proceedingsTitle")
        or data.get("bookTitle")
        or data.get("venue")
        or data.get("journal")
        or ""
    )
    year = _extract_year(data.get("date") or data.get("year") or data.get("published"))
    return {
        "title": _clean(data.get("title")),
        "authors": authors,
        "itemType": _clean(data.get("itemType") or data.get("type") or "journalArticle"),
        "venue": _clean(venue),
        "year": year,
        "volume": _clean(data.get("volume")),
        "issue": _clean(data.get("issue") or data.get("number")),
        "pages": _clean(data.get("pages")),
        "doi": _normalize_doi(data.get("DOI") or data.get("doi")),
        "url": _clean(data.get("url") or data.get("oa_url")),
    }


def format_gbt7714(item_or_record: dict[str, Any], index: int | None = None) -> str:
    """Format one bibliographic record according to GB/T 7714-2015."""
    rec = record_to_gbt_input(item_or_record)
    title = rec["title"].rstrip(".。")
    type_key = re.sub(r"[\s_-]+", "", rec["itemType"].casefold())
    kind = _TYPES.get(type_key, "Z")
    if kind == "EB/OL" and rec["venue"] and type_key == "preprint":
        kind = "J"

    formatted_authors = [_format_creator(c) for c in rec["authors"]]
    formatted_authors = [a for a in formatted_authors if a]
    has_cjk = bool(_CJK_RE.search(title + "".join(formatted_authors[:3])))
    if len(formatted_authors) > 3:
        shown = formatted_authors[:3] + ["等" if has_cjk else "et al."]
    else:
        shown = formatted_authors

    lead = (", ".join(shown).rstrip(".") + ". " if shown else "") + title
    result = f"{lead}[{kind}]."

    serial = rec["volume"] + (f"({rec['issue']})" if rec["issue"] else "")
    publication = ", ".join(part for part in (rec["venue"], rec["year"], serial) if part)
    if rec["pages"]:
        publication += (": " if publication else "") + rec["pages"]
    if publication:
        result += " " + publication.rstrip(".。") + "."
    if rec["doi"]:
        result += f" DOI: {rec['doi']}."
    if kind == "EB/OL" and rec["url"]:
        result += f" {rec['url']}."
    if index is not None:
        return f"[{index}] {result}"
    return result
