"""Bookkeeper agent: the only agent that writes to the sheet.

When the Auditor is happy and the receipt isn't already in the sheet, it saves straight away
(the user can Undo for 24 hours). A possible duplicate or a total that still doesn't match goes
to the user instead.
"""

import asyncio
import logging
from datetime import timedelta

from review import find_duplicate
from sheets_writer import append_receipt, delete_receipt, read_saved_receipts
import tracing
from tracing import agent

from .state import ReceiptCase

logger = logging.getLogger(__name__)

UNDO_WINDOW = timedelta(hours=24)


async def save(receipt: dict, receipt_id: str) -> int:
    return await tracing.sheet_call("append rows", append_receipt, receipt, receipt_id)


async def undo(receipt_id: str) -> dict:
    """Remove a receipt's rows. Raises sheets_writer.UndoExpired after the Undo window."""
    return await asyncio.to_thread(delete_receipt, receipt_id, UNDO_WINDOW)


@agent("bookkeeper")
async def bookkeeper(case: ReceiptCase) -> dict:
    receipt = case["receipt"]
    try:
        duplicate = find_duplicate(receipt, await tracing.sheet_call("read saved receipts", read_saved_receipts))
    except Exception:
        logger.exception("Could not read the sheet for the duplicate check")
        duplicate = None

    if duplicate or (case.get("audit") or {}).get("status") == "mismatch":
        return {"decision": "ask", "duplicate": duplicate}

    try:
        rows = await save(receipt, case["receipt_id"])
    except Exception:
        logger.exception("Sheets write failed for %s", case.get("receipt_id"))
        return {"decision": "save_failed", "duplicate": None}
    logger.info("Saved %s rows for %s", rows, case.get("receipt_id"))
    return {"decision": "saved", "saved_rows": rows, "duplicate": None}
