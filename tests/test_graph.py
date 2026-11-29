"""Runs the agent graph with a fake Gemini, and checks what reaches Langfuse."""

import asyncio
import json
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ["GEMINI_MODELS"] = "model-a,model-b"
os.environ["GROQ_API_KEY"] = "test-groq-key"
os.environ.setdefault("SPREADSHEET_ID", "test-sheet")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from langfuse import Langfuse
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import receipt_parser
import tracing
from agents import auditor, bookkeeper, categoriser, graph

# Other test modules may import these first, so set the test settings on the modules directly.
receipt_parser.GEMINI_MODELS = ["model-a", "model-b"]
auditor.GROQ_API_KEY = "test-groq-key"

# Never touch the real sheet: the Bookkeeper sees an empty sheet and "saves" by counting rows.
bookkeeper.read_saved_receipts = lambda: []
bookkeeper.append_receipt = lambda receipt, receipt_id: len(receipt["items"])
categoriser.read_categories = lambda: ["Groceries", "Personal care", "Household", "Other"]
categoriser.read_category_history = lambda: []

RECEIPT = {"store_name": "Lidl", "total": 2.0, "items": [{"name": "Pain", "total": 2.0}]}
IMAGE = b"\xff\xd8 fake jpeg bytes"


# The Auchan case: two loyalty-card lines read as purchases, so items exceed the total by 0.40.
LOYALTY = {"store_name": "Auchan", "total": 8.11, "items": [
    {"name": "AUC PAIN MIE COMPL..", "total": 1.27}, {"name": "AUC LAIT DEMI-ECRE..", "total": 6.84},
    {"name": "AUC PAIN MIE COMPLET 550G", "total": 0.06}, {"name": "AUC LAIT DEMI-ECREME BT 6X1L", "total": 0.34}]}
CORRECTED = {**LOYALTY, "items": LOYALTY["items"][:2]}
HINT = {"diagnosis": "Lines 3-4 are loyalty-card savings, not purchases.",
        "hint": "Drop lines 3 and 4: they are in the 'Avec votre carte' section.", "confident": True}


def fake_gemini(fail_models=(), body=RECEIPT, reread_body=None, groq=HINT, groq_status=200, calls=None):
    """Fake Gemini and Groq. reread_body is what Gemini returns when the prompt carries a reviewer note."""
    def handle(request: httpx.Request) -> httpx.Response:
        if request.url.host == "api.groq.com":
            if calls is not None:
                calls.append("groq")
            if groq_status != 200:
                return httpx.Response(groq_status, json={"error": "down"})
            return httpx.Response(200, json={
                "choices": [{"message": {"content": json.dumps(groq)}}],
                "usage": {"prompt_tokens": 1300, "completion_tokens": 60},
            })
        model = request.url.path.rsplit("/", 1)[-1].split(":")[0]
        if model in fail_models:
            return httpx.Response(503, json={"error": "overloaded"})
        text = request.content.decode()
        if "You sort the items" in text:  # the Categoriser's call
            if calls is not None:
                calls.append("categorise")
            answer = {"items": [{"line": 1, "category": "Groceries"}]}
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}]})
        reread = "A reviewer compared" in text
        if calls is not None:
            calls.append("reread" if reread else "read")
        answer = reread_body if (reread and reread_body is not None) else body
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": json.dumps(answer)}]}}],
            "usageMetadata": {"promptTokenCount": 1200, "candidatesTokenCount": 80},
        })

    real = httpx.AsyncClient
    return mock.patch.object(
        receipt_parser.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handle), **kw),
    )


def run(case):
    return asyncio.run(graph.run_case(case))


def uncategorised(receipt):
    """The receipt without the categories the Categoriser added, for comparing with what Gemini read."""
    return {**receipt, "items": [{k: v for k, v in i.items() if k != "category"} for i in receipt["items"]]}


# One test client for the whole module: Langfuse keeps one client per public key.
EXPORTER = InMemorySpanExporter()
CLIENT = Langfuse(public_key="pk-test", secret_key="sk-test", base_url="http://localhost:9",
                  span_exporter=EXPORTER, mask=tracing._mask)

CASE = {"receipt_id": "1-2", "chat_id": 1, "image": IMAGE, "mime_type": "image/jpeg"}


