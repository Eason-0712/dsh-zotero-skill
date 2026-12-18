"""Comprehensive tests for v0.6.0 bug fixes, optimizations, and ResearchPilot integrations."""

from __future__ import annotations

import contextlib
import csv
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch
import urllib.error
import zipfile

ROOT = Path(__file__).resolve().parents[1]
SCRIPTS = ROOT / "zotero" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))

SPEC = importlib.util.spec_from_file_location("zotero_v060_test", SCRIPTS / "zotero.py")
z = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = z
SPEC.loader.exec_module(z)

from scholar_tools import cite_verify, cn_export, docx_writer, formats
from paper_reader import evidence, jobs, matrix, pdf, storage as s

HAS_PDF_DEPS = all(
    importlib.util.find_spec(mod) is not None
    for mod in ("pdfplumber", "pypdf", "pypdfium2", "reportlab")
)


class TermAndTaxonomyTests(unittest.TestCase):
    def test_unspaced_chinese_english_terms_and_synonyms_match(self):
        terms = z.extract_terms("基于Transformer与EEGNet的SEED数据集脑电解码及知识蒸馏和图神经网络研究")
        self.assertIn("transformer", terms["methods"])
        self.assertIn("eegnet", terms["methods"])
        self.assertIn("distillation", terms["methods"])
        self.assertIn("gnn", terms["methods"])
        self.assertIn("SEED", terms["datasets"])

    def test_custom_taxonomy_and_explicit_item_tags_are_merged(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"ZOTERO_SKILL_CONFIG_DIR": temp}):
            Path(temp, "taxonomy.json").write_text(
                json.dumps({"methods": {"rag": ["retrieval-augmented generation", "检索增强"]}}, ensure_ascii=False),
                encoding="utf-8",
            )
            terms = z.extract_terms("面向医学问答的检索增强方法")
            self.assertIn("rag", terms["methods"])
            rec = z.record_from_item(
                {
                    "key": "IT1",
                    "version": 7,
                    "data": {
                        "title": "A medical study",
                        "tags": [{"tag": "method:causal-inference"}, {"tag": "auto:dataset:MIMIC-IV"}],
                    },
                }
            )
            self.assertIn("causal-inference", rec["methods"])
            self.assertIn("MIMIC-IV", rec["datasets"])
            self.assertEqual(rec["version"], 7)


class CliFlagsAndPaginationTests(unittest.TestCase):
    def test_find_accepts_oa_only_alias(self):
        parser = z.build_parser()
        args = parser.parse_args(["find", "eeg", "--oa-only"])
        self.assertTrue(args.oa)
        args2 = parser.parse_args(["find", "eeg", "--oa"])
        self.assertTrue(args2.oa)

    def test_all_collections_paginates_past_single_page(self):
        page1 = [{"key": f"C{i:03}", "data": {"name": f"Col{i}"}} for i in range(100)]
        page2 = [{"key": f"C{i:03}", "data": {"name": f"Col{i}"}} for i in range(100, 125)]

        def fake_api_get(path):
            if "start=0" in path:
                return page1
            if "start=100" in path:
                return page2
            return []

        with patch.object(z, "api_get", side_effect=fake_api_get):
            cols = z.all_collections()
        self.assertEqual(len(cols), 125)
        self.assertEqual(cols[-1]["key"], "C124")

    def test_selected_items_all_uses_high_default_limit(self):
        parser = z.build_parser()
        args = parser.parse_args(["dupes", "--all"])
        self.assertIsNone(args.limit)
        captured = []

        def fake_api_get(path):
            captured.append(path)
            return []

        with patch.object(z, "api_get", side_effect=fake_api_get):
            z.selected_items(args)
        self.assertTrue(captured)
        self.assertIn("limit=100", captured[0])


