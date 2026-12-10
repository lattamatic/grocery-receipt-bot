import asyncio
import base64
import unittest

import httpx

import a2a_reader
from a2a_reader import Limits, build_app

READING = {
    "receipt": {"store_name": "Carrefour", "receipt_date": "2026-12-04", "currency": "EUR",
                "items": [{"name": "POIVRON ROUGE", "category": "Groceries", "quantity": 1,
                           "unit_price": 1.34, "total": 1.34}],
                "subtotal": None, "tax": None, "total": 1.34},
    "model": "fake-model", "error": None, "hint": None,
}


def send(parts, request_id=1):
    """A JSON-RPC SendMessage call in A2A 1.0 wire format."""
    return {"jsonrpc": "2.0", "id": request_id, "method": "SendMessage",
            "params": {"message": {"messageId": f"m{request_id}", "role": "ROLE_USER", "parts": parts}}}


def file_part(data=b"photo", media="image/jpeg"):
    return {"raw": base64.b64encode(data).decode(), "mediaType": media}


class ReaderEndpointTest(unittest.TestCase):
    def setUp(self):
        self.cases = []
        self.result = READING
        self.original = a2a_reader.reader

        async def fake_reader(case):
            self.cases.append(case)
            return self.result

        a2a_reader.reader = fake_reader
        self.now = [1_000_000.0]
        self.limits = Limits(per_minute=2, per_day=3, clock=lambda: self.now[0])
        self.app = build_app(limits=self.limits)

    def tearDown(self):
        a2a_reader.reader = self.original

    def call(self, method, path, **kw):
        if isinstance(kw.get("json"), dict) and kw["json"].get("method") == "SendMessage":
            # A2A 1.0 calls say so; without the header the server treats a call as 0.3.
            kw["headers"] = {"A2A-Version": "1.0", **kw.get("headers", {})}

        async def go():
            transport = httpx.ASGITransport(app=self.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                return await client.request(method, path, **kw)
        return asyncio.run(go())

    def parts_of(self, response):
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()["result"]["message"]["parts"]

    def test_agent_card_describes_the_skill(self):
        card = self.call("GET", "/.well-known/agent-card.json").json()
        self.assertEqual(card["name"], "Receipt Reader")
        self.assertEqual(card["skills"][0]["id"], "read_receipt")
        self.assertIn("application/pdf", card["defaultInputModes"])
        self.assertEqual(card["supportedInterfaces"][0]["protocolBinding"], "JSONRPC")

    def test_old_card_path_redirects(self):
        response = self.call("GET", "/.well-known/agent.json", follow_redirects=False)
        self.assertEqual(response.status_code, 301)

    def test_a_photo_comes_back_as_receipt_data(self):
        parts = self.parts_of(self.call("POST", "/", json=send([file_part(b"jpegbytes")])))
        self.assertEqual(parts[0]["data"]["receipt"]["store_name"], "Carrefour")
        self.assertEqual(parts[0]["data"]["model"], "fake-model")
        self.assertEqual(self.cases[0]["image"], b"jpegbytes")
        self.assertEqual(self.cases[0]["mime_type"], "image/jpeg")
        self.assertTrue(self.cases[0]["receipt_id"].startswith("a2a-"))

    def test_a_pdf_named_file_without_media_type_is_read_as_pdf(self):
        part = {"raw": base64.b64encode(b"%PDF").decode(), "filename": "receipt.pdf"}
        self.parts_of(self.call("POST", "/", json=send([part])))
        self.assertEqual(self.cases[0]["mime_type"], "application/pdf")

    def test_old_a2a_clients_are_understood(self):
        body = {"jsonrpc": "2.0", "id": 1, "method": "message/send", "params": {"message": {
            "messageId": "m1", "role": "user", "kind": "message",
            "parts": [{"kind": "file", "file": {"bytes": base64.b64encode(b"x").decode(),
                                                "mimeType": "image/png"}}]}}}
        response = self.call("POST", "/", json=body)
        self.assertEqual(response.json()["result"]["parts"][0]["data"]["receipt"]["total"], 1.34)

    def test_text_only_gets_an_explanation_and_no_model_call(self):
        parts = self.parts_of(self.call("POST", "/", json=send([{"text": "hello"}])))
        self.assertIn("photo or PDF", parts[0]["text"])
        self.assertEqual(self.cases, [])

    def test_links_are_not_fetched(self):
        parts = self.parts_of(self.call("POST", "/", json=send([{"url": "http://169.254.169.254/x"}])))
        self.assertIn("links aren't fetched", parts[0]["text"])
        self.assertEqual(self.cases, [])

    def test_unsupported_file_types_are_refused(self):
        parts = self.parts_of(self.call("POST", "/", json=send([file_part(media="text/html")])))
        self.assertIn("Unsupported file type text/html", parts[0]["text"])
        self.assertEqual(self.cases, [])

    def test_busy_model_and_empty_receipt_are_explained(self):
        self.result = {"receipt": None, "model": None, "error": "unavailable"}
        self.assertIn("busy", self.parts_of(self.call("POST", "/", json=send([file_part()])))[0]["text"])
        self.result = {"receipt": {"items": []}, "model": "m", "error": "no_items"}
        self.assertIn("couldn't find any items",
                      self.parts_of(self.call("POST", "/", json=send([file_part()], 2)))[0]["text"])

    def test_requests_per_caller_per_minute_are_limited(self):
        ok = [self.call("POST", "/", json=send([file_part()], i)).status_code for i in range(3)]
        self.assertEqual(ok, [200, 200, 429])
        self.now[0] += 61
        self.assertEqual(self.call("POST", "/", json=send([file_part()], 9)).status_code, 200)

    def test_daily_cap_covers_all_callers_and_resets_next_day(self):
        for i, ip in enumerate(["1.1.1.1", "2.2.2.2", "3.3.3.3"]):
            response = self.call("POST", "/", json=send([file_part()], i), headers={"x-forwarded-for": ip})
            self.assertEqual(response.status_code, 200)
        refused = self.call("POST", "/", json=send([file_part()], 4), headers={"x-forwarded-for": "4.4.4.4"})
        self.assertEqual(refused.status_code, 429)
        self.assertIn("daily limit", refused.json()["error"])
        self.now[0] += 86400
        again = self.call("POST", "/", json=send([file_part()], 5), headers={"x-forwarded-for": "4.4.4.4"})
        self.assertEqual(again.status_code, 200)

    def test_the_edge_reported_address_is_the_caller(self):
        # Same X-Real-IP, different X-Forwarded-For: still one caller.
        for i in range(2):
            self.call("POST", "/", json=send([file_part()], i),
                      headers={"x-real-ip": "5.5.5.5", "x-forwarded-for": f"5.5.5.5, 10.0.0.{i}"})
        third = self.call("POST", "/", json=send([file_part()], 3),
                          headers={"x-real-ip": "5.5.5.5", "x-forwarded-for": "5.5.5.5, 10.0.0.9"})
        self.assertEqual(third.status_code, 429)
        other = self.call("POST", "/", json=send([file_part()], 4), headers={"x-real-ip": "6.6.6.6"})
        self.assertEqual(other.status_code, 200)

    def test_card_reads_are_not_counted(self):
        for _ in range(5):
            self.call("GET", "/.well-known/agent-card.json")
        self.assertEqual(self.limits.today, 0)

    def test_oversized_requests_are_refused_before_reading(self):
        response = self.call("POST", "/", content=b"{}", headers={
            "content-type": "application/json", "content-length": str(a2a_reader.MAX_BODY_BYTES + 1)})
        self.assertEqual(response.status_code, 413)
        self.assertEqual(self.limits.today, 0)


if __name__ == "__main__":
    unittest.main()
