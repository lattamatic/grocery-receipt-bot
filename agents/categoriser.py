"""Categoriser agent: puts each item in one of the household's categories.

It learns from the sheet: an item bought before carries the category it has in the sheet now,
so a category corrected by hand is what it sees next time. That past category is a strong
hint for the model, not a rule, so a different product with a similar name can still be
categorised on its own merits.
"""

import asyncio
import json
import logging
import re

import httpx

import tracing
import receipt_parser
from sheets_writer import read_categories, read_category_history
from tracing import agent

from .state import ReceiptCase

logger = logging.getLogger(__name__)

_PROMPT = """You sort the items on a household's grocery receipt into the household's own categories.

Categories (use exactly one of these names for every line):
{categories}

The receipts are mostly from French supermarkets, so names are often in French and abbreviated.

Lines on this receipt:
{lines}

Where a line says "before:", the household already bought a product with that name and it has that
category in their spreadsheet, possibly corrected by hand. Follow it unless this line is clearly a
different kind of product.

Return JSON only: {{"items": [{{"line": 1, "category": "..."}}]}} with one entry per line."""


def _key(name) -> str:
    return re.sub(r"[^a-z0-9]", "", str(name or "").lower())


def past_categories(items: list[dict], history: list[tuple[str, str]]) -> dict[int, tuple[str, str]]:
    """For each line index, the most recent saved item with the same (or a truncated) name."""
    keys = [(_key(name), name, category) for name, category in history]
    found = {}
    for i, item in enumerate(items):
        k = _key(item.get("name"))
        if len(k) < 4:
            continue
        for other, name, category in reversed(keys):  # latest first
            if len(other) >= 4 and (other == k or other.startswith(k) or k.startswith(other)):
                found[i] = (name, category)
                break
    return found


def _lines(items: list[dict], past: dict[int, tuple[str, str]]) -> str:
    out = []
    for i, item in enumerate(items):
        line = f"{i + 1}. {item.get('name')}"
        if i in past:
            line += f'  (before: "{past[i][0]}" -> {past[i][1]})'
        out.append(line)
    return "\n".join(out)


async def _ask_model(prompt: str) -> dict:
    payload = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    last_error: Exception | None = None
    # The same Gemini key and model order as the Reader; categorising is a short text-only task.
    async with httpx.AsyncClient(timeout=30, headers={"x-goog-api-key": receipt_parser.GEMINI_API_KEY}) as client:
        for model in receipt_parser.GEMINI_MODELS:
            with tracing.langfuse.start_as_current_observation(
                name=f"gemini:{model}", as_type="generation", model=model, input={"prompt": prompt},
            ) as generation:
                try:
                    response = await client.post(f"{receipt_parser._BASE_URL}/{model}:generateContent", json=payload)
                    response.raise_for_status()
                    body = response.json()
                    meta = body.get("usageMetadata") or {}
                    generation.update(usage_details={k: v for k, v in {
                        "input": meta.get("promptTokenCount", 0),
                        "output": meta.get("candidatesTokenCount", 0)}.items() if v})
                    parts = body["candidates"][0]["content"]["parts"]
                    result = json.loads("".join(p.get("text", "") for p in parts if not p.get("thought")))
                    generation.update(output=result)
                    return result
                except (httpx.HTTPError, KeyError, IndexError, ValueError) as exc:
                    logger.warning("Categoriser model %s failed: %r", model, exc)
                    generation.update(level="ERROR", status_message=repr(exc)[:300])
                    last_error = exc
    raise last_error


@agent("categoriser")
async def categoriser(case: ReceiptCase) -> dict:
    receipt = case["receipt"]
    items = receipt.get("items") or []
    try:
        categories, history = await asyncio.gather(
            tracing.sheet_call("read categories", read_categories),
            tracing.sheet_call("read item history", read_category_history),
        )
    except Exception:
        logger.exception("Categoriser could not read the sheet; keeping the Reader's categories")
        return {}

    past = past_categories(items, history)
    prompt = _PROMPT.format(categories="\n".join(f"- {c}" for c in categories), lines=_lines(items, past))
    try:
        answer = await _ask_model(prompt)
    except Exception:
        logger.exception("Categoriser model unavailable; keeping the Reader's categories")
        return {}

    by_line = {}
    for entry in answer.get("items") or []:
        try:
            by_line[int(entry["line"]) - 1] = str(entry["category"])
        except (KeyError, TypeError, ValueError):
            continue
    allowed = {c.lower(): c for c in categories}

    new_items, changed, followed_history = [], 0, 0
    for i, item in enumerate(items):
        category = allowed.get(by_line.get(i, "").lower())
        if category is None:  # missing or not an allowed name: keep the Reader's guess, if allowed
            category = allowed.get(str(item.get("category") or "").lower(), "Other" if "other" in allowed else categories[0])
        if category != item.get("category"):
            changed += 1
        if i in past and past[i][1] == category:
            followed_history += 1
        new_items.append({**item, "category": category})

    return {
        "receipt": {**receipt, "items": new_items},
        "categorised": {"changed": changed, "with_history": len(past), "followed_history": followed_history},
    }
