# Architecture

## Overview

grocery-receipt-bot is a Telegram bot run by five agents. The Concierge receives each photo and runs a fixed LangGraph graph (Reader → Auditor → Categoriser → Bookkeeper, with at most one re-read), showing each step to the user. Google Sheets holds the data; a small volume holds pending questions and queued retries.

## Agent graph

The graph was built one agent per pull request, each replacing the matching part of the original single bot while it kept working.

| Agent | Job | Status |
|---|---|---|
| Concierge | Talks to the user in Telegram: live steps, questions, confirmations, retries | **Done** (`agents/concierge.py`), around the graph rather than in it |
| Reader | Reads the photo into structured data with a vision model | **In the graph** (`agents/reader.py`) |
| Auditor | Checks the reading; can send it back to the Reader once | **In the graph** (`agents/auditor.py`) |
| Categoriser | Assigns categories, learning from corrections in the sheet | **In the graph** (`agents/categoriser.py`) |
| Bookkeeper | Checks duplicates, saves when nothing needs the user, handles Undo; the only agent that writes to the sheet | **In the graph** (`agents/bookkeeper.py`) |

```
START -> reader -> auditor -> categoriser -> bookkeeper -> END
           ^          |
           +----------+   only when the total doesn't match, at most AUDITOR_MAX_REREADS (1) times
```

**How the Auditor works.** The check is code: do the items add up to the printed total, allowing for tax added below them? When they don't, the Auditor sends the photo and the Reader's numbered lines to a second model from a different family (Qwen 3.8 27B on Groq). That model returns a diagnosis and a note saying where to look, such as "check lines 5 and 6, they appear in the loyalty savings section below the total". The note may point at lines but never supply a corrected value: the prompt forbids it, and any amount the Reader never read is removed from the note in code. The Reader then reads the photo again with that note and its previous reading, and is told the note can be wrong and the photo is the only source of truth. If the total still doesn't match, or the Auditor's model is unavailable, the receipt goes to the user as before, with lines that repeat another line proposed for removal.

**How the Bookkeeper works.** It reads the sheet and looks for a duplicate: a saved receipt with the same date, total and store (a store that wasn't read doesn't rule out a match). With no duplicate and a total that matches, it saves straight away and the user gets the summary with an Undo button. Otherwise it decides "ask", and the bot shows the review buttons; a save chosen from those buttons also goes through the Bookkeeper. Undo deletes only rows whose Receipt ID matches exactly, and only within 24 hours of the Logged At time, so it needs no stored state and still works after a restart.

**How the Concierge works.** It is not a node: it runs the graph with `stream_case`, which yields after each agent finishes, and edits one status message (a reply to the photo) to show each step. When the graph ends it confirms, asks or explains. If the Reader's models were unavailable, it queues the receipt in `bot_data["retries"]` with the Telegram file ID (Telegram keeps the photo, so nothing is stored) and a background task retries it at 5, 10, 20, 30 and then every 60 minutes for 24 hours. Retries stay silent until the Reader succeeds. Pending choices and the retry queue live in `bot_data`, which `PicklePersistence` saves to `DATA_DIR`, so both survive a restart when `DATA_DIR` is on a volume. Each attempt is its own Langfuse trace in the same session (the Receipt ID), with a `retry_attempt` score.

**How the Categoriser works.** It reads the allowed categories (the **Categories** tab, or the default four until the owner adds one with `/category <name>`) and every saved item with its current category. For each line it looks for the most recent saved item with the same or a truncated name, so a category corrected by hand in the sheet is what it finds. It sends the lines, with those past categories marked "before:", to Gemini as a short text-only request, and is told to follow them unless the line is clearly a different product. Answers outside the allowed list keep the Reader's first guess; if the sheet or the model is unavailable, the Reader's categories are kept.

**PDF receipts.** A retailer's e-receipt PDF is read text first: `receipt_parser.extract_pdf_text` takes the text layer of the first 3 pages (`PDF_MAX_PAGES`), removes runs of 12+ digits such as loyalty-card numbers, and sends that text to Gemini with a note that its lines may be out of order. A PDF with almost no text (a scan) is cut to its first 3 pages and sent as a file instead. The Auditor's audit model only takes images, so on a PDF a mismatch goes straight to the user. Each Reader generation records its `source` (image, `pdf text` or `pdf file`) in Langfuse.

All agents share one record, `ReceiptCase` (`agents/state.py`). Each agent reads it and returns only the fields it changes.

