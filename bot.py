import html
import io
import logging
import os
import secrets

from dotenv import load_dotenv
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

# Must run before the imports below, which read settings from the environment.
load_dotenv()

from langfuse import propagate_attributes

from agents.bookkeeper import save as bookkeeper_save, undo as bookkeeper_undo
from agents.graph import run_case
from review import check_total, without_lines
from sheets_writer import DEFAULT_CURRENCY, UndoExpired
from tracing import langfuse, score

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# httpx logs full request URLs at INFO, and Telegram URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]

# Optional comma-separated chat IDs allowed to use the bot. Empty = anyone.
ALLOWED_CHAT_IDS = {
    int(x) for x in os.environ.get("ALLOWED_CHAT_IDS", "").split(",") if x.strip()
}


# Optional chat ID that is told when a chat outside the allowlist messages the bot.
ADMIN_CHAT_ID = int(os.environ["ADMIN_CHAT_ID"]) if os.environ.get("ADMIN_CHAT_ID") else None

_alerted_chats: set[int] = set()


async def gate(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Runs before every handler; blocks chats outside the allowlist."""
    chat = update.effective_chat
    if not ALLOWED_CHAT_IDS or chat.id in ALLOWED_CHAT_IDS:
        return

    logger.warning("Blocked message from chat %s", chat.id)
    await update.message.reply_text(
        f"Sorry, this bot is private. Your chat ID is {chat.id}."
    )

    # One alert per chat per run, so a persistent stranger cannot flood the owner.
    if ADMIN_CHAT_ID and chat.id not in _alerted_chats:
        _alerted_chats.add(chat.id)
        user = update.effective_user
        who = html.escape(user.full_name) if user else "Unknown"
        if user and user.username:
            who += f" (@{html.escape(user.username)})"
        kind = "a photo" if update.message.photo or update.message.document else "a message"
        try:
            await context.bot.send_message(
                ADMIN_CHAT_ID,
                f"🔒 Someone outside the allowlist sent {kind} to the receipt bot.\n"
                f"Name: {who}\nChat ID: <code>{chat.id}</code>\n\n"
                "Nothing was saved. To allow them, add this ID to ALLOWED_CHAT_IDS.",
                parse_mode="HTML",
            )
        except Exception:
            logger.exception("Could not alert the admin chat")

    raise ApplicationHandlerStop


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


def _review_text(receipt: dict, duplicate: dict | None, repeated: list[int]) -> str:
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
    return "\n".join(parts)


def _review_buttons(token: str, duplicate: dict | None, repeated: list[int]) -> InlineKeyboardMarkup:
    rows = []
    if repeated:
        rows.append([InlineKeyboardButton(f"Remove {len(repeated)} lines and save", callback_data=f"fix:{token}")])
        rows.append([InlineKeyboardButton("Save as read", callback_data=f"save:{token}")])
    else:
        rows.append([InlineKeyboardButton("Save anyway" if duplicate else "Save", callback_data=f"save:{token}")])
    rows.append([InlineKeyboardButton("Don't save", callback_data=f"drop:{token}")])
    return InlineKeyboardMarkup(rows)


def _undo_button(receipt_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup([[InlineKeyboardButton("↩️ Undo", callback_data=f"undo:{receipt_id}")]])


def _who(update: Update) -> str:
    user = update.effective_user
    return html.escape(user.first_name or user.full_name) if user else "Someone"


async def _confirm_saved(update: Update, context: ContextTypes.DEFAULT_TYPE, message,
                         receipt: dict, rows_saved: int, receipt_id: str) -> None:
    """Show the saved summary with Undo to the sender, and send a copy to everyone else allowed."""
    text = _summary(receipt, rows_saved)
    await message.edit_text(text, parse_mode="HTML", reply_markup=_undo_button(receipt_id))
    for other in ALLOWED_CHAT_IDS - {update.effective_chat.id}:
        try:
            await context.bot.send_message(
                other, f"📋 <b>{_who(update)}</b> logged a receipt.\n\n{text}",
                parse_mode="HTML", reply_markup=_undo_button(receipt_id),
            )
        except Exception:
            logger.exception("Could not send a copy to chat %s", other)


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Hi! Send me a photo of a grocery receipt and I'll log every item to your spreadsheet.\n\n"
        f"Your chat ID is {update.effective_chat.id}."
    )


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    chat_id = update.effective_chat.id
    # Same ID scheme as the rows already in the sheet: <chat id>-<message id>.
    receipt_id = f"{chat_id}-{update.message.message_id}"

    # One trace per receipt; every agent and model call below is nested inside it.
    with propagate_attributes(user_id=str(chat_id), session_id=receipt_id, trace_name="receipt"):
        with langfuse.start_as_current_observation(name="receipt", as_type="chain") as root:
            outcome = await _process_photo(update, context, receipt_id)
            root.update(output={"outcome": outcome})
            trace_id = langfuse.get_current_trace_id()
    score(trace_id, "outcome", outcome, "CATEGORICAL")
    score(trace_id, "needed_user", 1 if outcome == "asked" else 0, "BOOLEAN")


async def _process_photo(update: Update, context: ContextTypes.DEFAULT_TYPE, receipt_id: str) -> str:
    """Handle one photo and return the outcome recorded on the trace."""
    msg = await update.message.reply_text("Got it! Analysing your receipt...")
    chat_id = update.effective_chat.id

    # A photo sent "as a file" arrives as a document rather than a photo.
    attachment = update.message.photo[-1] if update.message.photo else update.message.document
    logger.info("Receipt image received from chat %s", chat_id)
    tg_file = await context.bot.get_file(attachment.file_id)
    buf = io.BytesIO()
    await tg_file.download_to_memory(buf)

    case = await run_case({
        "receipt_id": receipt_id,
        "chat_id": chat_id,
        "image": buf.getvalue(),
        "mime_type": getattr(attachment, "mime_type", None) or "image/jpeg",
    })

    if case.get("error") == "unavailable":
        await msg.edit_text(
            "Sorry, I couldn't analyse that receipt right now. Please try again in a minute."
        )
        return "reader_failed"
    if case.get("error") == "no_items":
        await msg.edit_text(
            "I couldn't find any line items on that receipt. "
            "Try a clearer or better-lit photo."
        )
        return "no_items"
    receipt = case["receipt"]

    # The Auditor checked the total (and may have had the Reader read it again); the Bookkeeper
    # checked for duplicates and saved the receipt unless something needs the user.
    audit = case.get("audit") or {}
    status = audit.get("status", "ok")
    repeated = audit.get("repeated") or []
    duplicate = case.get("duplicate")
    trace_id = langfuse.get_current_trace_id()
    score(trace_id, "rereads", audit.get("rereads", 0), "NUMERIC", comment=audit.get("diagnosis"))
    if audit.get("rereads"):
        score(trace_id, "reread_fixed", 1 if status != "mismatch" else 0, "BOOLEAN")

    if case.get("decision") == "saved":
        await _confirm_saved(update, context, msg, receipt, case["saved_rows"], receipt_id)
        return "saved"
    if case.get("decision") == "save_failed":
        await msg.edit_text(
            "I read the receipt but couldn't save it to Google Sheets. Nothing was added."
        )
        return "save_failed"

    # Decision "ask": a possible duplicate, or a total that still doesn't match.
    token = secrets.token_hex(4)
    context.bot_data.setdefault("pending", {})[token] = {
        "receipt": receipt,
        "receipt_id": receipt_id,
        "chat_id": chat_id,
        "repeated": repeated,
        "trace_id": trace_id,
    }
    logger.info(
        "Asking before saving %s (duplicate=%s, mismatch=%s, repeated=%s)",
        receipt_id, bool(duplicate), status == "mismatch", len(repeated),
    )
    await msg.edit_text(
        _review_text(receipt, duplicate, repeated),
        parse_mode="HTML",
        reply_markup=_review_buttons(token, duplicate, repeated),
    )
    return "asked"


async def handle_review(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    chat_id = update.effective_chat.id
    if ALLOWED_CHAT_IDS and chat_id not in ALLOWED_CHAT_IDS:
        await query.answer("This bot is private.")
        return

    action, _, token = (query.data or "").partition(":")
    pending = context.bot_data.get("pending", {})
    entry = pending.get(token)
    if not entry or entry["chat_id"] != chat_id:
        await query.answer()
        await query.edit_message_text(
            "This choice is no longer open: it was already answered, or the bot restarted. "
            "Send the photo again if it still needs saving."
        )
        return
    pending.pop(token)
    await query.answer()
    # The user's answer is scored on the receipt's original trace.
    score(entry.get("trace_id"), "user_choice", action, "CATEGORICAL")

    if action == "drop":
        logger.info("Receipt %s not saved at the user's request", entry["receipt_id"])
        await query.edit_message_text("👍 Not saved. Nothing was added to the sheet.")
        return

    receipt = entry["receipt"]
    if action == "fix":
        receipt = without_lines(receipt, entry["repeated"])
    try:
        rows_saved = await bookkeeper_save(receipt, entry["receipt_id"])
    except Exception:
        logger.exception("Sheets write failed")
        await query.edit_message_text(
            "I couldn't save it to Google Sheets. Nothing was added; please send the photo again."
        )
        return
    await _confirm_saved(update, context, query.message, receipt, rows_saved, entry["receipt_id"])


async def handle_undo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    query = update.callback_query
    chat_id = update.effective_chat.id
    if ALLOWED_CHAT_IDS and chat_id not in ALLOWED_CHAT_IDS:
        await query.answer("This bot is private.")
        return
    receipt_id = (query.data or "").partition(":")[2]

    try:
        result = await bookkeeper_undo(receipt_id)
    except UndoExpired:
        await query.answer(
            "Undo only works for 24 hours after saving. You can still delete the rows in the sheet.",
            show_alert=True,
        )
        return
    except Exception:
        logger.exception("Undo failed for %s", receipt_id)
        await query.answer("I couldn't reach the sheet. Please try again in a minute.", show_alert=True)
        return
    await query.answer()

    original = query.message.text_html if query.message else ""
    if not result["rows"]:
        await query.edit_message_text(f"{original}\n\n<i>Already undone: these rows are no longer in the sheet.</i>",
                                      parse_mode="HTML")
        return

    logger.info("Receipt %s undone by chat %s (%s rows)", receipt_id, chat_id, result["rows"])
    score(None, "undone", 1, "BOOLEAN", session_id=receipt_id)
    await query.edit_message_text(
        f"{original}\n\n↩️ <b>Undone.</b> Removed {result['rows']} rows from the sheet.", parse_mode="HTML"
    )
    what = html.escape(f"{result['store'] or 'a'} receipt" + (f" from {result['date']}" if result["date"] else ""))
    for other in ALLOWED_CHAT_IDS - {chat_id}:
        try:
            await context.bot.send_message(
                other, f"↩️ <b>{_who(update)}</b> undid the {what}. Its {result['rows']} rows were removed from the sheet.",
                parse_mode="HTML",
            )
        except Exception:
            logger.exception("Could not tell chat %s about the undo", other)


async def handle_other(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.info("Non-photo message from chat %s", update.effective_chat.id)
    await update.message.reply_text(
        "Please send a photo of your grocery receipt so I can log it."
    )


async def _flush_traces(_: Application) -> None:
    langfuse.flush()


def main() -> None:
    app = Application.builder().token(TELEGRAM_TOKEN).post_shutdown(_flush_traces).build()
    app.add_handler(MessageHandler(filters.ALL, gate), group=-1)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE, handle_photo))
    app.add_handler(MessageHandler(~filters.COMMAND, handle_other))
    app.add_handler(CallbackQueryHandler(handle_review, pattern=r"^(fix|save|drop):"))
    app.add_handler(CallbackQueryHandler(handle_undo, pattern=r"^undo:"))
    logger.info("Bot started, polling for updates...")
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