class ReaderInGraph(unittest.TestCase):
    def test_reads_the_receipt(self):
        with fake_gemini():
            case = run(dict(CASE))
        self.assertEqual(uncategorised(case["receipt"]), RECEIPT)
        self.assertEqual(case["model"], "model-a")
        self.assertIsNone(case["error"])

    def test_falls_back_to_the_next_model(self):
        with fake_gemini(fail_models={"model-a"}):
            case = run(dict(CASE))
        self.assertEqual(case["model"], "model-b")

    def test_all_models_down(self):
        with fake_gemini(fail_models={"model-a", "model-b"}), \
                mock.patch.object(receipt_parser.asyncio, "sleep", mock.AsyncMock()):
            case = run(dict(CASE))
        self.assertEqual(case["error"], "unavailable")

    def test_not_a_receipt(self):
        with fake_gemini(body={"items": []}):
            case = run(dict(CASE))
        self.assertEqual(case["error"], "no_items")


class AuditorLoop(unittest.TestCase):
    def test_matching_receipt_is_not_sent_to_the_audit_model(self):
        calls = []
        with fake_gemini(calls=calls):
            case = run(dict(CASE))
        self.assertEqual(calls, ["read", "categorise"])
        self.assertEqual(case["audit"]["status"], "ok")
        self.assertEqual(case["audit"]["rereads"], 0)

    def test_hint_leads_to_a_corrected_reread(self):
        calls = []
        with fake_gemini(body=LOYALTY, reread_body=CORRECTED, calls=calls):
            case = run(dict(CASE))
        self.assertEqual(calls, ["read", "groq", "reread", "categorise"])
        self.assertEqual(uncategorised(case["receipt"]), CORRECTED)
        self.assertEqual(case["audit"]["status"], "ok")
        self.assertEqual(case["audit"]["rereads"], 1)
        self.assertIn("loyalty", case["audit"]["diagnosis"])

    def test_only_one_reread_then_the_user_decides(self):
        calls = []
        with fake_gemini(body=LOYALTY, calls=calls):  # the re-read makes the same mistake
            case = run(dict(CASE))
        self.assertEqual(calls, ["read", "groq", "reread", "categorise"])
        self.assertEqual(case["audit"]["status"], "mismatch")
        # The existing repeated-line fix is still proposed to the user.
        self.assertEqual(sorted(case["audit"]["repeated"]), [2, 3])

    def test_audit_model_down_skips_the_reread(self):
        calls = []
        with fake_gemini(body=LOYALTY, groq_status=503, calls=calls):
            case = run(dict(CASE))
        self.assertEqual(calls, ["read", "groq", "categorise"])
        self.assertEqual(case["audit"]["status"], "mismatch")
        self.assertEqual(case["audit"]["rereads"], 0)

    def test_failed_reread_keeps_the_first_reading(self):
        state = {"n": 0}
        real = httpx.AsyncClient

        def handle(request):
            if request.url.host == "api.groq.com":
                return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(HINT)}}]})
            state["n"] += 1
            if state["n"] > 1:
                return httpx.Response(503)
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(LOYALTY)}]}}]})

        with mock.patch.object(receipt_parser.httpx, "AsyncClient",
                               lambda **kw: real(transport=httpx.MockTransport(handle), **kw)), \
                mock.patch.object(receipt_parser.asyncio, "sleep", mock.AsyncMock()):
            case = run(dict(CASE))
        self.assertEqual(uncategorised(case["receipt"]), LOYALTY)
        self.assertIsNone(case["error"])
        self.assertEqual(case["audit"]["status"], "mismatch")

    def test_no_groq_key_means_no_audit_model(self):
        calls = []
        with fake_gemini(body=LOYALTY, calls=calls), mock.patch.object(auditor, "GROQ_API_KEY", None):
            case = run(dict(CASE))
        self.assertEqual(calls, ["read", "categorise"])
        self.assertEqual(case["audit"]["status"], "mismatch")


class HintRules(unittest.TestCase):
    def test_new_amounts_are_removed_from_the_note(self):
        hint = "Re-examine line 8 ('Palets au beurre 125G'); the amount is 0.74, not 0.34."
        reading = {"total": 13.83, "items": [{"name": "Palets au beurre 125G", "total": 0.34}]}
        self.assertEqual(auditor.without_new_amounts(hint, reading),
                         "Re-examine line 8 ('Palets au beurre 125G'); the amount is the printed amount, not 0.34.")

    def test_note_without_values_is_unchanged(self):
        hint = "Lines 5 and 6 may be in the loyalty savings section below the total."
        self.assertEqual(auditor.without_new_amounts(hint, LOYALTY), hint)

    def test_reader_is_told_the_note_can_be_wrong(self):
        prompt = receipt_parser._prompt("check line 8", {"items": []})
        self.assertIn("The reviewer can be wrong", prompt)
        self.assertIn("photo is the only source of truth", prompt)

    def test_wrong_value_in_hint_does_not_reach_the_reader(self):
        seen = []
        real = httpx.AsyncClient

        def handle(request):
            if request.url.host == "api.groq.com":
                bad = {"diagnosis": "misread", "hint": "Line 4 is 9.99, not 0.34.", "confident": True}
                return httpx.Response(200, json={"choices": [{"message": {"content": json.dumps(bad)}}]})
            if "You sort the items" in request.content.decode():
                return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": '{"items": []}'}]}}]})
            seen.append(request.content.decode())
            return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": json.dumps(LOYALTY)}]}}]})

        with mock.patch.object(receipt_parser.httpx, "AsyncClient",
                               lambda **kw: real(transport=httpx.MockTransport(handle), **kw)):
            run(dict(CASE))
        self.assertEqual(len(seen), 2)
        self.assertNotIn("9.99", seen[1])
        self.assertIn("Line 4 is the printed amount, not 0.34.", seen[1])