### The Concierge's memory

The Concierge remembers how the household answers its "please check" questions, so it can point out the usual answer. It still asks every time; it never answers for anyone.

- **What is saved:** every answer, as its own row in Postgres (`concierge_answers`): the kind of question, the answer, the answer that was suggested (if any), who answered, the Receipt ID and the trace ID. Saving events rather than a running count means the rule can change later (5 in a row, per person) and be checked against the history.
- **Kinds of question:** the combination of what triggered it: `duplicate`, `mismatch`, `mismatch+repeated`, `duplicate+mismatch`, and so on. One kind always shows the same buttons, so an answer means the same thing each time.
- **The rule:** if the last 3 answers to this kind of question (from anyone in the household) are the same, that answer's button gets a ⭐ and the question says so. Any different answer breaks the streak. `MEMORY_STREAK` changes the 3.
- **Measuring it:** each answer to a marked question gets a `suggestion_followed` score on the receipt's trace, next to `user_choice`. Reading the recent answers is a `db:read recent answers` step in the trace.
- **Failing safe:** without `DATABASE_URL`, or when the database can't be reached, there's no suggestion and the question is asked as before. A failed save is logged and otherwise ignored. At startup the bot logs `Concierge memory ready: N answers saved`, or why it isn't.
- **Why Postgres:** it's in the same Railway project, reachable only over the private network, and supports `pgvector` if a later memory (store notes for the Reader, similar past cases for the Auditor) needs similarity search. The public A2A Reader has no access to it.

### Tracing

With `LANGFUSE_PUBLIC_KEY` and `LANGFUSE_SECRET_KEY` set, each receipt becomes one Langfuse trace:

```
receipt                      (root span, user_id = chat ID, session_id = Receipt ID)
├── reader                   (agent)
│   ├── gemini:<model>       (generation: tokens, latency, ERROR if it failed)
│   └── gemini:<next model>  (only when the first one failed)
├── auditor                  (agent)
│   └── groq:<model>         (only when the total doesn't match)
├── reader                   (agent, re-read with the Auditor's note)
└── auditor                  (agent, final check)
```

Every Google Sheets call is its own `sheet:<what>` step (for example `sheet:read item history` under the Categoriser, `sheet:read saved receipts` and `sheet:append rows` under the Bookkeeper), recording only how many rows were read or written. This shows how sheet time grows with the sheet.

Scores on the trace:
- `outcome`: saved, asked, reader_failed, no_items or save_failed.
- `needed_user`: whether the user had to answer.
- `user_choice`: fix, save or drop, added when the user taps a button.
- `rereads`: how many times the Auditor sent the receipt back, with its diagnosis as the comment.
- `reread_fixed`: whether the re-read made the total match (only on receipts that were re-read).
- `undone`: added to the session (session ID = Receipt ID) when someone taps Undo.
- `categories_changed`: items whose category differs from the Reader's first guess.
- `categories_from_history`: items whose category matched their past category in the sheet.

These scores, plus latency and tokens, are the measurements behind later decisions such as how many re-reads the Auditor may ask for. Image bytes are masked: a trace records only the image's type and size.

---

## Component diagram

```
┌──────────┐  photo / buttons   ┌────────────────────────────────────────────────┐
│ Telegram │ ─────────────────▶ │ bot.py (handlers, allowlist gate)              │
│  (users) │ ◀───────────────── │   └─ agents/concierge.py ── stream_case() ──┐  │
└──────────┘ live steps, replies└─────────────────────────────────────────────│──┘
                                                                              ▼
            agents/graph.py:  reader ──▶ auditor ──▶ categoriser ──▶ bookkeeper
                                 │          │            │               │
                          Gemini vision  Qwen (Groq)  Gemini text   Google Sheets
                                                     + Sheets read   (read, append, Undo)
```

Everything inside a receipt is traced to Langfuse (`tracing.py`); pending questions and retries are saved to `DATA_DIR` by `PicklePersistence`.

---

## Data flow

