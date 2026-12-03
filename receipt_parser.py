import asyncio
import base64
import io
import json
import logging
import os
import re

import httpx
from pypdf import PdfReader, PdfWriter

import tracing

GEMINI_API_KEY = os.environ["GEMINI_API_KEY"]
# Tried in order; the next model is used when one is overloaded or too slow.
GEMINI_MODELS = [
    m.strip()
    for m in os.environ.get("GEMINI_MODELS", "gemini-3.5-flash-lite,gemini-3.5-flash").split(",")
    if m.strip()
]
_BASE_URL = "https://generativelanguage.googleapis.com/v1beta/models"

logger = logging.getLogger(__name__)

_PROMPT = """You are a receipt OCR assistant. Carefully read this grocery receipt image.

Return a single JSON object in this exact structure:
{
  "store_name": "string or null",
  "receipt_date": "YYYY-MM-DD or null",
  "currency": "ISO 4217 code such as EUR, or null",
  "items": [
    {
      "name": "item description",
      "category": "Groceries | Personal care | Household | Other",
      "quantity": 1,
      "unit_price": 0.00,
      "total": 0.00
    }
  ],
  "subtotal": 0.00,
  "tax": 0.00,
  "total": 0.00
}

Rules:
- Include every purchased line item (skip subtotal/tax/total rows — put those in the top-level fields).
- Include discount or price-reduction lines as their own items with negative amounts, but only when they are
  subtracted within the list of purchases.
- Skip anything printed outside the list of purchases: loyalty-card or "cagnotte" sections (savings credited
  to a card rather than taken off the total), payment lines, VAT breakdowns, change given and coupons for
  next time.
- Keep item names as printed on the receipt; do not translate them.
- "category" must be exactly one of: Groceries, Personal care, Household, Other.
- If a value is not visible or unclear, use null.
- Quantities default to 1 if not shown.
- All monetary values must be numbers (not strings).
- If the image is not a receipt, return an empty "items" list."""


_REREAD = """

A reviewer compared your previous reading of this receipt with the photo. The line items did not add up
to the printed total, and the reviewer suggests where to look:
{hint}

Your previous reading was:
{previous}

The reviewer can be wrong. Look again at the parts it points to, and read the receipt again from the
photo. The photo is the only source of truth: keep a value from your previous reading when the photo
shows it, even if the note suggests otherwise. Return the JSON in the same structure."""


def _prompt(hint: str | None = None, previous: dict | None = None) -> str:
    if not hint:
        return _PROMPT
    return _PROMPT + _REREAD.format(hint=hint, previous=json.dumps(previous, ensure_ascii=False))


PDF = "application/pdf"
# Only the first pages of a PDF are read; later pages are usually ads, codes or loyalty statements.
PDF_MAX_PAGES = 3
# Below this much text, a PDF is treated as a scan and sent to the model as a file instead.
_MIN_PDF_TEXT = 30

_PDF_TEXT = """

This receipt is a PDF. Here is the text extracted from it, instead of a photo. The text is exact,
but its lines can be out of order: the total may appear before the items, and a weight line such
as "0.834kg x 1.99€/kg" belongs to an item listed elsewhere. Long numbers such as loyalty-card
numbers have been removed.

--- receipt text ---
{text}
--- end of receipt text ---"""


def extract_pdf_text(data: bytes, max_pages: int = PDF_MAX_PAGES) -> str:
    """Text of the first pages, with long digit runs (card and account numbers) removed."""
    reader = PdfReader(io.BytesIO(data))
    pages = [page.extract_text() or "" for page in reader.pages[:max_pages]]
    return re.sub(r"\d{12,}", "[number removed]", "\n".join(pages)).strip()


def first_pages(data: bytes, max_pages: int = PDF_MAX_PAGES) -> bytes:
    """The PDF cut to its first pages, for a scanned PDF sent to the model as a file."""
    reader, writer = PdfReader(io.BytesIO(data)), PdfWriter()
    for page in reader.pages[:max_pages]:
        writer.add_page(page)
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def _build_payload(image_bytes: bytes | None, mime_type: str, prompt: str = _PROMPT) -> dict:
    parts = [{"text": prompt}]
    if image_bytes is not None:  # None for a PDF read from its text
        parts.append({"inline_data": {"mime_type": mime_type, "data": base64.b64encode(image_bytes).decode()}})
    return {
        "contents": [{"parts": parts}],
        "generationConfig": {
            "temperature": 0.1,
            "maxOutputTokens": 8192,
            "responseMimeType": "application/json",
        },
    }


def _extract_json(raw: str) -> dict:
    text = raw.strip()
    if text.startswith("```"):
        text = text.split("```")[1]
        if text.startswith("json"):
            text = text[4:]
    return json.loads(text.strip())


def _usage(body: dict) -> dict[str, int]:
    meta = body.get("usageMetadata") or {}
    usage = {
        "input": meta.get("promptTokenCount", 0),
        "output": meta.get("candidatesTokenCount", 0),
        "reasoning": meta.get("thoughtsTokenCount", 0),
    }
    return {k: v for k, v in usage.items() if v}


async def parse_receipt(
    image_bytes: bytes,
    mime_type: str = "image/jpeg",
    hint: str | None = None,
    previous: dict | None = None,
) -> tuple[dict, str]:
    """Return the parsed receipt and the model that read it.

    With a hint, this is a re-read: the reviewer's note and the previous reading are added to the prompt.
    """
    prompt = _prompt(hint, previous)
    source = mime_type
    file_bytes: bytes | None = image_bytes
    if mime_type == PDF:
        # Text first: a retailer's PDF holds the exact text, so nothing has to be read from pixels.
        text = extract_pdf_text(image_bytes)
        if len(text) >= _MIN_PDF_TEXT:
            prompt += _PDF_TEXT.format(text=text)
            file_bytes, source = None, "pdf text"
        else:  # a scanned PDF: send its first pages as a file
            file_bytes, source = first_pages(image_bytes), "pdf file"
    payload = _build_payload(file_bytes, mime_type, prompt)
    last_error: Exception | None = None

    # Key goes in a header so it never appears in logged request URLs.
    async with httpx.AsyncClient(timeout=45, headers={"x-goog-api-key": GEMINI_API_KEY}) as client:
        for round_number in range(2):
            for model in GEMINI_MODELS:
                # One generation per attempt, so failed and slow models show up in the trace.
                with tracing.langfuse.start_as_current_observation(
                    name=f"gemini:{model}",
                    as_type="generation",
                    model=model,
                    input={"prompt": prompt, "image": f"<{mime_type}, {len(image_bytes)} bytes>"},
                    metadata={"round": round_number + 1, "reread": bool(hint), "source": source},
                ) as generation:
                    try:
                        response = await client.post(
                            f"{_BASE_URL}/{model}:generateContent", json=payload
                        )
                        response.raise_for_status()
                        body = response.json()
                        generation.update(usage_details=_usage(body))
                        parts = body["candidates"][0]["content"]["parts"]
                        text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
                        receipt = _extract_json(text)
                        generation.update(output=receipt)
                        logger.info("Receipt parsed with %s", model)
                        return receipt, model
                    except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
                        logger.warning("%s failed: %r", model, exc)
                        generation.update(level="ERROR", status_message=repr(exc)[:300])
                        last_error = exc
            await asyncio.sleep(3)

    raise last_error
