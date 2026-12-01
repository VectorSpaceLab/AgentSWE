"""Creation PDF translation: alignment digests are checked against the anchors' semantic text, not one extraction
order, character-assignment rule or OCR engine (stdlib unittest; skipped without PyMuPDF, the OCR cases also without a
working OCR, the Arabic case without Arabic shaping).

The public contract (input/02_interface_and_delivery.md) asks for the digest of the normalized semantic text that a
side's anchors represent and names no extraction order or OCR engine. check_alignment (benchmark/evaluator/
evidence_bundle.py, copied over both eval-template copies) accepts the digest of the box's text in geometric order
(as before), in the PDF's content order (rotated or vertical text, right-to-left lines), with only the characters
whose centre lies in the box (no glyphs of the neighbouring lines), in the displayed reading order of a rotated page,
or as the content stream draws it (combining marks kept), each also with Arabic presentation forms read as the
letters they shape. Where a side's text exists wholly or partly only as raster, the evaluator's OCR cannot reproduce
the declared digest deterministically, and an unresolved side without anchors has no box to check: such a mismatch is
recorded (digest_reproducible false) and is not an alignment defect. A wrong digest over native text is still a
defect."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import re
import sys
import tempfile
import unicodedata
import unittest
import warnings
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TASK = ROOT / "tasks" / "creation" / "scientific-pdf-translation"

try:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        import fitz  # noqa: F401
except ImportError:  # pragma: no cover - depends on the host
    fitz = None


def digest(text: str) -> str:
    return hashlib.sha256(re.sub(r"\s+", " ", unicodedata.normalize("NFC", text)).strip().encode()).hexdigest()


def load_reader():
    saved, sys.dont_write_bytecode = sys.dont_write_bytecode, True  # no bytecode in the task tree
    try:
        spec = importlib.util.spec_from_file_location("pdf_evidence_bundle_test", TASK / "benchmark" / "evaluator" / "evidence_bundle.py")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module
    finally:
        sys.dont_write_bytecode = saved


def text_box(page, needle: str) -> list[float]:
    spans = [s for b in page.get_text("dict")["blocks"] if b.get("type") == 0 for line in b["lines"]
             for s in line["spans"] if s["text"].strip() and s["text"].strip() in needle]
    x0, y0 = min(s["bbox"][0] for s in spans) - 2, min(s["bbox"][1] for s in spans) - 2
    x1, y1 = max(s["bbox"][2] for s in spans) + 2, max(s["bbox"][3] for s in spans) + 2
    w, h = page.rect.width, page.rect.height
    return [x0 / w, y0 / h, (x1 - x0) / w, (y1 - y0) / h]


@unittest.skipIf(fitz is None, "PyMuPDF is not installed")
class AlignmentDigest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.reader = load_reader()

    def build(self, scan: bool):
        source, target = fitz.open(), fitz.open()
        page = source.new_page(width=300, height=400)
        page.insert_text((40, 40), "Growth rate summary", fontsize=12)
        page.insert_text((150, 300), "Optical density", fontsize=12, rotate=90)
        out = target.new_page(width=300, height=400)
        out.insert_text((40, 40), "Wachstumsraten im Überblick", fontsize=12)
        out.insert_text((150, 300), "Optische Dichte", fontsize=12, rotate=90)
        boxes = {"title": text_box(page, "Growth rate summary"), "axis": text_box(page, "Optical density"),
                 "t_title": text_box(out, "Wachstumsraten im Überblick"), "t_axis": text_box(out, "Optische Dichte")}
        if scan:
            printed = fitz.open()
            line = printed.new_page(width=300, height=200)
            line.insert_text((20, 100), "RIVER OBSERVATORY BULLETIN | ARCHIVE COPY", fontsize=11)
            scanned = source.new_page(width=300, height=200)
            scanned.insert_image(scanned.rect, pixmap=line.get_pixmap(matrix=fitz.Matrix(3, 3)))
            translated = target.new_page(width=300, height=200)
            translated.insert_text((20, 100), "FLUSSOBSERVATORIUM BULLETIN | ARCHIVKOPIE", fontsize=11)
            boxes["scan"] = [0.03, 0.40, 0.94, 0.14]
            boxes["t_scan"] = text_box(translated, "FLUSSOBSERVATORIUM BULLETIN | ARCHIVKOPIE")
        source.save(self.root / "source.pdf")
        target.save(self.root / "translated.pdf")
        return boxes, len(source)

    def check(self, records, pages):
        alignment = {"schema_version": "1.0", "coordinate_system": "normalized_top_left", "digest_algorithm": "sha256",
                     "source_documents": [{"document_id": "source-1", "input_name": "source.pdf",
                                           "global_page_start": 1, "page_count": pages}],
                     "paragraphs": records}
        (self.root / "alignment.json").write_text(json.dumps(alignment))
        return self.reader.check_alignment(self.root / "alignment.json", [self.root / "source.pdf"], self.root / "translated.pdf")

    @staticmethod
    def record(rid, order, page, source_box, source_text, target_box, target_text, status="aligned"):
        return {"id": rid, "reading_order": order, "confidence": 0.9, "status": status,
                "source": {"text_digest": digest(source_text), "anchors": [{"document_id": "source-1", "page": page, "bbox": source_box}]},
                "target": {"text_digest": digest(target_text), "anchors": [{"page": page, "bbox": target_box}]}}

    def test_rotated_text_in_reading_order_matches(self):
        boxes, pages = self.build(scan=False)
        result = self.check([
            self.record("p-1", 1, 1, boxes["title"], "Growth rate summary", boxes["t_title"], "Wachstumsraten im Überblick"),
            self.record("p-2", 2, 1, boxes["axis"], "Optical density", boxes["t_axis"], "Optische Dichte"),
        ], pages)
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["functional"])
        axis = result["records"][1]
        self.assertEqual(axis["source"]["digest_serialization"], "content-order")
        self.assertEqual(axis["target"]["digest_serialization"], "content-order")
        self.assertEqual(result["records"][0]["source"]["digest_serialization"], "geometric")

    def test_wrong_digest_over_native_text_is_still_a_defect(self):
        boxes, pages = self.build(scan=False)
        result = self.check([
            self.record("p-1", 1, 1, boxes["title"], "Growth rate summary", boxes["t_title"], "Wachstumsraten"),
            self.record("p-2", 2, 1, boxes["axis"], "Optical densities", boxes["t_axis"], "Optische Dichte"),
        ], pages)
        self.assertFalse(result["functional"])
        self.assertIn("p-1 target: text digest mismatch", result["errors"])
        self.assertIn("p-2 source: text digest mismatch", result["errors"])
        self.assertEqual(result["digests_not_reproducible"], [])

    def test_raster_source_digest_is_recorded_not_a_defect(self):
        boxes, pages = self.build(scan=True)
        scan_page = fitz.open(self.root / "source.pdf")[1]
        try:
            scan_page.get_textpage_ocr(language="eng", dpi=180, full=True)
        except Exception as exc:  # pragma: no cover - depends on the host
            self.skipTest(f"no working OCR: {type(exc).__name__}")
        # The candidate's own reading of the scan; the evaluator's OCR words need not serialize it the same way.
        result = self.check([
            self.record("p-1", 1, 1, boxes["title"], "Growth rate summary", boxes["t_title"], "Wachstumsraten im Überblick"),
            self.record("p-2", 2, 2, boxes["scan"], "River Observatory Bulletin - Archive copy",
                        boxes["t_scan"], "FLUSSOBSERVATORIUM BULLETIN | ARCHIVKOPIE"),
        ], pages)
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["functional"])
        scan = result["records"][1]["source"]
        self.assertFalse(scan["digest_matches"])
        self.assertFalse(scan["digest_reproducible"])
        self.assertTrue(scan["anchors"][0]["extraction"].startswith("ocr"))
        self.assertTrue(scan["anchors"][0]["extracted_text"].strip())
        self.assertEqual(result["digests_not_reproducible"], ["p-2 source"])
        self.assertTrue(result["records"][1]["target"]["digest_reproducible"])

    def single(self, page_box, text, pages=1):
        """Alignment with one record whose target anchor is page_box on target page 1 and whose source is unresolved."""
        return self.check([{"id": "p-1", "reading_order": 1, "confidence": 0.5, "status": "unresolved",
                            "source": {"text_digest": digest(""), "anchors": []},
                            "target": {"text_digest": digest(text), "anchors": [{"page": 1, "bbox": page_box}]}}], pages)

    def write(self, target):
        source = fitz.open()
        source.new_page(width=300, height=200).insert_text((20, 40), "source", fontsize=11)
        source.save(self.root / "source.pdf")
        target.save(self.root / "translated.pdf")

    def test_neighbouring_line_glyphs_are_not_part_of_a_box(self):
        target = fitz.open()
        page = target.new_page(width=300, height=200)
        page.insert_htmlbox(fitz.Rect(20, 20, 200, 120),
                            '<p style="font-size:12pt;line-height:1.0">gggg yyyy pppp jjjj gggg yyyy pppp jjjj gggg yyyy pppp</p>')
        lines = [line for b in page.get_text("dict")["blocks"] if b["type"] == 0 for line in b["lines"]]
        second = fitz.Rect(lines[1]["bbox"])
        text = "".join(s["text"] for s in lines[1]["spans"])
        self.assertNotEqual(digest(page.get_text("text", clip=second, sort=True)), digest(text))  # the clip takes line 1 too
        self.write(target)
        box = [second.x0 / 300, second.y0 / 200, second.width / 300, second.height / 200]
        result = self.single(box, text)
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["records"][0]["target"]["digest_serialization"], "centred")
        self.assertIn("p-1 target: text digest mismatch", self.single(box, text + " gggg")["errors"])

    def test_rotated_page_row_in_displayed_reading_order(self):
        target = fitz.open()
        page = target.new_page(width=400, height=300)
        page.set_rotation(90)
        for text, x in (("q_ref", 120), ("Point", 30), ("Status", 220)):  # drawn out of reading order
            page.insert_text(fitz.Point(x, 60) * page.derotation_matrix, text, fontsize=11, rotate=90)
        self.write(target)
        box = [20 / 300, 45 / 400, 270 / 300, 21 / 400]  # displayed frame: 300 wide, 400 high
        result = self.single(box, "Point q_ref Status")
        self.assertEqual(result["errors"], [])
        self.assertEqual(result["records"][0]["target"]["digest_serialization"], "displayed-order")
        self.assertIn("p-1 target: text digest mismatch", self.single(box, "Point Status q_ref")["errors"])

    def test_arabic_presentation_forms_read_as_letters(self):
        target = fitz.open()
        page = target.new_page(width=300, height=200)
        page.insert_htmlbox(fitz.Rect(20, 20, 280, 80), '<p dir="rtl" style="font-size:14pt">ميزان طاقة ساعي</p>')
        extracted = page.get_text("text")
        if not any(0xFE70 <= ord(c) <= 0xFEFF for c in extracted):  # pragma: no cover - depends on the MuPDF build
            self.skipTest("this MuPDF build does not shape Arabic into presentation forms")
        self.assertEqual(self.reader.fold_presentation_forms("\ufec3\ufeae\ufe8d\ufe8b\ufed6"), "طرائق")
        self.write(target)
        result = self.single([0.05, 0.08, 0.9, 0.35], "ميزان طاقة ساعي")
        self.assertEqual(result["errors"], [])
        self.assertTrue(result["records"][0]["target"]["digest_serialization"].endswith("+arabic-letters"))
        self.assertIn("p-1 target: text digest mismatch", self.single([0.05, 0.08, 0.9, 0.35], "ميزان طاقة")["errors"])

    def test_box_with_raster_text_is_recorded_not_a_defect(self):
        target = fitz.open()
        page = target.new_page(width=400, height=200)
        printed = fitz.open()
        rows = printed.new_page(width=400, height=60)
        rows.insert_text((10, 20), "B1 0.083 0.141 0.244", fontsize=12)
        rows.insert_text((10, 45), "B2 0.081 0.137 0.230", fontsize=12)
        page.insert_image(fitz.Rect(20, 60, 420 - 20, 120), pixmap=rows.get_pixmap(matrix=fitz.Matrix(4, 4)))
        page.insert_text((30, 50), "Probe Tag 0 Tag 2 Tag 4", fontsize=12)  # native header above the raster rows
        try:
            page.get_textpage_ocr(language="eng", dpi=180, full=True)
        except Exception as exc:  # pragma: no cover - depends on the host
            self.skipTest(f"no working OCR: {type(exc).__name__}")
        self.write(target)
        table = [20 / 400, 35 / 200, 360 / 400, 90 / 200]
        full = "Probe Tag 0 Tag 2 Tag 4 B1 0.083 0.141 0.244 B2 0.081 0.137 0.230"
        result = self.single(table, full)
        self.assertEqual(result["errors"], [])
        side = result["records"][0]["target"]
        self.assertFalse(side["digest_reproducible"])
        self.assertIn("raster text", side["anchors"][0]["extraction"])
        self.assertEqual(result["digests_not_reproducible"], ["p-1 target"])
        header = [20 / 400, 35 / 200, 360 / 400, 20 / 200]  # the native header alone: still checked
        self.assertIn("p-1 target: text digest mismatch", self.single(header, "Probe Tag 0 Tag 2")["errors"])

    def test_unresolved_side_without_anchors(self):
        boxes, pages = self.build(scan=False)
        record = self.record("p-1", 1, 1, boxes["title"], "Growth rate summary", boxes["t_title"], "Wachstumsraten im Überblick",
                             status="unresolved")
        record["source"] = {"text_digest": digest("Growth rate summary"), "anchors": []}  # text recovered, no box
        result = self.check([record], pages)
        self.assertEqual(result["errors"], [])
        self.assertFalse(result["records"][0]["source"]["digest_reproducible"])
        record["status"] = "aligned"
        self.assertIn("p-1 source: no reliable anchors", self.check([record], pages)["errors"])

    def test_eval_template_copies_equal_the_evaluator(self):
        reader = (TASK / "benchmark" / "evaluator" / "evidence_bundle.py").read_bytes()
        for copy in ("solution", "tests"):
            self.assertEqual((TASK / "adapter" / "eval-template" / copy / "evidence_bundle.py").read_bytes(), reader, copy)


if __name__ == "__main__":
    unittest.main()
