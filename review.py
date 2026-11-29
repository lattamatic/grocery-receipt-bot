"""Checks run on a parsed receipt before it is saved."""

import re
from itertools import combinations

TOLERANCE = 0.05


def _number(value) -> float | None:
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(str(value).replace(",", "."))
    except ValueError:
        return None


def _key(name) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def check_total(receipt: dict) -> tuple[str, float]:
    """Compare line items with the printed total: 'ok', 'tax_on_top' or 'mismatch'."""
    items_sum = round(sum(_number(i.get("total")) or 0 for i in receipt["items"]), 2)
    total = _number(receipt.get("total"))
    if total is None or abs(items_sum - total) <= TOLERANCE:
        return "ok", items_sum
    # Some receipts list prices before tax and add the tax at the bottom.
    tax = _number(receipt.get("tax"))
    if tax and tax > 0 and abs(items_sum + tax - total) <= TOLERANCE:
        return "tax_on_top", items_sum
    return "mismatch", items_sum


def find_repeated_lines(receipt: dict) -> list[int]:
    """Indexes of lines that look like repeats of another line and explain the extra amount.

    Returns an empty list when no such set of lines exists, so a mismatch is never
    "fixed" by dropping arbitrary items.
    """
    status, items_sum = check_total(receipt)
    total = _number(receipt.get("total"))
    if status != "mismatch" or total is None or items_sum <= total:
        return []
    excess = items_sum - total

    items = receipt["items"]
    keys = [_key(i.get("name")) for i in items]
    # A line is a candidate when its name matches, or is a truncation of, another line's name.
    candidates = [
        i
        for i, k in enumerate(keys)
        if len(k) >= 4
        and any(j != i and (k.startswith(o) or o.startswith(k)) for j, o in enumerate(keys) if len(o) >= 4)
    ]
    for size in range(1, min(3, len(candidates)) + 1):
        for subset in combinations(candidates, size):
            removed = sum(_number(items[i].get("total")) or 0 for i in subset)
            if abs(removed - excess) <= TOLERANCE:
                return list(subset)
    return []


def find_duplicate(receipt: dict, saved: list[dict]) -> dict | None:
    """Return the saved receipt that matches this one, or None.

    A match is the same purchase date, total and store, or, when the date was not readable,
    the same total, store and set of item names. A store that wasn't read on either side
    doesn't rule out a match.
    """
    total = _number(receipt.get("total"))
    if total is None:
        return None
    date = receipt.get("receipt_date") or ""
    names = sorted(_key(i.get("name")) for i in receipt["items"])
    store = _key(receipt.get("store_name"))

    for other in saved:
        other_total = _number(other.get("total"))
        if other_total is None or abs(other_total - total) > 0.01:
            continue
        other_store = _key(other.get("store"))
        # "LIDL" and "Lidl France SNC" are the same store.
        if store and other_store and store not in other_store and other_store not in store:
            continue
        if date and other.get("date") == date:
            return other
        if not date and sorted(_key(n) for n in other.get("items", [])) == names:
            return other
    return None


def without_lines(receipt: dict, indexes: list[int]) -> dict:
    drop = set(indexes)
    return {**receipt, "items": [it for i, it in enumerate(receipt["items"]) if i not in drop]}
