"""PDF receipts: read from their text, first 3 pages only, card numbers removed, no audit model."""

import asyncio
import io
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ.setdefault("SPREADSHEET_ID", "test-sheet")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from pypdf import PdfReader

import receipt_parser
from agents import auditor


def text_pdf(pages: list[list[str]]) -> bytes:
    """A minimal PDF with a real text layer, one list of lines per page."""
    objects = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines in pages:
        ops = "BT /F1 10 Tf 40 750 Td 14 TL " + " ".join(
            "(" + line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)") + ") Tj T*" for line in lines
        ) + " ET"
        objects.append(f"<< /Length {len(ops)} >>\nstream\n{ops}\nendstream")
        content = len(objects)
        objects.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
                       f"/Resources << /Font << /F1 3 0 R >> >> /Contents {content} 0 R >>")
        kids.append(f"{len(objects)} 0 R")
    objects[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offsets = io.BytesIO(), []
    out.write(b"%PDF-1.4\n")
    for n, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{n} 0 obj\n{body}\nendobj\n".encode("latin-1"))
    xref = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode())
    for off in offsets:
        out.write(f"{off:010d} 00000 n \n".encode())
    out.write(f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode())
    return out.getvalue()


# The layout of a real Carrefour e-receipt, with a made-up loyalty card number.
CARREFOUR = [
    "19.67", "0.834kg x 1.99/kg", "MARKET MASSY GRAND OUEST", "03/12/2026 a 18h10",
    "TVA Produit QTE x P.U. Montant", "5.5% 200ML VANILLE ARTI 1 x 3.29 3.29",
    "5.5% BLE 1L LAIT MONT 1 -1 x 1.13 -1.13", "5.5% PATATE DOUCE VRAC 1 x 1.66 1.66",
    "Total a payer", "Ma carte Club Carrefour", "1234567890123456789", "AVANTAGES -10% CLUB 0.39",
]


def scanned_pdf() -> bytes:
    """A PDF without a text layer, like a scan: one page with nothing to extract."""
    return text_pdf([[]])


class Extract(unittest.TestCase):
    def test_reads_the_text_layer_and_removes_card_numbers(self):
        text = receipt_parser.extract_pdf_text(text_pdf([CARREFOUR]))
        self.assertIn("200ML VANILLE ARTI 1 x 3.29 3.29", text)
        self.assertIn("[number removed]", text)
        self.assertNotIn("1234567890123456789", text)

    def test_only_the_first_three_pages(self):
        pages = [[f"PAGE {n} LINE"] for n in range(1, 5)]
        text = receipt_parser.extract_pdf_text(text_pdf(pages))
        self.assertIn("PAGE 3 LINE", text)
        self.assertNotIn("PAGE 4 LINE", text)

    def test_scanned_pdf_has_no_text(self):
        self.assertEqual(receipt_parser.extract_pdf_text(scanned_pdf()), "")

    def test_first_pages_cuts_a_long_pdf(self):
        cut = receipt_parser.first_pages(text_pdf([[f"P{n}"] for n in range(5)]))
        self.assertEqual(len(PdfReader(io.BytesIO(cut)).pages), 3)


def sent_to_gemini(data: bytes) -> dict:
    seen = []
    real = httpx.AsyncClient

    def handle(request):
        seen.append(json.loads(request.content))
        reply = {"store_name": "Carrefour", "total": 1.0, "items": [{"name": "X", "total": 1.0}]}
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(reply)}]}}]})

    with mock.patch.object(receipt_parser.httpx, "AsyncClient",
                           lambda **kw: real(transport=httpx.MockTransport(handle), **kw)):
        asyncio.run(receipt_parser.parse_receipt(data, "application/pdf"))
    return seen[0]["contents"][0]["parts"]


class ReaderOnPdf(unittest.TestCase):
    def test_text_pdf_is_sent_as_text_only(self):
        parts = sent_to_gemini(text_pdf([CARREFOUR]))
        self.assertEqual(len(parts), 1)  # no file attached
        self.assertIn("--- receipt text ---", parts[0]["text"])
        self.assertIn("PATATE DOUCE VRAC 1 x 1.66 1.66", parts[0]["text"])
        self.assertNotIn("1234567890123456789", parts[0]["text"])

    def test_scanned_pdf_is_sent_as_a_file(self):
        parts = sent_to_gemini(scanned_pdf())
        self.assertEqual(parts[1]["inline_data"]["mime_type"], "application/pdf")
        self.assertNotIn("--- receipt text ---", parts[0]["text"])


class AuditorOnPdf(unittest.TestCase):
    def test_mismatch_on_a_pdf_goes_to_the_user_without_the_audit_model(self):
        called = []

        async def fake_hint(*args):
            called.append(True)
            return {"hint": "look again"}

        receipt = {"total": 10.0, "items": [{"name": "A", "total": 12.0}]}
        with mock.patch.object(auditor, "ask_for_hint", fake_hint), mock.patch.object(auditor, "GROQ_API_KEY", "k"):
            out = asyncio.run(auditor.auditor({"receipt": receipt, "mime_type": "application/pdf", "image": b"%PDF"}))
        self.assertEqual(called, [])
        self.assertEqual(out["audit"]["status"], "mismatch")
        self.assertIsNone(out["hint"])


if __name__ == "__main__":
    unittest.main()