class Tracing(unittest.TestCase):
    def test_reread_loop_shows_as_agents_in_order(self):
        exporter, client = EXPORTER, CLIENT
        exporter.clear()
        with fake_gemini(body=LOYALTY, reread_body=CORRECTED), mock.patch.object(tracing, "langfuse", client):
            with client.start_as_current_observation(name="receipt"):
                run(dict(CASE))
        client.flush()
        spans = sorted(exporter.get_finished_spans(), key=lambda s: s.start_time)
        parent = {s.context.span_id: s.name for s in spans}
        steps = [(s.name, parent.get(s.parent.span_id) if s.parent else None) for s in spans if s.name != "receipt"]
        agents = [s for s in steps if s[1] == "receipt"]
        self.assertEqual(agents, [("reader", "receipt"), ("auditor", "receipt"), ("reader", "receipt"),
                                  ("auditor", "receipt"), ("categoriser", "receipt"), ("bookkeeper", "receipt")])
        self.assertEqual(set(steps) - set(agents), {
            ("gemini:model-a", "reader"), ("groq:qwen/qwen3.8-27b", "auditor"),
            ("sheet:read categories", "categoriser"), ("sheet:read item history", "categoriser"),
            ("gemini:model-a", "categoriser"),
            ("sheet:read saved receipts", "bookkeeper"), ("sheet:append rows", "bookkeeper"),
        })

    def test_trace_has_agent_and_model_spans_without_the_image(self):
        exporter, client = EXPORTER, CLIENT
        exporter.clear()
        with fake_gemini(fail_models={"model-a"}), \
                mock.patch.object(tracing, "langfuse", client):
            with client.start_as_current_observation(name="receipt"):
                run(dict(CASE))
        client.flush()
        spans = sorted(exporter.get_finished_spans(), key=lambda s: s.start_time)
        parent = {s.context.span_id: s.name for s in spans}
        tree = [(s.name, parent.get(s.parent.span_id) if s.parent else None) for s in spans]
        # receipt -> each agent -> one generation per model attempt
        self.assertEqual([t for t in tree if t[1] in (None, "receipt")], [
            ("receipt", None), ("reader", "receipt"), ("auditor", "receipt"),
            ("categoriser", "receipt"), ("bookkeeper", "receipt"),
        ])
        self.assertEqual({t for t in tree if t[1] not in (None, "receipt")}, {
            ("gemini:model-a", "reader"), ("gemini:model-b", "reader"),
            ("sheet:read categories", "categoriser"), ("sheet:read item history", "categoriser"),
            ("gemini:model-a", "categoriser"), ("gemini:model-b", "categoriser"),
            ("sheet:read saved receipts", "bookkeeper"), ("sheet:append rows", "bookkeeper"),
        })
        # Sheet steps record only how many rows, never the sheet's contents.
        sheet_outputs = [s.attributes.get("langfuse.observation.output") for s in spans if s.name.startswith("sheet:")]
        self.assertIn('{"rows": 0}', sheet_outputs)
        self.assertIn('{"rows_written": 1}', sheet_outputs)
        # Everything is one trace.
        self.assertEqual(len({s.context.trace_id for s in spans}), 1)
        # The failed model is marked as an error, the successful one has token usage.
        attrs = {s.name: dict(s.attributes) for s in spans if parent.get(s.parent.span_id if s.parent else None) != "categoriser"}
        self.assertEqual(attrs["gemini:model-a"].get("langfuse.observation.level"), "ERROR")
        self.assertIn("1200", json.dumps(attrs["gemini:model-b"]))
        # Raw image bytes never leave the process.
        self.assertNotIn("fake jpeg", json.dumps([dict(s.attributes) for s in spans], default=str))


if __name__ == "__main__":
    unittest.main()
