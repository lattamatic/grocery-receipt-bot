"""Auditor agent: checks the Reader's work and, when it doesn't add up, sends it back with a note.

The checks themselves are code (review.py). A second model, from a different family than the
Reader's, is only asked when a check fails: it looks at the photo and the reading and writes a
specific note for the Reader. Using another model family means the Auditor is less likely to
repeat the Reader's blind spots.
"""

import base64
import json
import logging
import os
import re

import httpx

import tracing
from review import check_total, find_repeated_lines
from tracing import agent

from .state import ReceiptCase

logger = logging.getLogger(__name__)

GROQ_API_KEY = os.environ.get("GROQ_API_KEY")
AUDITOR_MODEL = os.environ.get("AUDITOR_MODEL", "qwen/qwen3.8-27b")
# How many times the Auditor may send a receipt back to the Reader before handing it to the user.
MAX_REREADS = int(os.environ.get("AUDITOR_MAX_REREADS", "1"))
_GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"

_PROMPT = """You are auditing another model's reading of a grocery receipt photo.

The line items it read add up to {items_sum:.2f}, but the total printed on the receipt is {total:.2f}
(difference: {diff:+.2f}).

Its reading, with line numbers:
{lines}

Look at the photo and work out why the numbers differ. Common causes:
- lines that are not purchases were included: loyalty-card or "cagnotte" savings credited to a card,
  coupons, payment lines, VAT breakdowns
- a purchased line was missed, or an amount was misread
- a discount has the wrong sign, or was counted twice
- tax is added below the items

Your note tells the reader WHERE to look, not what the answer is. Name the line numbers or the section
of the receipt to check again, and what kind of problem you suspect there. Never state a corrected
amount, quantity or name: you may be misreading the photo yourself, and the reader must decide from
the photo.

Return JSON only:
{{
  "diagnosis": "one sentence: what you suspect went wrong, without corrected values",
  "hint": "which lines or section to check again, and why, without corrected values",
  "confident": true or false
}}"""


def _numbered(receipt: dict) -> str:
    return "\n".join(
        f"{i + 1}. {item.get('name')}  {item.get('total')}" for i, item in enumerate(receipt.get("items") or [])
    )


_AMOUNT = re.compile(r"-?\d+[.,]\d{2}\b")


def without_new_amounts(hint: str, receipt: dict) -> str:
    """Remove amounts the Reader never read, so the note points at lines instead of supplying values.

    The prompt already forbids corrected values; this enforces it when the model ignores that.
    """
    known = {f"{float(v):.2f}" for v in
             [receipt.get("total"), receipt.get("tax"), receipt.get("subtotal")]
             + [i.get("total") for i in receipt.get("items") or []]
             + [i.get("unit_price") for i in receipt.get("items") or []]
             if isinstance(v, (int, float))}

    def keep_known(match: re.Match) -> str:
        value = f"{float(match.group().replace(',', '.')):.2f}"
        return match.group() if value in known else "the printed amount"

    return _AMOUNT.sub(keep_known, hint)


def _usage(body: dict) -> dict[str, int]:
    usage = body.get("usage") or {}
    return {k: v for k, v in {"input": usage.get("prompt_tokens", 0),
                              "output": usage.get("completion_tokens", 0)}.items() if v}


async def ask_for_hint(image: bytes, mime_type: str, receipt: dict, items_sum: float) -> dict | None:
    """Ask the audit model why the reading doesn't add up. None if it can't help."""
    total = float(receipt["total"])
    prompt = _PROMPT.format(items_sum=items_sum, total=total, diff=items_sum - total, lines=_numbered(receipt))
    data_url = f"data:{mime_type};base64,{base64.b64encode(image).decode()}"
    body = {
        "model": AUDITOR_MODEL,
        "temperature": 0.1,
        "response_format": {"type": "json_object"},
        "reasoning_format": "hidden",
        "messages": [{"role": "user", "content": [
            {"type": "text", "text": prompt},
            {"type": "image_url", "image_url": {"url": data_url}},
        ]}],
    }
    with tracing.langfuse.start_as_current_observation(
        name=f"groq:{AUDITOR_MODEL}", as_type="generation", model=AUDITOR_MODEL,
        input={"prompt": prompt, "image": f"<{mime_type}, {len(image)} bytes>"},
    ) as generation:
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.post(
                    _GROQ_URL, json=body, headers={"Authorization": f"Bearer {GROQ_API_KEY}"}
                )
            response.raise_for_status()
            payload = response.json()
            generation.update(usage_details=_usage(payload))
            finding = json.loads(payload["choices"][0]["message"]["content"])
            generation.update(output=finding)
        except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
            logger.warning("Auditor model failed: %r", exc)
            generation.update(level="ERROR", status_message=repr(exc)[:300])
            return None
    if not isinstance(finding, dict) or not str(finding.get("hint") or "").strip():
        return None
    return finding


@agent("auditor")
async def auditor(case: ReceiptCase) -> dict:
    receipt = case["receipt"]
    rereads = case.get("rereads", 0)
    status, items_sum = check_total(receipt)
    # Keep the first round's diagnosis so the final result says what the re-read was for.
    audit = {"status": status, "items_sum": items_sum, "rereads": rereads,
             "diagnosis": (case.get("audit") or {}).get("diagnosis")}
    if status != "mismatch":
        return {"audit": audit, "hint": None}

    # The audit model only sees images, so PDF receipts (read from their exact text) go to the user.
    is_pdf = case.get("mime_type") == "application/pdf"
    if rereads < MAX_REREADS and GROQ_API_KEY and not is_pdf:
        finding = await ask_for_hint(case["image"], case.get("mime_type") or "image/jpeg", receipt, items_sum)
        if finding:
            logger.info("Auditor sends %s back to the Reader: %s", case.get("receipt_id"), finding.get("diagnosis"))
            audit["diagnosis"] = finding.get("diagnosis")
            hint = without_new_amounts(str(finding["hint"]), receipt)
            if hint != finding["hint"]:
                logger.info("Removed suggested values from the Auditor's note")
            return {"audit": audit, "hint": hint, "rereads": rereads + 1}

    # No more re-reads: hand over to the user, with repeated lines proposed for removal if any.
    audit["repeated"] = find_repeated_lines(receipt)
    return {"audit": audit, "hint": None}
