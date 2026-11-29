"""Concierge: live steps, asking, confirmations with copies, and retries when the Reader is unavailable."""

import asyncio
import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ.setdefault("SPREADSHEET_ID", "test-sheet")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents import concierge

RECEIPT = {"store_name": "Lidl", "receipt_date": "2026-11-29", "total": 3.0,
           "items": [{"name": "Pain", "total": 1.0}, {"name": "Lait", "total": 2.0}]}


class FakeMessage:
    def __init__(self, bot, chat_id, text, **kw):
        self.bot, self.chat_id, self.texts, self.kw, self.sent_kw = bot, chat_id, [text], kw, kw

    async def edit_text(self, text, **kw):
        self.texts.append(text)
        self.kw = kw


class FakeFile:
    async def download_to_memory(self, buf):
        buf.write(b"image")


class FakeBot:
    def __init__(self):
        self.sent = []

    async def send_message(self, chat_id, text, **kw):
        msg = FakeMessage(self, chat_id, text, **kw)
        self.sent.append(msg)
        return msg

    async def get_file(self, file_id):
        return FakeFile()


def steps(*updates):
    """A fake graph run: each item is (agent, fields it sets)."""
    async def stream(case):
        state = dict(case)
        for node, update in updates:
            state.update(update)
            yield node, state
    return mock.patch.object(concierge, "stream_case", stream)


JOB = {"receipt_id": "1-7", "chat_id": 1, "photo_message_id": 7, "file_id": "f", "mime_type": "image/jpeg",
       "sender": "Sandeep", "attempt": 0}
SAVED_RUN = [("reader", {"receipt": RECEIPT, "error": None}),
             ("auditor", {"audit": {"status": "ok", "rereads": 0}, "hint": None}),
             ("bookkeeper", {"decision": "saved", "saved_rows": 2, "duplicate": None})]
UNAVAILABLE_RUN = [("reader", {"receipt": None, "error": "unavailable"})]


def run(bot, bot_data, job):
    return asyncio.run(concierge.process_receipt(bot, bot_data, dict(job)))


class LiveSteps(unittest.TestCase):
    def setUp(self):
        concierge.ALLOWED_CHAT_IDS = {1, 2}

    def test_each_agent_shows_a_step_and_both_get_the_summary(self):
        bot, data = FakeBot(), {}
        reread = [("reader", {"receipt": RECEIPT, "error": None}),
                  ("auditor", {"audit": {"status": "mismatch", "diagnosis": "loyalty lines included", "rereads": 0},
                               "hint": "check lines 3-4", "rereads": 1}),
                  ("reader", {"receipt": RECEIPT, "error": None, "hint": None}),
                  ("auditor", {"audit": {"status": "ok", "rereads": 1, "diagnosis": "loyalty lines included"}, "hint": None}),
                  ("categoriser", {"categorised": {"changed": 0, "with_history": 0, "followed_history": 0}}),
                  ("bookkeeper", {"decision": "saved", "saved_rows": 2, "duplicate": None})]
        with steps(*reread):
            self.assertEqual(run(bot, data, JOB), "saved")
        status, copy = bot.sent
        self.assertEqual(status.kw.get("reply_markup").inline_keyboard[0][0].callback_data, "undo:1-7")
        texts = status.texts
        self.assertEqual(texts[0], "📖 Reading your receipt…")
        self.assertTrue(texts[1].startswith("🔎 Read 2 lines. Checking the total…"))
        self.assertIn("Something didn't add up: loyalty lines included", texts[2])
        self.assertTrue(texts[3].startswith("🔎 Read 2 lines. Checking the total again…"))
        self.assertTrue(texts[4].startswith("🏷️ Total checks out. Sorting items into categories…"))
        self.assertTrue(texts[5].startswith("💾 Looking for duplicates and saving…"))
        self.assertTrue(texts[6].startswith("✅ Saved 2 items"))
        # The first message replies to the photo; the copy goes to the other allowed chat.
        self.assertEqual(status.chat_id, 1)
        self.assertEqual(status.sent_kw["reply_parameters"].message_id, 7)
        self.assertEqual(copy.chat_id, 2)
        self.assertTrue(copy.texts[0].startswith("📋 <b>Sandeep</b> logged a receipt."))

    def test_a_total_that_still_does_not_match_is_not_called_fine(self):
        bot, data = FakeBot(), {}
        with steps(SAVED_RUN[0], ("auditor", {"audit": {"status": "mismatch", "rereads": 1}, "hint": None}),
                   ("categoriser", {}), ("bookkeeper", {"decision": "ask", "duplicate": None})):
            run(bot, data, JOB)
        self.assertEqual(bot.sent[0].texts[2], "⚠️ The total still doesn't match. Sorting items into categories…")
        self.assertEqual(bot.sent[0].texts[3], "🔎 Checking for duplicates…")

    def test_ask_keeps_the_choice_with_the_sender(self):
        bot, data = FakeBot(), {}
        with steps(SAVED_RUN[0], SAVED_RUN[1], ("bookkeeper", {"decision": "ask", "duplicate": {"store": "Lidl"}})):
            self.assertEqual(run(bot, data, JOB), "asked")
        (entry,) = data["pending"].values()
        self.assertEqual((entry["receipt_id"], entry["chat_id"], entry["sender"]), ("1-7", 1, "Sandeep"))
        self.assertIn("Possible duplicate", bot.sent[0].texts[-1])