class OpenAlexAndBibtexTests(unittest.TestCase):
    def test_openalex_api_key_and_429_retry_with_retry_after(self):
        req_urls = []
        resp = MagicMock()
        resp.read.return_value = b'{"results": []}'
        resp.__enter__.return_value = resp

        err429 = urllib.error.HTTPError("https://api.openalex.org/works", 429, "Too Many Requests", {"Retry-After": "1"}, None)
        with patch.dict(os.environ, {"OPENALEX_API_KEY": "secret-key-123"}), \
             patch.object(z.urllib.request, "urlopen", side_effect=[err429, resp]) as mock_open, \
             patch.object(z.time, "sleep") as mock_sleep:
            def capture(req, timeout=10):
                req_urls.append(req.full_url)
                if len(req_urls) == 1:
                    raise err429
                return resp

            mock_open.side_effect = capture
            data = z.openalex_get("/works", {"search": "eeg"})
        self.assertEqual(data, {"results": []})
        self.assertIn("api_key=secret-key-123", req_urls[0])
        mock_sleep.assert_called_once_with(1.0)

    def test_frontier_preserves_last_run_when_openalex_fails_offline(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"ZOTERO_SKILL_CONFIG_DIR": temp}):
            z.save_frontier(
                {
                    "watches": {
                        "eeg": {
                            "queries": ["motor imagery"],
                            "days": 30,
                            "max": 5,
                            "include_preprints": False,
                            "last_run": "2026-10-01T08:00:00",
                        }
                    }
                }
            )
            out = io.StringIO()
            with patch.object(z, "openalex_get", return_value={"_error": "offline"}), \
                 patch.object(z, "request", return_value=z.Response(None, {}, "", "down")), \
                 contextlib.redirect_stdout(out):
                z.main(["frontier", "run", "eeg", "--since-last", "--json"])
            report = json.loads(out.getvalue())
            self.assertIn("warning", report["eeg"])
            saved = z.load_frontier()
            self.assertEqual(saved["watches"]["eeg"]["last_run"], "2026-10-01T08:00:00")

    def test_bibtex_key_unique_beyond_26_and_uses_embedded_ascii_word(self):
        cand = {
            "title": "基于深度学习的运动想象脑电解码综述",
            "authors": ["张三"],
            "published": "2025-01-01",
        }
        keys = [z.bibtex_key_for(cand, i) for i in range(100)]
        self.assertEqual(len(set(keys)), 100)
        self.assertTrue(all(k.isascii() for k in keys))
        mixed = {
            "title": "多尺度卷积Transformer的脑电情绪识别",
            "authors": ["赵六"],
            "published": "2024-01-01",
        }
        self.assertIn("transformer", z.bibtex_key_for(mixed, 0))


