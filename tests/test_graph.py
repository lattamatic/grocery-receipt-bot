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
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import httpx
from langfuse import Langfuse
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

import receipt_parser
import tracing
from agents import graph

RECEIPT = {"store_name": "Lidl", "total": 2.0, "items": [{"name": "Pain", "total": 2.0}]}
IMAGE = b"\xff\xd8 fake jpeg bytes"


def fake_gemini(fail_models=(), body=RECEIPT):
    def handle(request: httpx.Request) -> httpx.Response:
        model = request.url.path.rsplit("/", 1)[-1].split(":")[0]
        if model in fail_models:
            return httpx.Response(503, json={"error": "overloaded"})
        return httpx.Response(200, json={
            "candidates": [{"content": {"parts": [{"text": json.dumps(body)}]}}],
            "usageMetadata": {"promptTokenCount": 1200, "candidatesTokenCount": 80},
        })

    real = httpx.AsyncClient
    return mock.patch.object(
        receipt_parser.httpx, "AsyncClient",
        lambda **kw: real(transport=httpx.MockTransport(handle), **kw),
    )


def run(case):
    return asyncio.run(graph.run_case(case))


CASE = {"receipt_id": "1-2", "chat_id": 1, "image": IMAGE, "mime_type": "image/jpeg"}


class ReaderInGraph(unittest.TestCase):
    def test_reads_the_receipt(self):
        with fake_gemini():
            case = run(dict(CASE))
        self.assertEqual(case["receipt"], RECEIPT)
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


class Tracing(unittest.TestCase):
    def test_trace_has_agent_and_model_spans_without_the_image(self):
        exporter = InMemorySpanExporter()
        client = Langfuse(public_key="pk-test", secret_key="sk-test", base_url="http://localhost:9",
                          span_exporter=exporter, mask=tracing._mask)
        with fake_gemini(fail_models={"model-a"}), \
                mock.patch.object(tracing, "langfuse", client):
            with client.start_as_current_observation(name="receipt"):
                run(dict(CASE))
        client.flush()
        spans = exporter.get_finished_spans()
        parent = {s.context.span_id: s.name for s in spans}
        tree = {s.name: parent.get(s.parent.span_id) if s.parent else None for s in spans}
        # receipt -> reader agent -> one generation per model attempt
        self.assertEqual(tree, {"receipt": None, "reader": "receipt",
                                "gemini:model-a": "reader", "gemini:model-b": "reader"})
        # Everything is one trace.
        self.assertEqual(len({s.context.trace_id for s in spans}), 1)
        # The failed model is marked as an error, the successful one has token usage.
        attrs = {s.name: dict(s.attributes) for s in spans}
        self.assertEqual(attrs["gemini:model-a"].get("langfuse.observation.level"), "ERROR")
        self.assertIn("1200", json.dumps(attrs["gemini:model-b"]))
        # Raw image bytes never leave the process.
        self.assertNotIn("fake jpeg", json.dumps([dict(s.attributes) for s in spans], default=str))


if __name__ == "__main__":
    unittest.main()