class Retries(unittest.TestCase):
    def setUp(self):
        concierge.ALLOWED_CHAT_IDS = {1, 2}

    def test_first_failure_queues_a_retry_and_tells_the_user_once(self):
        bot, data = FakeBot(), {}
        with steps(*UNAVAILABLE_RUN):
            self.assertEqual(run(bot, data, JOB), "queued_retry")
        self.assertIn("I'll keep trying for up to 24 hours", bot.sent[0].texts[-1])
        entry = data["retries"]["1-7"]
        self.assertAlmostEqual(entry["next_at"] - time.time(), 5 * 60, delta=5)

    def test_retry_that_fails_again_is_silent_and_backs_off(self):
        bot, data = FakeBot(), {}
        with steps(*UNAVAILABLE_RUN):
            run(bot, data, JOB)
            entry = data["retries"]["1-7"]
            entry["attempt"] = 1
            self.assertEqual(asyncio.run(concierge.process_receipt(bot, data, entry)), "queued_retry")
        self.assertEqual(len(bot.sent), 1)  # only the first "I'll keep trying" message
        self.assertAlmostEqual(data["retries"]["1-7"]["next_at"] - time.time(), 10 * 60, delta=5)

    def test_successful_retry_replies_to_the_photo_and_clears_the_queue(self):
        bot, data = FakeBot(), {}
        with steps(*UNAVAILABLE_RUN):
            run(bot, data, JOB)
        entry = data["retries"]["1-7"]
        entry["attempt"] = 1
        with steps(*SAVED_RUN):
            self.assertEqual(asyncio.run(concierge.process_receipt(bot, data, entry)), "saved")
        retry_msg = bot.sent[1]
        self.assertEqual(retry_msg.sent_kw["reply_parameters"].message_id, 7)
        self.assertEqual(retry_msg.texts[0], "📖 Trying this receipt again…")
        self.assertTrue(retry_msg.texts[-1].startswith("✅ Saved 2 items"))
        self.assertNotIn("1-7", data["retries"])

    def test_gives_up_after_24_hours_with_a_clear_message(self):
        bot, data = FakeBot(), {}
        long_ago = (datetime.now(timezone.utc) - timedelta(hours=24, minutes=1)).isoformat()
        data["retries"] = {"1-7": {**JOB, "attempt": 30, "first_failed_at": long_ago, "next_at": 0}}
        with steps(*UNAVAILABLE_RUN):
            self.assertEqual(asyncio.run(concierge.process_receipt(bot, data, data["retries"]["1-7"])), "gave_up")
        self.assertIn("Something isn't working", bot.sent[0].texts[0])
        self.assertEqual(bot.sent[0].sent_kw["reply_parameters"].message_id, 7)
        self.assertEqual(data["retries"], {})

    def test_retry_loop_only_runs_due_entries(self):
        data = {"retries": {"due": {**JOB, "receipt_id": "due", "next_at": 0},
                            "later": {**JOB, "receipt_id": "later", "next_at": time.time() + 600}}}
        seen = []

        async def fake_process(bot, bot_data, entry):
            seen.append((entry["receipt_id"], entry["attempt"]))
            raise asyncio.CancelledError  # stop the loop after one pass

        with mock.patch.object(concierge, "process_receipt", fake_process):
            with self.assertRaises(asyncio.CancelledError):
                asyncio.run(concierge.retry_loop(FakeBot(), data, every=0))
        self.assertEqual(seen, [("due", 1)])


if __name__ == "__main__":
    unittest.main()
