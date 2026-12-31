"""Concierge agent: everything the user sees in Telegram.

It runs the graph for a photo, shows each agent's step as it happens, asks the user when the
Bookkeeper decides to, sends confirmations (with a copy to everyone else on the allowlist), and
keeps retrying receipts the Reader couldn't read because the model was unavailable.

It is not a node in the graph: it sits around the graph, the way a front desk sits around the
people doing the work.
"""

import asyncio
import html
import io
import logging
import os
import secrets
import time
from datetime import datetime, timedelta, timezone

from langfuse import propagate_attributes
from telegram import Bot, InlineKeyboardButton, InlineKeyboardMarkup, Message, ReplyParameters
from telegram.error import BadRequest

from review import check_total
from sheets_writer import DEFAULT_CURRENCY
from tracing import langfuse, score

from . import memory
from .graph import stream_case

logger = logging.getLogger(__name__)

# Optional comma-separated chat IDs allowed to use the bot. Empty = anyone.
ALLOWED_CHAT_IDS = {
    int(x) for x in os.environ.get("ALLOWED_CHAT_IDS", "").split(",") if x.strip()
}

# When the Reader's models are unavailable, keep trying for this long before telling the user.
RETRY_FOR = timedelta(hours=24)
# Minutes between attempts: 5, 10, 20, 30, then every 60.
RETRY_DELAYS_MIN = [5, 10, 20, 30, 60]


def _money(value, currency: str) -> str:
    return f"{value:.2f} {currency}" if isinstance(value, (int, float)) else ""


def _currency(receipt: dict) -> str:
    return html.escape(receipt.get("currency") or DEFAULT_CURRENCY)


def _summary(receipt: dict, rows_saved: int) -> str:
    store = html.escape(receipt.get("store_name") or "Unknown Store")
    date = html.escape(receipt.get("receipt_date") or "unknown date")
    items = receipt["items"]
    currency = _currency(receipt)

    lines = [f"✅ Saved {rows_saved} items from <b>{store}</b> ({date})\n"]
    for item in items[:8]:
        name = html.escape(str(item.get("name") or "?"))
        qty = item.get("quantity") or 1
        lines.append(f"• {name}  ×{qty}  {_money(item.get('total'), currency)}")
    if len(items) > 8:
        lines.append(f"<i>...and {len(items) - 8} more items</i>")
    if isinstance(receipt.get("total"), (int, float)):
        lines.append(f"\n<b>Receipt total: {_money(receipt['total'], currency)}</b>")
        status, items_sum = check_total(receipt)
        if status == "tax_on_top":
            lines.append(f"<i>Includes {_money(receipt['tax'], currency)} tax on top of the items.</i>")
        elif status == "mismatch":
            lines.append(
                f"⚠️ Items add up to {_money(items_sum, currency)}, which differs from the "
                "receipt total. Please check the rows in the sheet."
            )
    return "\n".join(lines)


ANSWER_LABELS = {"fix": "Remove the lines and save", "save": "Save", "drop": "Don't save"}


def _review_text(receipt: dict, duplicate: dict | None, repeated: list[int], suggested: str | None = None) -> str:
    currency = _currency(receipt)
    store = html.escape(receipt.get("store_name") or "this store")
    parts = ["🔎 <b>Please check before I save this receipt</b>\n"]

    if duplicate:
        logged = html.escape((duplicate.get("logged_at") or "")[:10] or "earlier")
        parts.append(
            f"<b>Possible duplicate.</b> A receipt from {html.escape(duplicate.get('store') or store)} "
            f"dated {html.escape(duplicate.get('date') or '?')} with the same total "
            f"({html.escape(str(duplicate.get('total')))} {currency}) was already saved on {logged}."
        )

    status, items_sum = check_total(receipt)
    if status == "mismatch":
        parts.append(
            f"<b>Total doesn't match.</b> The items add up to {_money(items_sum, currency)}, "
            f"but the receipt says {_money(receipt['total'], currency)}."
        )
        if repeated:
            parts.append("These lines look like repeats of other lines, and removing them makes it match:")
            for i in repeated:
                item = receipt["items"][i]
                parts.append(
                    f"• {html.escape(str(item.get('name') or '?'))}  {_money(item.get('total'), currency)}"
                )
        else:
            parts.append("A line may be missing or misread; you can fix it in the sheet after saving.")
    if suggested:
        parts.append(f"\n⭐ The last {memory.STREAK} times this came up, the answer was "
                     f"“{ANSWER_LABELS[suggested]}”.")
    return "\n".join(parts)


def _review_buttons(token: str, duplicate: dict | None, repeated: list[int],
                    suggested: str | None = None) -> InlineKeyboardMarkup:
    options = []
    if repeated:
        options.append(("fix", f"Remove {len(repeated)} lines and save"))
        options.append(("save", "Save as read"))
    else:
        options.append(("save", "Save anyway" if duplicate else "Save"))
    options.append(("drop", "Don't save"))
    return InlineKeyboardMarkup([
        [InlineKeyboardButton(("⭐ " if action == suggested else "") + label, callback_data=f"{action}:{token}")]
        for action, label in options
    ])