class CnExportFormatsDocxVerifyTests(unittest.TestCase):
    def test_gb18030_decoding_and_ris_parsing(self):
        gb_text = "RT Journal Article\nA1 张三\nT1 中文编码测试标题\nJF 计算机学报\nYR 2025\n"
        parsed = cn_export.parse_export_bytes(gb_text.encode("gb18030"))
        self.assertEqual(parsed["format"], "refworks")
        self.assertEqual(parsed["encoding"], "gb18030")
        self.assertTrue(any("W_ENCODING_GUESS" in w for w in parsed["warnings"]))
        self.assertEqual(parsed["records"][0]["title"], "中文编码测试标题")

        ris_text = "TY  - JOUR\nTI  - 基于注意力机制的脑电识别\nAU  - 李四\nJO  - 自动化学报\nPY  - 2024\nKW  - 脑电\nKW  - 注意力\nER  -\n"
        fmt, recs, _ = cn_export.parse_export_text(ris_text)
        self.assertEqual(fmt, "ris")
        self.assertEqual(recs[0]["keywords"], "脑电; 注意力")

        with self.assertRaises(ValueError):
            cn_export.decode_export_bytes(b"\x00\x01\x02")

    def test_noteexpress_indented_cjk_continuation(self):
        text = "%0 Journal Article\n%A 王五\n%T 基于图神经\n  网络的信号分析\n%J 电子学报\n%D 2024\n"
        recs = z.parse_endnote(text)
        self.assertEqual(recs[0]["title"], "基于图神经网络的信号分析")

    def test_gbt7714_formatting_and_cli_citations(self):
        cn_item = {
            "key": "CN01",
            "data": {
                "itemType": "journalArticle",
                "title": "基于Transformer的脑电解码",
                "creators": [
                    {"name": "张三"},
                    {"name": "李四"},
                    {"name": "王五"},
                    {"name": "赵六"},
                ],
                "publicationTitle": "计算机学报",
                "date": "2025",
                "volume": "48",
                "issue": "2",
                "pages": "100-112",
                "DOI": "10.1000/cn.2025",
            },
        }
        gbt_cn = formats.format_gbt7714(cn_item, index=1)
        self.assertEqual(
            gbt_cn,
            "[1] 张三, 李四, 王五, 等. 基于Transformer的脑电解码[J]. 计算机学报, 2025, 48(2): 100-112. DOI: 10.1000/cn.2025.",
        )

        en_item = {
            "title": "Attention Is All You Need",
            "authors": ["Ashish Vaswani", "Noam Shazeer", "Niki Parmar", "Jakob Uszkoreit"],
            "venue": "NeurIPS",
            "year": "2017",
            "itemType": "conferencePaper",
        }
        gbt_en = formats.format_gbt7714(en_item)
        self.assertIn("VASWANI A, SHAZEER N, PARMAR N, et al.", gbt_en)
        self.assertIn("[C].", gbt_en)

        out = io.StringIO()
        with patch.object(z, "fetch_all", return_value=[cn_item]), contextlib.redirect_stdout(out):
            z.main(["citations", "--style", "gbt7714", "--json"])
        rows = json.loads(out.getvalue())
        self.assertTrue(rows[0]["citation"].startswith("[1] 张三"))

    def test_docx_writer_produces_validated_ooxml(self):
        md_text = (
            "# 综述报告\n\n"
            "<!-- p1-b1 -->\n"
            "**原文报告** 参考 [第 1 页](zotero://open-pdf/library/items/ABCD1234?page=1)。\n\n"
            "> Exact quote from source.\n\n"
            "| 论文 | 方法 |\n| --- | --- |\n| Paper A | **CNN** |\n\n"
            "## 参考文献\n\n"
            "[1] 张三. 测试论文[J]. 计算机学报, 2025.\n"
        )
        with tempfile.TemporaryDirectory() as temp:
            out = docx_writer.write_docx(md_text, Path(temp) / "report.docx")
            self.assertTrue(out.is_file())
            with zipfile.ZipFile(out) as zf:
                doc_xml = zf.read("word/document.xml").decode("utf-8")
            self.assertIn("综述报告", doc_xml)
            self.assertIn("第 1 页", doc_xml)
            self.assertNotIn("zotero://open-pdf/", doc_xml)
            self.assertNotIn("p1-b1", doc_xml)

    def test_cite_verify_local_bib_and_mocked_crossref(self):
        draft = (
            "本文参考了早期工作 [1] 与不存在的引用 [9]，以及 [@valid2025; @missingkey]。\n\n"
            "## 参考文献\n\n"
            "[1] 张三. 合法论文[J]. 计算机学报, 2025. DOI: 10.1000/valid.\n"
            "[2] 李四. 虚假论文[J]. 未知期刊, 2025. DOI: 10.1000/fake404.\n"
        )
        bib = "@article{valid2025,\n  title = {合法论文},\n  doi = {10.1000/valid}\n}\n"
        zotero_items = [{"key": "Z1", "data": {"title": "合法论文", "DOI": "10.1000/valid"}}]

        def fake_fetch(doi, *, mailto="", timeout=8.0):
            if doi == "10.1000/valid":
                return "verified", {"doi": doi, "title": "合法论文", "checked_at": "2026-12-18T00:00:00"}
            return "not_found", {"status": 404}

        with tempfile.TemporaryDirectory() as temp, patch.object(cite_verify, "_fetch_crossref_doi", side_effect=fake_fetch):
            report = cite_verify.verify_draft_citations(
                draft,
                zotero_items=zotero_items,
                bib_text=bib,
                online=True,
                cache_path=Path(temp) / "doi-cache.json",
            )
        self.assertFalse(report["ok"])
        kinds = {issue["kind"] for issue in report["issues"]}
        self.assertIn("citation_out_of_range", kinds)
        self.assertIn("unused_reference_entry", kinds)
        self.assertIn("missing_bib_key", kinds)
        self.assertIn("doi_not_found", kinds)
        self.assertIn("not_in_library", kinds)


