"""Run with: python -m unittest discover tests"""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from review import check_total, find_duplicate, find_repeated_lines, without_lines


def receipt(items, total, date="2026-11-27", tax=None):
    return {
        "receipt_date": date,
        "total": total,
        "tax": tax,
        "items": [{"name": n, "total": p} for n, p in items],
    }


# The Auchan receipt from 2026-11-27, as first read: the last two lines repeat
# the bread and milk with stray amounts, so the items sum to 32.05, not 31.65.
AUCHAN = receipt(
    [
        ("AUC PAIN MIE COMPL..", 1.27),
        ("AUC LAIT DEMI-ECRE..", 6.84),
        ("POIRE CONFERENCE", 1.76),
        ("POIVRON VERT", 4.17),
        ("PATATE DOUCE", 1.86),
        ("COLGATE DENT TOTAL ..", 6.19),
        ("FT SAUMON SANS AR ..", 5.99),
        ("MENTHE GROSSE BOTTE", 2.58),
        ("AUBERGINE PRIX BAS..", 0.99),
        ("AUC PAIN MIE COMPLET 550G", 0.06),
        ("AUC LAIT DEMI-ECREME BT 6X1L", 0.34),
    ],
    31.65,
)

LIDL = receipt(
    [
        ("Colgate Soin Complet", 2.09),
        ("Prix en baisse", -0.04),
        ("Palets au beurre", 3.64),
        ("Always Ultra x14", 3.12),
        ("Petit beurre", 1.9),
        ("Always Ultra x16", 3.12),
    ],
    13.83,
    date="2026-10-15",
)

SAVED = [
    {"receipt_id": "5622003293-5", "date": "2026-10-15", "store": "Lidl", "total": "13.83",
     "logged_at": "2026-10-24T09:12:51.507Z",
     "items": [n for n, _ in [(i["name"], 0) for i in LIDL["items"]]]},
    {"receipt_id": "5622003293-19", "date": "2026-11-05", "store": "BOUCHERIE NATIONALE",
     "total": "27.61", "logged_at": "2026-11-14T08:25:10.327Z", "items": []},
]


class CheckTotal(unittest.TestCase):
    def test_matching_total(self):
        self.assertEqual(check_total(LIDL)[0], "ok")

    def test_tax_added_on_top(self):
        butcher = receipt([("AILES", 1.45), ("POULET", 6.16), ("FILETS", 18.56)], 27.61, tax=1.44)
        self.assertEqual(check_total(butcher)[0], "tax_on_top")

    def test_mismatch(self):
        self.assertEqual(check_total(AUCHAN), ("mismatch", 32.05))

    def test_missing_total_is_not_flagged(self):
        self.assertEqual(check_total(receipt([("X", 1.0)], None))[0], "ok")


class RepeatedLines(unittest.TestCase):
    def test_finds_the_two_repeated_auchan_lines(self):
        idx = find_repeated_lines(AUCHAN)
        self.assertEqual(sorted(AUCHAN["items"][i]["name"] for i in idx),
                         ["AUC LAIT DEMI-ECREME BT 6X1L", "AUC PAIN MIE COMPLET 550G"])
        self.assertEqual(check_total(without_lines(AUCHAN, idx))[0], "ok")

    def test_does_not_drop_unrelated_items(self):
        # Items sum to 20.00 vs 15.00; a 5.00 line exists but repeats nothing.
        r = receipt([("BREAD", 5.0), ("MILK", 10.0), ("EGGS", 5.0)], 15.0)
        self.assertEqual(find_repeated_lines(r), [])

    def test_no_fix_when_items_fall_short(self):
        # VSCO receipt: 77.68 against 80.78, i.e. something is missing, not extra.
        r = receipt([("RICE FLOUR 1KG", 10.01), ("WHITE RICE FLOUR 1KG", 67.67)], 80.78)
        self.assertEqual(find_repeated_lines(r), [])


class Duplicates(unittest.TestCase):
    def test_same_receipt_sent_again(self):
        self.assertEqual(find_duplicate(LIDL, SAVED)["receipt_id"], "5622003293-5")

    def test_same_date_different_total(self):
        other = {**LIDL, "total": 9.99}
        self.assertIsNone(find_duplicate(other, SAVED))

    def test_same_total_different_date(self):
        other = {**LIDL, "receipt_date": "2026-11-22"}
        self.assertIsNone(find_duplicate(other, SAVED))

    def test_unreadable_date_falls_back_to_item_names(self):
        self.assertIsNotNone(find_duplicate({**LIDL, "receipt_date": None}, SAVED))
        changed = {**LIDL, "receipt_date": None, "items": LIDL["items"][:-1]}
        self.assertIsNone(find_duplicate(changed, SAVED))


if __name__ == "__main__":
    unittest.main()
