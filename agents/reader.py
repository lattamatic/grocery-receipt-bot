"""Reader agent: turns the receipt photo into structured data with a vision model."""

import logging

from receipt_parser import parse_receipt
from tracing import agent

from .state import ReceiptCase

logger = logging.getLogger(__name__)


@agent("reader")
async def reader(case: ReceiptCase) -> dict:
    hint = case.get("hint")
    previous = case.get("receipt")
    try:
        receipt, model = await parse_receipt(
            case["image"], case.get("mime_type") or "image/jpeg", hint=hint, previous=previous
        )
    except Exception:
        logger.exception("Reader could not parse receipt %s", case.get("receipt_id"))
        if hint and previous:
            # A failed re-read keeps the first reading; the Auditor then decides without a second try.
            return {"hint": None}
        return {"receipt": None, "model": None, "error": "unavailable"}
    if not receipt or not receipt.get("items"):
        if hint and previous:
            return {"hint": None}
        return {"receipt": receipt, "model": model, "error": "no_items"}
    return {"receipt": receipt, "model": model, "error": None, "hint": None}
