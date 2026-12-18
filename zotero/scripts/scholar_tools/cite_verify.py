"""Draft citation, bibliography, and Crossref DOI verifier (pure Python stdlib)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

from .docx_writer import REFERENCE_ENTRY, _atx_heading, _fenced_lines
from .formats import _clean, format_gbt7714, record_to_gbt_input

_INLINE_NUM = re.compile(r"\[(\d{1,8}(?:\s*[,，;；–—-]\s*\d{1,8})*)\](?!\()")
_INLINE_CODE = re.compile(r"(?<!\\)`[^`\n]*`")
_PANDOC_CITE = re.compile(r"\[([^\]]*@[^\]\n]+)\](?!\()")
_PANDOC_KEY = re.compile(r"@([A-Za-z0-9_.:-]+)")
_LATEX_CITE = re.compile(r"\\cite[a-zA-Z*]*\s*(?:\[[^\]]*\]\s*)*\{([^}]+)\}")
_BIB_KEY = re.compile(r"@\w+\s*\{\s*([^,\s]+)\s*,")
_DOI_URL = r"https?://(?:dx\.)?doi\.org/"
_DOI_RE = re.compile(
    rf"(?:(?P<open>[(（])[ \t]*(?:doi[:：][ \t]*)?(?:{_DOI_URL})?)?"
    r"(?<![A-Za-z0-9])(?P<doi>10\.\d{4,9}/[^\s<>\[\]{}，。；]+)",
    re.IGNORECASE,
)
_DOI_TRAILER = re.compile(
    rf"(?:[.。][ \t]*|[ \t]+)(?:doi[:：][ \t]*(?:{_DOI_URL})?|(?:\[[^\]\n]+\]\()?<?{_DOI_URL})(?=10\.\d{{4,9}}/)",
    re.IGNORECASE,
)
_REFERENCE_TYPE = re.compile(r"\[(?:J|M|C|D|R|S|P|N|G|DB|CP|EB|A|Z)(?:/OL)?\](?=[ \t.。]|$)", re.IGNORECASE)
_REF_TITLES = {"参考文献", "references", "bibliography"}
_RETRY_STATUS = {408, 429, 500, 502, 503, 504}
_MAX_BYTES = 4 * 1024 * 1024


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(_NoRedirect())


def _normalize_title(value: Any) -> str:
    text = str(value or "").lower()
    text = re.sub(r"[^0-9a-z\u4e00-\u9fff]+", " ", text)
    return " ".join(text.split())


def _normalize_doi(raw: Any) -> str:
    doi = str(raw or "").strip().lower()
    for prefix in ("https://doi.org/", "http://doi.org/", "https://dx.doi.org/", "doi:"):
        if doi.startswith(prefix):
            doi = doi[len(prefix) :]
    return doi


def _mask(text: str) -> str:
    return re.sub(r"[^\n]", " ", text)


def _without_inline_code(text: str) -> str:
    return _INLINE_CODE.sub(lambda m: _mask(m[0]), text)


def _unescape(text: str) -> str:
    return re.sub(r"\\([\\`*_\[\]#|<>])", r"\1", text)


def _doi_token(match: re.Match[str]) -> str:
    token = match.group("doi")
    opener = match.group("open")
    if opener is not None:
        closer = ")" if opener == "(" else "）"
        depth = 0
        for pos, ch in enumerate(token):
            if ch == closer and depth == 0:
                return token[:pos]
            if ch == opener:
                depth += 1
            elif ch == closer:
                depth -= 1
    return token.rstrip(".,;:。")


def extract_dois(text: str) -> list[str]:
    found: list[str] = []
    seen: set[str] = set()
    for match in _DOI_RE.finditer(text):
        doi = _normalize_doi(_doi_token(match))
        if doi and doi not in seen:
            seen.add(doi)
            found.append(doi)
    return found


def _split_bibliographies(text: str) -> tuple[str, list[tuple[int, str]], list[dict[str, Any]], bool]:
    body: list[str] = []
    entries: list[tuple[int, str]] = []
    malformed: list[dict[str, Any]] = []
    active_level: int | None = None
    has_bibliography = False
    for line_no, (line, role) in enumerate(_fenced_lines(text), 1):
        if role != "normal":
            body.append(_mask(line))
            continue
        content = line.removesuffix("\n")
        heading = _atx_heading(content)
        if heading:
            level, title = heading
            if title.casefold() in _REF_TITLES:
                active_level = level
                has_bibliography = True
                body.append(_mask(line))
                continue
            if active_level is not None and level <= active_level:
                active_level = None
        if active_level is None:
            body.append(line)
            continue
        visible = _without_inline_code(content)
        match = REFERENCE_ENTRY.fullmatch(visible)
        if match:
            entries.append((int(match[1]), match[2]))
        elif visible.strip():
            malformed.append({"line": line_no, "reason": "invalid_reference_format", "text": visible.strip()[:120]})
        body.append(_mask(line))
    return "".join(body), entries, malformed, has_bibliography


def _expand_numbers(group: str) -> list[int | None]:
    out: list[int | None] = []
    for item in re.split(r"[,，;；]", group):
        ends = re.split(r"[–—-]", item.strip())
        if not ends[0].strip().isdigit():
            out.append(None)
            continue
        start = int(ends[0].strip())
        if len(ends) == 1:
            out.append(start)
        elif len(ends) == 2 and ends[1].strip().isdigit() and 0 <= int(ends[1].strip()) - start <= 499:
            out.extend(range(start, int(ends[1].strip()) + 1))
        else:
            out.append(None)
    return out


def _reference_title_matches(body: str, paper: dict[str, Any]) -> bool:
    title = _normalize_title(paper.get("title"))
    if not title:
        return True
    cleaned_body = _normalize_title(body)
    if cleaned_body == title or title in cleaned_body:
        return True
    for trailer in _DOI_TRAILER.finditer(body):
        if title in _normalize_title(body[:trailer.start()]):
            return True
    for marker in _REFERENCE_TYPE.finditer(body):
        head = _normalize_title(body[:marker.start()])
        if title in head:
            return True
    return False


def _extract_entry_title_guess(body: str) -> str:
    work = body
    for marker in _REFERENCE_TYPE.finditer(work):
        work = work[:marker.start()]
        break
    parts = [p.strip() for p in re.split(r"\.\s+", work) if p.strip()]
    if len(parts) >= 2:
        return parts[-1]
    return work.strip()


def _load_cache(cache_path: Path | None) -> dict[str, Any]:
    if cache_path is None or not cache_path.is_file():
        return {}
    try:
        data = json.loads(cache_path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _save_cache(cache_path: Path | None, cache: dict[str, Any]) -> None:
    if cache_path is None:
        return
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".dsh-doi-", dir=cache_path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            json.dump(cache, stream, ensure_ascii=False, indent=2)
            stream.write("\n")
        os.replace(temp, cache_path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def _fetch_crossref_doi(doi: str, *, mailto: str = "", timeout: float = 8.0) -> tuple[str, dict[str, Any]]:
    url = f"https://api.crossref.org/works/{urllib.parse.quote(doi, safe='/')}"
    ua = "dsh-zotero-skill/0.6 (+https://github.com/Eason-0712/dsh-zotero-skill)"
    if mailto:
        ua += f" (mailto:{mailto})"
    headers = {"Accept": "application/json", "User-Agent": ua}
    last_err = ""
    for attempt in range(2):
        req = urllib.request.Request(url, method="GET", headers=headers)
        try:
            with _OPENER.open(req, timeout=timeout) as resp:
                raw = resp.read(_MAX_BYTES + 1)
                if len(raw) > _MAX_BYTES:
                    return "error", {"error": "oversized_response"}
                payload = json.loads(raw.decode("utf-8", errors="replace"))
                msg = payload.get("message") if isinstance(payload, dict) else None
                if not isinstance(msg, dict):
                    return "error", {"error": "invalid_crossref_envelope"}
                titles = msg.get("title") or []
                return "verified", {
                    "doi": _normalize_doi(msg.get("DOI") or doi),
                    "title": str(titles[0]).strip() if titles else "",
                    "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
                }
        except urllib.error.HTTPError as exc:
            status = exc.code
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
            exc.close()
            if status == 404:
                return "not_found", {"status": 404, "checked_at": time.strftime("%Y-%m-%dT%H:%M:%S")}
            last_err = f"HTTP {status}"
            if status in _RETRY_STATUS and attempt == 0:
                delay = 0.5
                if retry_after and str(retry_after).strip().isdigit():
                    delay = min(5.0, max(0.5, float(retry_after)))
                time.sleep(delay)
                continue
            return "error", {"status": status, "error": last_err}
        except (urllib.error.URLError, TimeoutError, OSError, json.JSONDecodeError) as exc:
            last_err = str(exc)
            if attempt == 0:
                time.sleep(0.3)
                continue
            return "error", {"error": last_err}
    return "error", {"error": last_err}


def verify_draft_citations(
    text: str,
    *,
    zotero_items: list[dict[str, Any]] | None = None,
    bib_text: str | None = None,
    online: bool = False,
    mailto: str = "",
    cache_path: Path | None = None,
) -> dict[str, Any]:
    """Verify inline citations, bibliography consistency, BibTeX keys, and optional Crossref DOIs."""
    normalized_text = text.replace("\r\n", "\n").replace("\r", "\n")
    body, entries, malformed, has_bibliography = _split_bibliographies(normalized_text)
    scan = _without_inline_code(body)

    issues: list[dict[str, Any]] = list(malformed)

    # 1. Inline numbered citations vs bibliography entries
    cited_numbers: list[int] = []
    seen_cited: set[int] = set()
    for match in _INLINE_NUM.finditer(scan):
        start = match.start()
        slashes = 0
        cursor = start - 1
        while cursor >= 0 and scan[cursor] == "\\":
            slashes += 1
            cursor -= 1
        if slashes % 2 == 1:
            continue
        for num in _expand_numbers(match.group(1)):
            if num is None:
                issues.append({"kind": "invalid_reference_range", "detail": match.group(0)})
            elif num not in seen_cited:
                seen_cited.add(num)
                cited_numbers.append(num)

    bib_by_num: dict[int, str] = {}
    dup_nums: list[int] = []
    for num, raw_entry in entries:
        if num in bib_by_num:
            dup_nums.append(num)
            issues.append({"kind": "duplicate_reference_number", "number": num})
        else:
            bib_by_num[num] = _unescape(raw_entry)

    out_of_range = [n for n in cited_numbers if has_bibliography and n not in bib_by_num]
    for n in out_of_range:
        issues.append({"kind": "citation_out_of_range", "number": n})
    unused_refs = [n for n in sorted(bib_by_num) if n not in seen_cited]
    for n in unused_refs:
        issues.append({"kind": "unused_reference_entry", "number": n})

    # Match bibliography entries against Zotero library if available
    library_records = [record_to_gbt_input(item) for item in (zotero_items or [])]
    by_doi = {rec["doi"]: rec for rec in library_records if rec.get("doi")}
    by_title = {_normalize_title(rec["title"]): rec for rec in library_records if rec.get("title")}
    bib_matches: list[dict[str, Any]] = []
    entry_titles_by_doi: dict[str, str] = {}

    for num, entry_body in sorted(bib_by_num.items()):
        entry_dois = extract_dois(entry_body)
        guessed_title = _extract_entry_title_guess(entry_body)
        for d in entry_dois:
            if guessed_title:
                entry_titles_by_doi[d] = guessed_title
        if not library_records:
            continue
        matched = None
        status = "not_in_library"
        if entry_dois:
            for d in entry_dois:
                if d in by_doi:
                    matched = by_doi[d]
                    status = "matched_local" if _reference_title_matches(entry_body, matched) else "title_mismatch"
                    break
        if matched is None:
            norm_guess = _normalize_title(guessed_title)
            if norm_guess and norm_guess in by_title:
                matched = by_title[norm_guess]
                expected_doi = matched.get("doi") or ""
                if entry_dois and expected_doi and expected_doi not in entry_dois:
                    status = "doi_mismatch"
                else:
                    status = "matched_local"
            else:
                for title_norm, rec in by_title.items():
                    if title_norm and title_norm in _normalize_title(entry_body):
                        matched = rec
                        expected_doi = rec.get("doi") or ""
                        status = "doi_mismatch" if (entry_dois and expected_doi and expected_doi not in entry_dois) else "matched_local"
                        break
        if status in ("title_mismatch", "doi_mismatch", "not_in_library"):
            issues.append({"kind": status, "number": num, "entry": entry_body[:120]})
        bib_matches.append({"number": num, "status": status, "matched_title": matched["title"] if matched else None})

    # 2. Citekey checks (Pandoc [@key] and LaTeX \cite{key})
    cited_keys: list[str] = []
    seen_keys: set[str] = set()
    for match in _PANDOC_CITE.finditer(scan):
        for k in _PANDOC_KEY.findall(match.group(1)):
            if k not in seen_keys:
                seen_keys.add(k)
                cited_keys.append(k)
    for match in _LATEX_CITE.finditer(scan):
        for raw_k in match.group(1).split(","):
            k = raw_k.strip()
            if k and k not in seen_keys:
                seen_keys.add(k)
                cited_keys.append(k)

    bib_keys: set[str] = set()
    missing_bib_keys: list[str] = []
    unused_bib_keys: list[str] = []
    if bib_text is not None:
        bib_keys = set(_BIB_KEY.findall(bib_text))
        missing_bib_keys = [k for k in cited_keys if k not in bib_keys]
        unused_bib_keys = sorted(bib_keys - seen_keys)
        for k in missing_bib_keys:
            issues.append({"kind": "missing_bib_key", "key": k})

    # 3. DOI verification (draft + bib)
    all_dois = extract_dois(normalized_text + ("\n" + bib_text if bib_text else ""))
    doi_checks: list[dict[str, Any]] = []
    if online and all_dois:
        cache = _load_cache(cache_path)
        cache_dirty = False
        for doi in all_dois:
            state, info = _fetch_crossref_doi(doi, mailto=mailto)
            if state == "verified":
                cache[doi] = info
                cache_dirty = True
                row: dict[str, Any] = {"doi": doi, "status": "verified", "crossref_title": info.get("title", "")}
                local_guess = entry_titles_by_doi.get(doi)
                if local_guess and info.get("title"):
                    g_norm = _normalize_title(local_guess)
                    c_norm = _normalize_title(info["title"])
                    if g_norm and c_norm and g_norm != c_norm:
                        g_tokens = set(g_norm.split())
                        c_tokens = set(c_norm.split())
                        if g_tokens and c_tokens and len(g_tokens & c_tokens) == 0:
                            row["status"] = "metadata_mismatch"
                            issues.append({"kind": "doi_metadata_mismatch", "doi": doi, "crossref_title": info["title"]})
                doi_checks.append(row)
            elif state == "not_found":
                issues.append({"kind": "doi_not_found", "doi": doi})
                doi_checks.append({"doi": doi, "status": "not_found"})
            else:
                cached = cache.get(doi)
                if isinstance(cached, dict) and cached.get("title"):
                    doi_checks.append({"doi": doi, "status": "cached", "crossref_title": cached["title"], "checked_at": cached.get("checked_at")})
                else:
                    doi_checks.append({"doi": doi, "status": "unreachable", "error": info.get("error", "")})
        if cache_dirty:
            _save_cache(cache_path, cache)
    else:
        for doi in all_dois:
            doi_checks.append({"doi": doi, "status": "not_checked_offline"})

    return {
        "ok": len(issues) == 0,
        "summary": {
            "has_bibliography": has_bibliography,
            "bibliography_entries": len(bib_by_num),
            "cited_numbers": len(cited_numbers),
            "cited_keys": len(cited_keys),
            "dois_found": len(all_dois),
            "issues_count": len(issues),
        },
        "numbered": {
            "cited": cited_numbers,
            "out_of_range": out_of_range,
            "unused_references": unused_refs,
            "duplicate_numbers": dup_nums,
            "library_matches": bib_matches,
        },
        "citekeys": {
            "cited": cited_keys,
            "bib_keys_count": len(bib_keys),
            "missing_bib_keys": missing_bib_keys,
            "unused_bib_keys": unused_bib_keys,
        },
        "doi_checks": doi_checks,
        "issues": issues,
    }


def verify_markdown(report: dict[str, Any]) -> str:
    """Render a citation verification report as Markdown."""
    s = report["summary"]
    verdict = "通过（未发现阻断问题）" if report["ok"] else f"发现 {s['issues_count']} 项问题"
    lines = [
        "# 引用与文献核验报告",
        "",
        f"- 核验结论：{verdict}",
        f"- 编号引用：{s['cited_numbers']} 处 / 参考文献表：{s['bibliography_entries']} 条",
        f"- 引用键（LaTeX/Pandoc）：{s['cited_keys']} 个",
        f"- 发现 DOI：{s['dois_found']} 个",
        "",
    ]
    if report["issues"]:
        lines.extend(["## 发现的问题", ""])
        for issue in report["issues"]:
            detail = ", ".join(f"{k}={v}" for k, v in issue.items() if k != "kind")
            lines.append(f"- **{issue['kind']}**：{detail}")
        lines.append("")
    if report["doi_checks"]:
        lines.extend(["## DOI 状态", "", "| DOI | 状态 | Crossref 题名 |", "| --- | --- | --- |"])
        for row in report["doi_checks"]:
            title = str(row.get("crossref_title") or "").replace("|", "\\|")
            lines.append(f"| `{row['doi']}` | {row['status']} | {title} |")
        lines.append("")
    return "\n".join(lines)
