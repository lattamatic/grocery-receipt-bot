import json
import os
from datetime import datetime, timedelta, timezone

import gspread
from google.oauth2.service_account import Credentials

_SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]

SPREADSHEET_ID = os.environ["SPREADSHEET_ID"]
SHEET_NAME = os.environ.get("SHEET_NAME", "Sheet1")
DEFAULT_CURRENCY = os.environ.get("DEFAULT_CURRENCY", "EUR")

HEADERS = [
    "Receipt ID",
    "Purchase Date",
    "Store",
    "Item",
    "Category",
    "Quantity",
    "Unit Price",
    "Total Price",
    "Currency",
    "Receipt Total",
    "Logged At",
]


def _get_worksheet() -> gspread.Worksheet:
    info = json.loads(os.environ["GOOGLE_SERVICE_ACCOUNT_JSON"])
    creds = Credentials.from_service_account_info(info, scopes=_SCOPES)
    return gspread.authorize(creds).open_by_key(SPREADSHEET_ID).worksheet(SHEET_NAME)


def _cell(value):
    return "" if value is None else value


def build_rows(receipt: dict, receipt_id: str) -> list[list]:
    now = datetime.now(timezone.utc)
    logged_at = now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"
    currency = receipt.get("currency") or DEFAULT_CURRENCY

    return [
        [
            receipt_id,
            _cell(receipt.get("receipt_date")),
            _cell(receipt.get("store_name")),
            _cell(item.get("name")),
            item.get("category") or "Other",
            item.get("quantity") or 1,
            _cell(item.get("unit_price")),
            _cell(item.get("total")),
            currency,
            _cell(receipt.get("total")),
            logged_at,
        ]
        for item in receipt.get("items") or []
    ]


def read_saved_receipts() -> list[dict]:
    """One entry per Receipt ID already in the sheet, for duplicate checks."""
    receipts: dict[str, dict] = {}
    for row in _get_worksheet().get_all_values()[1:]:
        row += [""] * (len(HEADERS) - len(row))
        if not row[0]:
            continue
        entry = receipts.setdefault(
            row[0],
            {"receipt_id": row[0], "date": row[1], "store": row[2], "total": row[9],
             "logged_at": row[10], "items": []},
        )
        entry["items"].append(row[3])
    return list(receipts.values())


def append_receipt(receipt: dict, receipt_id: str) -> int:
    rows = build_rows(receipt, receipt_id)
    if not rows:
        return 0

    ws = _get_worksheet()
    if not ws.acell("A1").value:
        ws.append_row(HEADERS, value_input_option="USER_ENTERED", table_range="A1")
    # Append-only: rows go below the last occupied row, anchored at column A.
    ws.append_rows(rows, value_input_option="USER_ENTERED", table_range="A1")
    return len(rows)


class UndoExpired(Exception):
    """The receipt was saved longer ago than the Undo window."""


def _logged_at(value: str) -> datetime | None:
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def delete_receipt(receipt_id: str, max_age: timedelta = timedelta(hours=24), ws=None) -> dict:
    """Delete the rows of one receipt, if it was logged within max_age.

    Only rows whose Receipt ID matches exactly are touched. Returns the number of rows deleted
    and the receipt's store and date (rows 0 means it was already gone).
    """
    ws = ws or _get_worksheet()
    values = ws.get_all_values()
    # Sheet rows are 1-based and row 1 is the header.
    rows = [n for n, row in enumerate(values, start=1) if n > 1 and row and row[0] == receipt_id]
    if not rows:
        return {"rows": 0, "store": None, "date": None}
    first = values[rows[0] - 1] + [""] * len(HEADERS)
    logged = _logged_at(first[10])
    if logged is None or datetime.now(timezone.utc) - logged > max_age:
        raise UndoExpired(receipt_id)

    # Delete contiguous blocks from the bottom up, so earlier row numbers stay valid.
    blocks, start = [], rows[0]
    for prev, cur in zip(rows, rows[1:] + [None]):
        if cur != prev + 1:
            blocks.append((start, prev))
            start = cur
    for start, end in reversed(blocks):
        ws.delete_rows(start, end)
    return {"rows": len(rows), "store": first[2] or None, "date": first[1] or None}


# --- Categories -------------------------------------------------------------------------------

DEFAULT_CATEGORIES = ["Groceries", "Personal care", "Household", "Other"]
CATEGORIES_TAB = "Categories"


def _categories_tab(create: bool = False):
    book = _get_worksheet().spreadsheet
    try:
        return book.worksheet(CATEGORIES_TAB)
    except gspread.WorksheetNotFound:
        if not create:
            return None
        tab = book.add_worksheet(CATEGORIES_TAB, rows=50, cols=1)
        tab.append_rows([["Category"]] + [[c] for c in DEFAULT_CATEGORIES], table_range="A1")
        return tab


def read_categories() -> list[str]:
    """The allowed categories: the Categories tab if it exists, otherwise the default four."""
    tab = _categories_tab()
    if tab is None:
        return list(DEFAULT_CATEGORIES)
    names = [row[0].strip() for row in tab.get_all_values()[1:] if row and row[0].strip()]
    return names or list(DEFAULT_CATEGORIES)


def add_category(name: str) -> list[str]:
    """Add a category (creating the Categories tab on first use) and return the full list."""
    tab = _categories_tab(create=True)
    existing = read_categories()
    if name.lower() not in {c.lower() for c in existing}:
        tab.append_rows([[name]], table_range="A1")
        existing.append(name)
    return existing


def read_category_history() -> list[tuple[str, str]]:
    """(item name, category) for every saved row, oldest first. Edits made in the sheet show up
    here, which is how the Categoriser learns from corrections."""
    return [
        (row[3], row[4])
        for row in _get_worksheet().get_all_values()[1:]
        if len(row) > 4 and row[3] and row[4]
    ]
