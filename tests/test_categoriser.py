"""Categoriser: matching past items in the sheet, using the model's answer, and falling back safely."""

import asyncio
import os
import sys
import unittest
from pathlib import Path
from unittest import mock

os.environ.setdefault("GEMINI_API_KEY", "test-key")
os.environ.setdefault("SPREADSHEET_ID", "test-sheet")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agents import categoriser

CATEGORIES = ["Groceries", "Personal care", "Household", "Other", "Baby"]
HISTORY = [("40 CULOT.BB 15 CRF", "Personal care"),   # first saved
           ("AUC LAIT DEMI-ECRE..", "Groceries"),
           ("40 CULOT.BB 15 CRF", "Baby")]           # later corrected by hand in the sheet
ITEMS = [{"name": "40 CULOT.BB 15 CRF", "category": "Personal care"},
         {"name": "AUC LAIT DEMI-ECREME BT 6X1L", "category": "Groceries"},
         {"name": "LESSIVE LIQUIDE", "category": "Groceries"},
         {"name": "PAIN", "category": "Groceries"}]


def run(answer=None, fail=False, history=HISTORY):
    prompts = []

    async def fake_ask(prompt):
        prompts.append(prompt)
        if fail:
            raise RuntimeError("model down")
        return answer

    with mock.patch.object(categoriser, "read_categories", lambda: CATEGORIES), \
            mock.patch.object(categoriser, "read_category_history", lambda: history), \
            mock.patch.object(categoriser, "_ask_model", fake_ask):
        out = asyncio.run(categoriser.categoriser({"receipt": {"items": ITEMS}}))
    return out, prompts


class PastCategories(unittest.TestCase):
    def test_latest_category_wins_so_hand_corrections_count(self):
        past = categoriser.past_categories(ITEMS, HISTORY)
        self.assertEqual(past[0], ("40 CULOT.BB 15 CRF", "Baby"))

    def test_truncated_names_match(self):
        past = categoriser.past_categories(ITEMS, HISTORY)
        self.assertEqual(past[1], ("AUC LAIT DEMI-ECRE..", "Groceries"))

    def test_new_and_very_short_names_have_no_history(self):
        past = categoriser.past_categories(ITEMS, HISTORY)
        self.assertNotIn(2, past)
        self.assertNotIn(3, past)  # "PAIN" is too short to match safely


class Categorise(unittest.TestCase):
    ANSWER = {"items": [{"line": 1, "category": "Baby"}, {"line": 2, "category": "Groceries"},
                        {"line": 3, "category": "household"}, {"line": 4, "category": "Groceries"}]}

    def test_prompt_lists_categories_and_history_hints(self):
        _, (prompt,) = run(self.ANSWER)
        self.assertIn("- Baby", prompt)
        self.assertIn('1. 40 CULOT.BB 15 CRF  (before: "40 CULOT.BB 15 CRF" -> Baby)', prompt)
        self.assertIn("3. LESSIVE LIQUIDE\n", prompt)

    def test_applies_answer_and_counts(self):
        out, _ = run(self.ANSWER)
        self.assertEqual([i["category"] for i in out["receipt"]["items"]], ["Baby", "Groceries", "Household", "Groceries"])
        self.assertEqual(out["categorised"], {"changed": 2, "with_history": 2, "followed_history": 2})

    def test_unknown_category_keeps_the_readers_guess(self):
        out, _ = run({"items": [{"line": 1, "category": "Nappies"}]})
        self.assertEqual(out["receipt"]["items"][0]["category"], "Personal care")

    def test_model_down_keeps_the_readers_categories(self):
        out, _ = run(fail=True)
        self.assertEqual(out, {})


if __name__ == "__main__":
    unittest.main()