def undo_button(receipt_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Undo", callback_data=f"undo:{receipt_id}")]])


async def _edit(message: Message | None, text: str, **kwargs) -> None:
    """Edit a status message, ignoring "message is not modified"."""
    if message is None:
        return
    try:
        await message.edit_text(text, **kwargs)
    except BadRequest as exc:
        if "not modified" not in str(exc).lower():
            raise


async def confirm_saved(bot: Bot, message: Message, receipt: dict, rows_saved: int, receipt_id: str,
                        sender_chat: int, sender: str) -> None:
    """Show the saved summary with Undo to the sender, and send a copy to everyone else allowed."""
    text = _summary(receipt, rows_saved)
    await _edit(message, text, parse_mode="HTML", reply_markup=undo_button(receipt_id))
    for other in ALLOWED_CHAT_IDS - {sender_chat}:
        try:
            await bot.send_message(
                other, f"📋 <b>{html.escape(sender)}</b> logged a receipt.\n\n{text}",
                parse_mode="HTML", reply_markup=undo_button(receipt_id),
            )
        except Exception:
            logger.exception("Could not send a copy to chat %s", other)


# What the user sees while each agent works. The key is the agent that just finished.
def _step_text(node: str, case: dict) -> str | None:
    if node == "reader" and not case.get("error"):
        again = " again" if case.get("rereads") else ""
        return f"🔎 Read {len(case['receipt']['items'])} lines. Checking the total{again}…"
    if node == "auditor":
        if case.get("hint"):
            why = (case.get("audit") or {}).get("diagnosis") or "the items don't add up to the total"
            return f"🔁 Something didn't add up: {html.escape(why)}\nReading the receipt again…"
        if (case.get("audit") or {}).get("status") == "mismatch":
            return "⚠️ The total still doesn't match. Sorting items into categories…"
        return "🏷️ Total checks out. Sorting items into categories…"
    if node == "categoriser":
        if (case.get("audit") or {}).get("status") == "mismatch":
            return "🔎 Checking for duplicates…"
        return "💾 Looking for duplicates and saving…"
    return None


async def process_receipt(bot: Bot, bot_data: dict, job: dict) -> str:
    """Run one receipt photo through the agents and tell the user. Returns the outcome.

    job holds receipt_id, chat_id, photo_message_id, file_id, mime_type, sender and attempt
    (0 for the first try, 1+ for retries after the models were unavailable).
    """
    with propagate_attributes(user_id=str(job["chat_id"]), session_id=job["receipt_id"], trace_name="receipt",
                              metadata={"attempt": str(job.get("attempt", 0))}):
        with langfuse.start_as_current_observation(name="receipt", as_type="chain") as root:
            outcome = await _run(bot, bot_data, job)
            root.update(output={"outcome": outcome})
            trace_id = langfuse.get_current_trace_id()
    score(trace_id, "outcome", outcome, "CATEGORICAL")
    score(trace_id, "needed_user", 1 if outcome == "asked" else 0, "BOOLEAN")
    if job.get("attempt"):
        score(trace_id, "retry_attempt", job["attempt"], "NUMERIC")
    return outcome


async def _run(bot: Bot, bot_data: dict, job: dict) -> str:
    chat_id, receipt_id = job["chat_id"], job["receipt_id"]
    reply_to = ReplyParameters(message_id=job["photo_message_id"], allow_sending_without_reply=True)
    first_try = not job.get("attempt")

    # On a first try the user sees progress at once; on a retry, only once the Reader succeeds,
    # so a still-unavailable model doesn't produce a message every few minutes.
    status = await bot.send_message(chat_id, "📖 Reading your receipt…", reply_parameters=reply_to)         if first_try else None

    tg_file = await bot.get_file(job["file_id"])
    buf = io.BytesIO()
    await tg_file.download_to_memory(buf)

    case = {"receipt_id": receipt_id, "chat_id": chat_id, "image": buf.getvalue(), "mime_type": job["mime_type"]}
    async for node, case in stream_case(case):
        text = _step_text(node, case)
        if text is None:
            continue
        if status is None:
            status = await bot.send_message(chat_id, "📖 Trying this receipt again…", reply_parameters=reply_to)
        await _edit(status, text, parse_mode="HTML")

    if case.get("error") == "unavailable":
        return await _unavailable(bot, bot_data, job, status, reply_to)
    bot_data.get("retries", {}).pop(receipt_id, None)

    if case.get("error") == "no_items":
        text = "I couldn't find any line items on that receipt. Try a clearer or better-lit photo."
        if status:
            await _edit(status, text)
        else:
            await bot.send_message(chat_id, text, reply_parameters=reply_to)
        return "no_items"

    receipt = case["receipt"]
    audit = case.get("audit") or {}
    status_value = audit.get("status", "ok")
    repeated = audit.get("repeated") or []
    duplicate = case.get("duplicate")
    trace_id = langfuse.get_current_trace_id()
    score(trace_id, "rereads", audit.get("rereads", 0), "NUMERIC", comment=audit.get("diagnosis"))
    if audit.get("rereads"):
        score(trace_id, "reread_fixed", 1 if status_value != "mismatch" else 0, "BOOLEAN")
    if case.get("categorised"):
        cat = case["categorised"]
        score(trace_id, "categories_changed", cat["changed"], "NUMERIC",
              comment="items whose category differs from the Reader's first guess")
        score(trace_id, "categories_from_history", cat["followed_history"], "NUMERIC",
              comment=f"{cat['with_history']} items had a past category in the sheet")

    if case.get("decision") == "saved":
        await confirm_saved(bot, status, receipt, case["saved_rows"], receipt_id, chat_id, job["sender"])
        return "saved"
    if case.get("decision") == "save_failed":
        await _edit(status, "I read the receipt but couldn't save it to Google Sheets. Nothing was added.")
        return "save_failed"

    # Decision "ask": a possible duplicate, or a total that still doesn't match. Pending choices
    # are kept in bot_data, which is saved to disk, so they survive a restart.
    question = memory.question_kind(bool(duplicate), status_value == "mismatch", bool(repeated))
    suggested = await memory.suggestion(question)
    token = secrets.token_hex(4)
    bot_data.setdefault("pending", {})[token] = {
        "receipt": receipt,
        "receipt_id": receipt_id,
        "chat_id": chat_id,
        "sender": job["sender"],
        "repeated": repeated,
        "trace_id": trace_id,
        "question": question,
        "suggested": suggested,
    }
    logger.info("Asking before saving %s (%s, suggested=%s)", receipt_id, question, suggested)
    await _edit(status, _review_text(receipt, duplicate, repeated, suggested), parse_mode="HTML",
                reply_markup=_review_buttons(token, duplicate, repeated, suggested))
    return "asked"


async def remember_answer(entry: dict, action: str, chat_id: int) -> None:
    """Record the user's answer: scored on the receipt's trace and saved to the memory."""
    trace_id = entry.get("trace_id")
    score(trace_id, "user_choice", action, "CATEGORICAL")
    if entry.get("suggested"):
        score(trace_id, "suggestion_followed", 1 if action == entry["suggested"] else 0, "BOOLEAN",
              comment=f"suggested {entry['suggested']}, picked {action}")
    if entry.get("question"):  # questions asked before the memory existed have no kind
        await memory.remember(entry["question"], action, entry.get("suggested"), chat_id,
                              entry["receipt_id"], trace_id)


async def _unavailable(bot: Bot, bot_data: dict, job: dict, status: Message | None, reply_to) -> str:
    """The Reader's models were unavailable: queue a retry, or give up after RETRY_FOR."""
    retries = bot_data.setdefault("retries", {})
    now = datetime.now(timezone.utc)
    entry = retries.get(job["receipt_id"]) or {**job, "first_failed_at": now.isoformat(), "attempt": 0}
    first_failed = datetime.fromisoformat(entry["first_failed_at"])

    if now - first_failed >= RETRY_FOR:
        retries.pop(job["receipt_id"], None)
        logger.warning("Giving up on %s after %s attempts", job["receipt_id"], entry["attempt"])
        await bot.send_message(
            job["chat_id"],
            "⚠️ Something isn't working: I've been trying to read this receipt for 24 hours and the "
            "reading service is still unavailable. Nothing was saved. Please send the photo again later.",
            reply_parameters=reply_to,
        )
        return "gave_up"

    delay = RETRY_DELAYS_MIN[min(entry["attempt"], len(RETRY_DELAYS_MIN) - 1)]
    entry["next_at"] = time.time() + delay * 60
    retries[job["receipt_id"]] = entry
    logger.info("Reader unavailable for %s; retry %s in %s min", job["receipt_id"], entry["attempt"] + 1, delay)
    if status is not None:  # first try: tell the user once
        await _edit(
            status,
            "⏳ The service that reads receipts is busy right now, so I couldn't read this one yet.\n"
            "I'll keep trying for up to 24 hours and reply to your photo when it's done. "
            "You don't need to send it again.",
        )
    return "queued_retry"


async def retry_loop(bot: Bot, bot_data: dict, every: float = 60) -> None:
    """Background task: retry queued receipts when they are due."""
    while True:
        await asyncio.sleep(every)
        for receipt_id, entry in list(bot_data.get("retries", {}).items()):
            if entry.get("next_at", 0) > time.time():
                continue
            entry["attempt"] = entry.get("attempt", 0) + 1
            try:
                await process_receipt(bot, bot_data, entry)
            except Exception:
                logger.exception("Retry of %s failed", receipt_id)
                entry["next_at"] = time.time() + RETRY_DELAYS_MIN[-1] * 60
