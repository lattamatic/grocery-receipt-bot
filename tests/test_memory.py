"""The Concierge's memory: kinds of question, the 3-in-a-row suggestion, saving answers, and failing safe."""

import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ.setdefault("SPREADSHEET_ID", "test-sheet")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents import concierge, memory
from tests.test_concierge import JOB, SAVED_RUN, FakeBot, run, steps


class FakeCursor:
    def __init__(self, rows):
        self.rows = rows

    async def fetchall(self):
        return self.rows

    async def fetchone(self):
        return self.rows[0]


class FakeConnection:
    """Answers SELECTs with the given rows and records every statement."""

    def __init__(self, rows=()):
        self.rows, self.statements = list(rows), []

    async def execute(self, sql, params=None):
        self.statements.append((sql, params))
        return FakeCursor(self.rows)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def with_db(conn=None, error=None):
    async def connect():
        if error:
            raise error
        return conn
    return mock.patch.multiple(memory, DATABASE_URL="postgresql://test", _connect=connect)


class QuestionKinds(unittest.TestCase):
    def test_each_situation_has_its_own_name(self):
        self.assertEqual(memory.question_kind(True, False, False), "duplicate")
        self.assertEqual(memory.question_kind(False, True, False), "mismatch")
        self.assertEqual(memory.question_kind(False, True, True), "mismatch+repeated")
        self.assertEqual(memory.question_kind(True, True, False), "duplicate+mismatch")


class Suggestion(unittest.TestCase):
    def suggest(self, rows):
        conn = FakeConnection([(r,) for r in rows])
        with with_db(conn):
            return asyncio.run(memory.suggestion("duplicate")), conn

    def test_three_identical_answers_in_a_row_are_suggested(self):
        suggested, conn = self.suggest(["drop", "drop", "drop"])
        self.assertEqual(suggested, "drop")
        sql, params = conn.statements[0]
        self.assertIn("ORDER BY answered_at DESC", sql)
        self.assertEqual(params, ("duplicate", memory.STREAK))

    def test_a_different_answer_breaks_the_streak(self):
        self.assertIsNone(self.suggest(["drop", "save", "drop"])[0])

    def test_fewer_than_three_answers_is_not_enough(self):
        self.assertIsNone(self.suggest(["drop", "drop"])[0])

    def test_no_database_configured_means_no_suggestion(self):
        with mock.patch.object(memory, "DATABASE_URL", None):
            self.assertIsNone(asyncio.run(memory.suggestion("duplicate")))

    def test_an_unreachable_database_means_no_suggestion(self):
        with with_db(error=OSError("connection refused")), self.assertLogs(memory.logger, "ERROR"):
            self.assertIsNone(asyncio.run(memory.suggestion("duplicate")))


class StartupCheck(unittest.TestCase):
    def test_reports_how_many_answers_are_saved(self):
        conn = FakeConnection([(7,)])
        with with_db(conn), self.assertLogs(memory.logger, "INFO") as logs:
            self.assertEqual(asyncio.run(memory.check()), 7)
        self.assertIn("Concierge memory ready: 7 answers saved", logs.output[0])

    def test_an_unreachable_database_does_not_stop_the_bot(self):
        with with_db(error=OSError("down")), self.assertLogs(memory.logger, "ERROR"):
            self.assertIsNone(asyncio.run(memory.check()))


class Remembering(unittest.TestCase):
    def test_an_answer_is_saved_with_who_and_what_was_suggested(self):
        conn = FakeConnection()
        with with_db(conn):
            self.assertTrue(asyncio.run(memory.remember("duplicate", "drop", "drop", 42, "1-7", "t1")))
        sql, params = conn.statements[0]
        self.assertIn("INSERT INTO concierge_answers", sql)
        self.assertEqual(params, ("duplicate", "drop", "drop", 42, "1-7", "t1"))

    def test_a_failed_save_is_logged_not_raised(self):
        with with_db(error=OSError("down")), self.assertLogs(memory.logger, "ERROR"):
            self.assertFalse(asyncio.run(memory.remember("duplicate", "drop", None, 42, "1-7", None)))


class ConciergeUsesTheMemory(unittest.TestCase):
    def ask(self, suggested):
        bot, data = FakeBot(), {}
        seen = []

        async def suggestion(question):
            seen.append(question)
            return suggested

        with mock.patch.object(memory, "suggestion", suggestion), \
                steps(SAVED_RUN[0], SAVED_RUN[1], ("bookkeeper", {"decision": "ask", "duplicate": {"store": "Lidl"}})):
            self.assertEqual(run(bot, data, JOB), "asked")
        (entry,) = data["pending"].values()
        status = bot.sent[0]
        labels = [row[0].text for row in status.kw["reply_markup"].inline_keyboard]
        return seen, entry, status.texts[-1], labels

    def test_the_usual_answer_is_marked_but_still_asked(self):
        seen, entry, text, labels = self.ask("drop")
        self.assertEqual(seen, ["duplicate"])
        self.assertEqual(labels, ["Save anyway", "⭐ Don't save"])
        self.assertIn("⭐ The last 3 times this came up, the answer was “Don't save”.", text)
        self.assertEqual((entry["question"], entry["suggested"]), ("duplicate", "drop"))

    def test_without_a_streak_nothing_is_marked(self):
        _, entry, text, labels = self.ask(None)
        self.assertEqual(labels, ["Save anyway", "Don't save"])
        self.assertNotIn("⭐", text)
        self.assertIsNone(entry["suggested"])


class RememberingAnAnswer(unittest.TestCase):
    def answer(self, entry, action):
        saved, scores = [], []

        async def remember(*args):
            saved.append(args)
            return True

        with mock.patch.object(memory, "remember", remember), \
                mock.patch.object(concierge, "score", lambda *a, **k: scores.append((a, k))):
            asyncio.run(concierge.remember_answer(entry, action, 42))
        return saved, {a[1]: a[2] for a, _ in scores}

    def test_answer_is_saved_and_the_suggestion_is_scored(self):
        entry = {"receipt_id": "1-7", "trace_id": "t1", "question": "duplicate", "suggested": "drop"}
        saved, scores = self.answer(entry, "save")
        self.assertEqual(saved, [("duplicate", "save", "drop", 42, "1-7", "t1")])
        self.assertEqual(scores, {"user_choice": "save", "suggestion_followed": 0})

    def test_no_suggestion_means_no_suggestion_score(self):
        entry = {"receipt_id": "1-7", "trace_id": "t1", "question": "mismatch", "suggested": None}
        _, scores = self.answer(entry, "drop")
        self.assertEqual(scores, {"user_choice": "drop"})

    def test_questions_from_before_the_memory_are_not_saved(self):
        saved, scores = self.answer({"receipt_id": "1-7", "trace_id": "t1"}, "drop")
        self.assertEqual(saved, [])
        self.assertEqual(scores, {"user_choice": "drop"})


if __name__ == "__main__":
    unittest.main()
