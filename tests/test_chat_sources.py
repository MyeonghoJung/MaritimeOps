"""Physical-page provenance, stable citation numbers, and deduplication."""

import hashlib
from pathlib import Path
import tempfile
import unittest

try:
    import pymupdf as fitz
except ImportError:
    import fitz

from src import chat_sources as sources


class SourcePageTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        path = self.root / "규정.pdf"
        self.first = "Only first page: service A."
        self.second = "Only second page: service B."
        with fitz.open() as doc:
            doc.new_page().insert_text((55, 70), self.first)
            doc.new_page().insert_text((55, 70), self.second)
            doc.new_page().draw_rect(fitz.Rect(60, 60, 160, 200))
            doc.save(path)
        self.digest = hashlib.sha256(path.read_bytes()).hexdigest()

    def hit(self, page, content, path="규정.pdf"):
        return dict(source=path, source_sha256=self.digest, page=page, content=content)

    def test_document_identity_locations_and_unknown_pages(self):
        hits = [
            self.hit(2, self.second), self.hit("01", self.first, "복사본.pdf"),
            self.hit(1, self.first), self.hit("1~2", "unknown"),
            dict(source="본편/규정.pdf", page=1), dict(source="부록/규정.pdf", page=1),
            dict(source="본편\\규정.pdf", page=3),
            {**self.hit(1, "other revision"), "source_sha256": "f" * 64},
        ]
        docs = sources.document_groups(hits)
        self.assertEqual(len(docs), 4)
        self.assertEqual(docs[0]["paths"], ["규정.pdf", "복사본.pdf"])
        self.assertEqual(docs[0]["pages"], [
            {"page": 1, "refs": [2, 3]}, {"page": 2, "refs": [1]}, {"page": None, "refs": [4]},
        ])
        self.assertEqual(docs[1]["pages"][-1]["refs"], [7])

    def test_click_uses_physical_page_and_retains_all_duplicate_citations(self):
        hits = [self.hit(1, self.first), self.hit(2, self.first),
                self.hit(2, self.second), self.hit("02", self.second)]
        view = sources.read_page(self.root, hits, 2)
        self.assertEqual(view["mode"], "pdf")
        self.assertEqual("".join(s["text"] for s in view["segments"]), self.second)
        self.assertEqual(view["segments"][0]["refs"], [3, 4])
        self.assertEqual(sources.read_page(self.root, hits, 1)["segments"][0]["text"], self.first)
        self.assertEqual(sources.read_page(self.root, hits, 4), view)

    def test_overlapping_passages_render_once_keep_exact_ref_spans(self):
        text = "A    B\nC D"
        parts = sources.marked_page(text, {"left": {"text": "A B C", "refs": [1]},
                                          "right": {"text": "C D", "refs": [7]}})
        self.assertEqual("".join(part["text"] for part in parts), text)
        self.assertEqual([p for p in parts if p["refs"] == [1, 7]], [{"text": "C", "refs": [1, 7]}])

    def test_missing_or_changed_original_never_substitutes_a_different_page(self):
        hits = [self.hit(1, "repeated"), self.hit(2, "repeated"),
                self.hit(2, "only second"), self.hit(2, "only   second")]
        (self.root / "규정.pdf").write_bytes(b"different revision")
        view = sources.read_page(self.root, hits, 2)
        self.assertFalse(view["pdf"])
        self.assertIn("판본", view["notice"])
        self.assertEqual(view["ambiguous"], [{"refs": [2], "other_pages": [1]}])
        self.assertEqual(view["fragments"], [{"refs": [3, 4], "text": "only second"}])
        (self.root / "규정.pdf").unlink()
        self.assertIn("찾을 수 없습니다", sources.read_page(self.root, hits, 2)["notice"])

    def test_alias_fallback_page_image_and_old_hit(self):
        hits = [self.hit(3, "", "missing-copy.pdf"), self.hit(1, self.first)]
        self.assertEqual(sources.read_page(self.root, hits, 1)["segments"], [])
        doc, page = sources.locate(hits, 1)
        path, stamp = sources.resolve_pdf(self.root, doc, self.digest)
        self.assertTrue(sources.page_image(path, stamp, page["page"]).startswith(b"\x89PNG"))
        hits = [dict(source="규정.pdf", page=2, content=self.second)]
        self.assertIn("판본 정보", sources.read_page(self.root, hits, 1)["notice"])
        self.assertEqual(sources.read_page(self.root, [self.hit(90, "old")], 1)["mode"], "index")
        self.assertEqual(sources.read_page(self.root, [self.hit(None, "old")], 1)["page"], None)
