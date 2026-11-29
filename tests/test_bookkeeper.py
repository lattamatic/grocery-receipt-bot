"""Bookkeeper: when to save, duplicates by date + total + store, and Undo."""

import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ.setdefault("SPREADSHEET_ID", "test-sheet")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import sheets_writer
from agents import bookkeeper
from review import find_duplicate

LIDL = {"store_name": "LIDL", "receipt_date": "2026-10-15", "total": 13.83,
        "items": [{"name": "Petit beurre", "total": 13.83}]}
SAVED_LIDL = {"receipt_id": "1-5", "date": "2026-10-15", "store": "Lidl France SNC", "total": "13.83", "items": ["Petit beurre"]}


class DuplicateRule(unittest.TestCase):
    def test_same_date_total_and_store(self):
        self.assertEqual(find_duplicate(LIDL, [SAVED_LIDL])["receipt_id"], "1-5")

    def test_same_date_and_total_at_another_store_is_not_a_duplicate(self):
        other = {**SAVED_LIDL, "store": "Auchan"}
        self.assertIsNone(find_duplicate(LIDL, [other]))

    def test_unread_store_does_not_rule_out_a_match(self):
        self.assertIsNotNone(find_duplicate({**LIDL, "store_name": None}, [SAVED_LIDL]))


def run_bookkeeper(case, saved=(), save=None):
    bookkeeper.read_saved_receipts = lambda: list(saved)
    bookkeeper.append_receipt = save or (lambda receipt, receipt_id: len(receipt["items"]))
    return asyncio.run(bookkeeper.bookkeeper(case))


CASE = {"receipt_id": "1-9", "receipt": LIDL, "audit": {"status": "ok"}}


class Decisions(unittest.TestCase):
    def test_saves_when_the_auditor_is_happy_and_it_is_new(self):
        self.assertEqual(run_bookkeeper(dict(CASE)), {"decision": "saved", "saved_rows": 1, "duplicate": None})

    def test_asks_on_a_duplicate(self):
        out = run_bookkeeper(dict(CASE), saved=[SAVED_LIDL])
        self.assertEqual(out["decision"], "ask")
        self.assertEqual(out["duplicate"]["receipt_id"], "1-5")

    def test_asks_when_the_total_still_does_not_match(self):
        out = run_bookkeeper({**CASE, "audit": {"status": "mismatch"}})
        self.assertEqual(out["decision"], "ask")

    def test_reports_a_failed_write(self):
        def broken(receipt, receipt_id):
            raise RuntimeError("sheet down")
        self.assertEqual(run_bookkeeper(dict(CASE), save=broken)["decision"], "save_failed")


class FakeSheet:
    def __init__(self, rows):
        self.rows = [list(r) for r in rows]

    def get_all_values(self):
        return [list(r) for r in self.rows]

    def delete_rows(self, start, end):
        del self.rows[start - 1:end]


def row(receipt_id, item, logged_at):
    return [receipt_id, "2026-11-28", "Lidl", item, "Groceries", 1, "", 1.0, "EUR", 2.0, logged_at]


NOW = datetime.now(timezone.utc)
RECENT = (NOW - timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
OLD = (NOW - timedelta(hours=25)).strftime("%Y-%m-%dT%H:%M:%S.000Z")


class Undo(unittest.TestCase):
    def test_removes_only_that_receipts_rows(self):
        ws = FakeSheet([sheets_writer.HEADERS, row("1-1", "a", OLD), row("1-2", "b", RECENT),
                        row("1-2", "c", RECENT), row("1-3", "d", RECENT)])
        result = sheets_writer.delete_receipt("1-2", ws=ws)
        self.assertEqual(result, {"rows": 2, "store": "Lidl", "date": "2026-11-28"})
        self.assertEqual([r[0] for r in ws.rows], ["Receipt ID", "1-1", "1-3"])

    def test_handles_rows_that_are_not_next_to_each_other(self):
        ws = FakeSheet([sheets_writer.HEADERS, row("1-2", "a", RECENT), row("1-3", "b", RECENT), row("1-2", "c", RECENT)])
        self.assertEqual(sheets_writer.delete_receipt("1-2", ws=ws)["rows"], 2)
        self.assertEqual([r[0] for r in ws.rows], ["Receipt ID", "1-3"])

    def test_refuses_after_24_hours(self):
        ws = FakeSheet([sheets_writer.HEADERS, row("1-1", "a", OLD)])
        with self.assertRaises(sheets_writer.UndoExpired):
            sheets_writer.delete_receipt("1-1", ws=ws)
        self.assertEqual(len(ws.rows), 2)

    def test_already_undone(self):
        ws = FakeSheet([sheets_writer.HEADERS, row("1-1", "a", RECENT)])
        self.assertEqual(sheets_writer.delete_receipt("9-9", ws=ws)["rows"], 0)

    def test_receipt_id_must_match_exactly(self):
        ws = FakeSheet([sheets_writer.HEADERS, row("1-2", "a", RECENT), row("1-20", "b", RECENT)])
        sheets_writer.delete_receipt("1-2", ws=ws)
        self.assertEqual([r[0] for r in ws.rows], ["Receipt ID", "1-20"])


if __name__ == "__main__":
    unittest.main()
