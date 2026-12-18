"""Pure-stdlib scholarly utilities adapted from ResearchPilot (CNKI/Wanfang/VIP, GB/T 7714, DOCX, citation verify)."""

from .cite_verify import extract_dois, verify_draft_citations, verify_markdown
from .cn_export import (
    SUPPORTED_FORMATS,
    decode_export_bytes,
    detect_export_format,
    parse_export_bytes,
    parse_export_text,
)
from .docx_writer import markdown_to_docx, validate_docx, write_docx
from .formats import format_gbt7714, record_to_gbt_input

__all__ = [
    "SUPPORTED_FORMATS",
    "decode_export_bytes",
    "detect_export_format",
    "extract_dois",
    "format_gbt7714",
    "markdown_to_docx",
    "parse_export_bytes",
    "parse_export_text",
    "record_to_gbt_input",
    "validate_docx",
    "verify_draft_citations",
    "verify_markdown",
    "write_docx",
]