1. **Telegram webhook/poll** — `python-telegram-bot` polls the Telegram API for new updates.
2. **Photo handler** (`bot.py:handle_photo`) — hands the photo's Telegram file ID to the Concierge (`agents/concierge.py:process_receipt`), which downloads it and runs the graph, editing one status message as each agent finishes.
3. **Reader** (`agents/reader.py`, using `receipt_parser.py:parse_receipt`) — base64-encodes the image, sends a multipart prompt to Gemini Flash REST API, strips any markdown code fences from the response, and returns a plain Python dict.
4. **Auditor, Categoriser and Bookkeeper** (`agents/`, using the checks in `review.py`) — before anything is written, the receipt is checked for (a) a duplicate: a receipt already in the sheet with the same purchase date, total and store, or the same total, store and item names when the date is unreadable; and (b) a total mismatch: items that don't add up to the printed total, allowing for tax added below the items. On a mismatch where the items exceed the total, it looks for up to three lines whose names repeat another line's name and whose amounts account exactly for the excess. If either check fires, the bot replies with inline buttons and keeps the parsed receipt in `bot_data` (saved to disk) until the user chooses; nothing is written until then.
5. **Sheets writer** (`sheets_writer.py:append_receipt`) — creates one spreadsheet row per line item. If the sheet is empty it inserts a header row first. Uses `append_rows` (never `update`) so existing data is never touched.
6. **Confirmation** — the Concierge edits its status message with an HTML summary of what was saved and an Undo button, and sends a copy to the other allowed chats.

---

## Error handling

| Failure | Bot response |
|---|---|
| Gemini API error (after two passes over the model list) | "couldn't analyse that receipt" message |
| Gemini returns no items | "couldn't find any line items" message |
| Sheets API error (auth, quota) | "parsed but couldn't save" message |
| No photo in message | "please send a photo" nudge |
| Possible duplicate or total mismatch | Asks before saving, with buttons (see Review above) |
| Button tapped after a restart or a second time | "no longer open" message; nothing saved |

Errors are logged at ERROR level with the full exception. The bot never crashes — all external calls are wrapped in try/except.

---

## Gemini prompt design

The prompt instructs the model to:
- Return a single JSON object (the request also sets `responseMimeType: application/json`)
- Use `null` for unreadable fields rather than guessing
- Separate line items from totals/tax (which go in top-level fields)
- Default quantity to 1 when not shown

`temperature: 0.1` keeps responses deterministic and reduces hallucination.

The JSON is parsed with a defensive `_extract_json` helper that strips accidental markdown fences before `json.loads`.

---

## Google Sheets strategy

- Uses a **service account** (not OAuth) so the bot can run headlessly with no user interaction.
- The service account JSON is stored as a single environment variable (`GOOGLE_SERVICE_ACCOUNT_JSON`) — never as a file in the repo.
- If cell A1 is empty the header row is inserted once. Otherwise rows append immediately below the last occupied row, anchored at column A. Every row of a receipt shares a Receipt ID of the form `<chat id>-<message id>`.
- All writes use `value_input_option="USER_ENTERED"` so Google Sheets auto-formats numbers and dates.

---

## Deployment

The bot runs as a single `worker` process on Railway (see `Procfile`). No web server is needed — Telegram polling is outbound HTTP, not inbound.

The public Reader (`a2a_reader.py`) is a second Railway service built from the same repo, started with `python a2a_reader.py`. It is a small Starlette web app on the official `a2a-sdk`:

- `GET /.well-known/agent-card.json` describes the agent and its one skill, `read_receipt`. `/.well-known/agent.json` redirects there for older clients.
- `POST /` takes JSON-RPC. A2A 1.0 calls (`SendMessage`) must send the header `A2A-Version: 1.0`; calls without it are treated as 0.3 (`message/send`), which also works.
- It answers each call with one message right away (no long-running task), because a reading takes seconds. Callers should allow at least 30 seconds.
- Before a call reaches the agent, a guard refuses requests without a size, over about 10 MB, over 5 a minute from one caller, or over 100 a day in total (HTTP 411, 413, 429). The caller is the address in `X-Real-IP`, which Railway's edge overwrites so callers can't fake it. The counts live in memory, so a restart resets them.
- Only raw file parts are read. Links are refused rather than fetched, so the server can't be used to reach other addresses.
- It never touches the sheet and needs no Google or Telegram secrets.

All secrets are injected as Railway environment variables. Nothing sensitive is in the codebase.

---

## Scaling considerations (future)

- **Webhook mode** — swap `run_polling()` for `run_webhook()` to reduce latency and avoid the 100-update polling limit. Requires a public HTTPS URL (Railway provides one).
- **Queue** — add a Redis queue if volume justifies it; currently each photo is processed synchronously in the handler coroutine.
- **Multiple sheets** — add a `SHEET_NAME` env var per user group, or route by Telegram chat ID to different tabs.
