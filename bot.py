import asyncio
import html
import re
import logging
import os

from dotenv import load_dotenv
from telegram import Update
from telegram.ext import (
    Application,
    ApplicationHandlerStop,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    PersistenceInput,
    PicklePersistence,
    filters,
)

# Must run before the imports below, which read settings from the environment.
load_dotenv()

from agents.bookkeeper import save as bookkeeper_save, undo as bookkeeper_undo
from agents.concierge import ALLOWED_CHAT_IDS, confirm_saved, process_receipt, retry_loop
from review import without_lines
from sheets_writer import UndoExpired, add_category, read_categories
from tracing import langfuse, score

logging.basicConfig(
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    level=logging.INFO,
)
# httpx logs full request URLs at INFO, and Telegram URLs contain the bot token.
logging.getLogger("httpx").setLevel(logging.WARNING)
logger = logging.getLogger(__name__)

TELEGRAM_TOKEN = os.environ["TELEGRAM_TOKEN"]

# Pending choices and queued retries are kept in bot_data and saved here, so they survive
# restarts. On Railway this should be on a volume (DATA_DIR=/data).
DATA_DIR = os.environ.get("DATA_DIR", "data")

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


def _who(update: Update) -> str:
    user = update.effective_user
    return (user.first_name or user.full_name) if user else "Someone"


async def start(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    await update.message.reply_text(
        "Hi! Send me a photo or PDF of a grocery receipt and I'll log every item to your spreadsheet.\n\n"
        f"Your chat ID is {update.effective_chat.id}."
    )


async def category(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """/category lists the categories; /category <name> adds one (bot owner only)."""
    name = " ".join(context.args).strip()
    if not name:
        current = await asyncio.to_thread(read_categories)
        await update.message.reply_text(
            "Categories: " + ", ".join(current) + "\n\nTo add one: /category <name>, e.g. /category Baby"
        )
        return
    if ADMIN_CHAT_ID is None or update.effective_chat.id != ADMIN_CHAT_ID:
        await update.message.reply_text("Only the bot's owner can add categories.")
        return
    if len(name) > 30 or not re.fullmatch(r"[\w&' -]+", name):
        await update.message.reply_text("Please use a short name (up to 30 letters, numbers or spaces).")
        return
    current = await asyncio.to_thread(read_categories)
    if name.lower() in {c.lower() for c in current}:
        await update.message.reply_text(f"{name} is already a category.")
        return
    current = await asyncio.to_thread(add_category, name)
    logger.info("Category %r added by chat %s", name, update.effective_chat.id)
    await update.message.reply_text(
        f"✅ Added the category {name}. New receipts can use it from now on.\n\nCategories: " + ", ".join(current)
    )


async def handle_photo(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Hand the photo to the Concierge, which runs the agents and talks to the user."""
    # A photo sent "as a file" arrives as a document rather than a photo.
    attachment = update.message.photo[-1] if update.message.photo else update.message.document
    logger.info("Receipt image received from chat %s", update.effective_chat.id)
    await process_receipt(context.bot, context.bot_data, {
        # Same ID scheme as the rows already in the sheet: <chat id>-<message id>.
        "receipt_id": f"{update.effective_chat.id}-{update.message.message_id}",
        "chat_id": update.effective_chat.id,
        "photo_message_id": update.message.message_id,
        # Telegram keeps the file, so a retry hours later can download it again by this ID.
        "file_id": attachment.file_id,
        "mime_type": getattr(attachment, "mime_type", None) or "image/jpeg",
        "sender": _who(update),
        "attempt": 0,
    })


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
            "This choice is no longer open: it was already answered. "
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
    await confirm_saved(context.bot, query.message, receipt, rows_saved, entry["receipt_id"],
                        chat_id, entry.get("sender") or _who(update))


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
                other, f"↩️ <b>{html.escape(_who(update))}</b> undid the {what}. Its {result['rows']} rows were removed from the sheet.",
                parse_mode="HTML",
            )
        except Exception:
            logger.exception("Could not tell chat %s about the undo", other)


async def handle_other(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    logger.info("Non-photo message from chat %s", update.effective_chat.id)
    await update.message.reply_text(
        "Please send a photo or PDF of your grocery receipt so I can log it."
    )


_retry_task: asyncio.Task | None = None


async def _post_init(app: Application) -> None:
    # Retry receipts the Reader couldn't read, including ones queued before a restart.
    # A plain asyncio task, cancelled in _post_stop: Application.create_task warns when used
    # before the application is running, and wouldn't stop the loop on shutdown.
    global _retry_task
    _retry_task = asyncio.create_task(retry_loop(app.bot, app.bot_data))
    queued = len(app.bot_data.get("retries", {}))
    if queued:
        logger.info("%s receipts waiting for a retry", queued)


async def _post_stop(_: Application) -> None:
    if _retry_task:
        _retry_task.cancel()


async def _flush_traces(_: Application) -> None:
    langfuse.flush()


def main() -> None:
    os.makedirs(DATA_DIR, exist_ok=True)
    persistence = PicklePersistence(
        os.path.join(DATA_DIR, "bot_state.pickle"),
        store_data=PersistenceInput(bot_data=True, chat_data=False, user_data=False, callback_data=False),
    )
    app = (
        Application.builder()
        .token(TELEGRAM_TOKEN)
        .persistence(persistence)
        .post_init(_post_init)
        .post_stop(_post_stop)
        .post_shutdown(_flush_traces)
        .build()
    )
    app.add_handler(MessageHandler(filters.ALL, gate), group=-1)
    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("category", category))
    app.add_handler(MessageHandler(filters.PHOTO | filters.Document.IMAGE | filters.Document.PDF, handle_photo))
    app.add_handler(MessageHandler(~filters.COMMAND, handle_other))
    app.add_handler(CallbackQueryHandler(handle_review, pattern=r"^(fix|save|drop):"))
    app.add_handler(CallbackQueryHandler(handle_undo, pattern=r"^undo:"))
    logger.info("Bot started, polling for updates...")
    app.run_polling(allowed_updates=["message", "callback_query"])


if __name__ == "__main__":
    main()