@unittest.skipUnless(HAS_PDF_DEPS, "Optional PDF packages not installed (install requirements-dev.txt)")
class ReaderUpgradeTests(unittest.TestCase):
    def test_dehyphenated_quote_ieee_references_and_inline_symbol_prose(self):
        from reportlab.pdfgen.canvas import Canvas

        with tempfile.TemporaryDirectory() as temp:
            source = Path(temp) / "paper.pdf"
            c = Canvas(str(source), pagesize=(600, 800))
            c.setFont("Helvetica", 11)
            c.drawString(40, 740, "We propose a trans-")
            c.drawString(40, 724, "former architecture for decoding.")
            c.drawString(40, 690, "Here x ∈ R^d is the latent vector and k ≤ N controls window length.")
            c.drawString(40, 650, "VII. REFERENCES")
            c.drawString(40, 630, "[1] A. Researcher, Sample paper, 2024.")
            c.save()

            doc = pdf.extract(source, ocr="off")
            first_block = doc["blocks"][0]
            self.assertTrue(pdf.quote_in_block(first_block, "propose a transformer architecture"))
            boxes = pdf.quote_boxes(first_block, "propose a transformer architecture")
            self.assertEqual(len(boxes), 2)

            prose_block = next(b for b in doc["blocks"] if "latent vector" in b["text"])
            self.assertEqual(prose_block["kind"], "text")
            self.assertTrue(prose_block["translate"])

            ref_block = next(b for b in doc["blocks"] if "Sample paper" in b["text"])
            self.assertEqual(ref_block["kind"], "reference")
            self.assertFalse(ref_block["translate"])

    def test_claim_hits_retained_when_fts_is_full_and_stale_lock_recovers(self):
        from reportlab.pdfgen.canvas import Canvas

        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, {"ZOTERO_SKILL_CONFIG_DIR": str(Path(temp) / "state")}):
            source = Path(temp) / "paper.pdf"
            c = Canvas(str(source), pagesize=(600, 800))
            c.setFont("Helvetica", 11)
            for i in range(10):
                c.drawString(40, 760 - i * 35, f"Block {i} describes adaptive baseline training protocol.")
            c.drawString(40, 380, "Final paragraph covers deployment quantization latency.")
            c.save()

            entry = {"item": {"key": "P1", "data": {"title": "Test", "itemType": "journalArticle"}}, "api_prefix": "/api/users/0"}
            options = s.settings({"outputs": ["notes", "docx"], "mode": "quick"})
            with patch.object(jobs, "local_pdf", return_value=("P1", "A1", source)):
                prep = jobs.prepare_one(z, entry, options, s.profile(""), SimpleNamespace(attachment=None, ocr="off"))
            job_id = prep["id"]
            directory, manifest = jobs.load(job_id)
            doc = s.read(manifest["document"])
            quant_block = next(b for b in doc["blocks"] if "quantization" in b["text"])
            result = {
                "source_hash": manifest["source_hash"],
                "translations": [],
                "claims": [
                    {
                        "id": "impl-1",
                        "category": "implementation",
                        "kind": "reported",
                        "statement": "采用量化方案优化推理延迟的部署条件。",
                        "evidence": [{"block_id": quant_block["id"], "quote": quant_block["text"]}],
                    }
                ],
                "missing": {
                    cat: "该示例文章未包含这一维度的完整信息。"
                    for cat in ("overview", "method", "experiment", "contribution", "limitation")
                },
            }
            jobs.accept(job_id, result)
            papers = evidence.snapshot([job_id])
            found, _ = evidence.retrieve(papers, "adaptive 量化", s.profile(""), limit=4)
            found_ids = [b["id"] for _, b in found]
            self.assertIn(quant_block["id"], found_ids)

            # Verify rich HTML Zotero note and DOCX export
            response = z.Response(200, {"Content-Type": "application/json"}, '{"successful":{"0":{"key":"NOTE9"}}}')
            with patch.object(z, "local_write", return_value=response) as mock_write:
                jobs.publish_note(z, job_id)
            note_html = mock_write.call_args.args[1][0]["note"]
            self.assertIn("<strong>原文报告</strong>", note_html)
            self.assertIn("<blockquote>", note_html)
            self.assertNotIn("<p></p>", note_html)

            exported = jobs.export(job_id, Path(temp) / "exports")
            self.assertTrue(any(p.endswith("notes.docx") for p in exported["files"]))

            # Verify matrix clean CSV + optional docx
            ctx_path = Path(temp) / "mctx.json"
            matrix.prepare([job_id], "", ["方法"], ctx_path)
            ctx = s.read(ctx_path)
            mres = {
                "fingerprint": ctx["fingerprint"],
                "rows": [
                    {
                        "job_id": job_id,
                        "cells": {"方法": {"status": "reported", "value": "量化推理", "claim_ids": ["impl-1"]}},
                    }
                ],
            }
            rendered = matrix.render(ctx, mres, Path(temp) / "cmp", docx=True)
            self.assertEqual(len(rendered["files"]), 4)
            with (Path(temp) / "cmp.csv").open(newline="", encoding="utf-8") as stream:
                rows = list(csv.reader(stream))
            self.assertNotIn("zotero://", rows[1][1])
            self.assertIn("(p.", rows[1][1])

            # Verify dead-PID stale lock recovery
            lock_dir = Path(temp) / "locktest"
            lock_dir.mkdir(parents=True, exist_ok=True)
            (lock_dir / ".reader.lock").write_text("99999999", encoding="ascii")
            with patch.object(s, "_pid_alive", return_value=False):
                with s.lock(lock_dir):
                    self.assertTrue((lock_dir / ".reader.lock").exists())
            self.assertFalse((lock_dir / ".reader.lock").exists())


if __name__ == "__main__":
    unittest.main()
