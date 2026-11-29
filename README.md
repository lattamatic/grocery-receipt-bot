# grocery-receipt-bot

A Telegram bot that reads grocery receipt photos and logs every line item to Google Sheets — automatically, using AI vision.

Send a receipt photo → the bot extracts store name, date, items, prices → appends rows to your spreadsheet → confirms with a summary.

## Why this exists

Our household tracks grocery spending at item level, and nobody wants to type receipts into a spreadsheet. A no-code n8n workflow proved the idea, then its free trial ended. This is the rebuild: same one-gesture experience in Telegram, same spreadsheet, no new subscription.

- **Product case study:** [docs/PRODUCT.md](docs/PRODUCT.md) covers the problem, users, decisions and trade-offs, what testing showed, and what comes next.
- **Technical design:** [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md)

## What the user sees

1. Send a photo of a receipt to the bot.
2. The bot replies to the photo and updates that message as each agent works ("📖 Reading…", "🔎 Read 8 lines. Checking the total…", "🔁 Something didn't add up: … Reading the receipt again…", "💾 Total checks out. Looking for duplicates and saving…"), then shows a summary of the items saved and the receipt total, with an **↩️ Undo** button that removes the receipt's rows for 24 hours.
3. Everyone else on the allowlist gets a copy of the summary ("📋 Name logged a receipt"), also with Undo, and is told if a receipt is undone.
4. If something looks wrong, the bot asks before saving anything:
   - **Possible duplicate:** a receipt with the same date, total and store is already in the sheet. Buttons: *Save anyway* / *Don't save*.
   - **Total doesn't match:** the items don't add up to the printed total. If some lines look like repeats of other lines and removing them makes the total match, the bot lists them and offers *Remove N lines and save*. Otherwise it offers *Save* / *Don't save*.
5. If the reading service is unavailable, the bot says so once, keeps retrying for up to 24 hours (5, 10, 20, 30, then every 60 minutes) and replies to the original photo when it's done, or says something isn't working if it gives up. Nobody has to resend.
6. Tax printed below the items is recognised, so it doesn't trigger a warning.
7. Each item gets one of the household's categories. The Categoriser looks up items bought before and treats the category they have in the sheet now as a strong hint, so fixing a category in the sheet once teaches it for next time.
8. `/category` lists the categories; the owner (`ADMIN_CHAT_ID`) can add one with `/category Baby`. Categories live in a **Categories** tab, created on first use.
9. Any message without a photo gets a nudge to send one.

---

## How it works

```
You (Telegram)
    │
    │  photo of receipt
    ▼
Telegram Bot (Python)
    │
    │  image bytes
    ▼
Agent graph (LangGraph)  ←── Reader reads, Auditor checks and can ask for one re-read
    │
    ▼
Google Gemini Flash  ←── free vision AI
    │
    │  structured JSON
    ▼
Google Sheets  ←── appends one row per line item
    │
    ▼
Confirmation message back to you
```

---

## Columns written to the spreadsheet

| Column | Description |
|---|---|
| Receipt ID | `<Telegram chat ID>-<message ID>`, shared by all rows of one receipt |
| Purchase Date | Date on the receipt (YYYY-MM-DD) |
| Store | Store name from the receipt |
| Item | Product description as printed |
| Category | Groceries, Personal care, Household or Other |
| Quantity | Number of units |
| Unit Price | Price per unit |
| Total Price | Line total (discount lines are negative) |
| Currency | ISO code read from the receipt, falling back to `DEFAULT_CURRENCY` |
| Receipt Total | Full receipt total |
| Logged At | UTC timestamp when the bot saved the row |

The bot only **appends** rows — it never deletes or overwrites existing data.

---

## Stack

| Layer | Technology | Cost |
|---|---|---|
| Trigger | Telegram Bot API | Free |
| AI Vision | Google Gemini Flash | Free tier |
| Storage | Google Sheets | Free |
| Hosting | Railway (one worker process) | Existing plan |
| Agents | LangGraph | Free (open source) |
| Auditor model | Qwen 3.8 27B on Groq | Free tier |
| Tracing | Langfuse Cloud | Free tier |

---

## Setup

### 1. Clone the repo

```bash
git clone https://github.com/lattamatic/grocery-receipt-bot.git
cd grocery-receipt-bot
```

### 2. Install dependencies (local dev)

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 3. Create `.env`

```bash
cp .env.example .env
```

Fill in the values — see [Environment variables](#environment-variables) below.

### 4. Run locally

```bash
python bot.py
```

---

## Environment variables

| Variable | Where to get it |
|---|---|
| `TELEGRAM_TOKEN` | [@BotFather](https://t.me/BotFather) on Telegram |
| `GEMINI_API_KEY` | [Google AI Studio](https://aistudio.google.com) → Get API key |
| `SPREADSHEET_ID` | The long ID in your Google Sheet URL |
| `SHEET_NAME` | Tab name in the spreadsheet (default: `Sheet1`) |
| `DEFAULT_CURRENCY` | Optional. Currency used when the receipt does not show one (default: `EUR`) |
| `GEMINI_MODELS` | Optional. Comma-separated Gemini model IDs tried in order (default: `gemini-3.5-flash-lite,gemini-3.5-flash`) |
| `ALLOWED_CHAT_IDS` | Optional. Comma-separated Telegram chat IDs allowed to use the bot; empty means anyone. `/start` shows your chat ID |
| `ADMIN_CHAT_ID` | Optional. Chat ID that gets a Telegram alert when a chat outside the allowlist messages the bot |
| `GROQ_API_KEY` | Optional. Lets the Auditor ask Qwen on Groq why a receipt doesn't add up, and send it back for a re-read |
| `AUDITOR_MODEL` | Optional. Groq vision model for the Auditor (default `qwen/qwen3.8-27b`) |
| `AUDITOR_MAX_REREADS` | Optional. Re-reads the Auditor may ask for before the user decides (default `1`) |
| `DATA_DIR` | Optional. Where pending choices and queued retries are saved so they survive restarts (default `data`; on Railway, a volume at `/data`) |
| `LANGFUSE_PUBLIC_KEY`, `LANGFUSE_SECRET_KEY` | Optional. Turn on Langfuse tracing; one trace per receipt |
| `LANGFUSE_BASE_URL` | Optional. Langfuse region (default `https://cloud.langfuse.com`) |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Full JSON from your Google Cloud service account key (see below) |

### Google Service Account setup

1. [Google Cloud Console](https://console.cloud.google.com) → create project `receipt-bot`
2. Enable **Google Sheets API**
3. IAM & Admin → Service Accounts → Create (`receipt-bot`)
4. Keys tab → Add Key → JSON → download
5. Share your Google Sheet with the service account email (Editor access)
6. Copy the entire JSON content into `GOOGLE_SERVICE_ACCOUNT_JSON`

---

## Deploy to Railway

1. Push this repo to GitHub
2. Railway → New Project → Deploy from GitHub repo
3. Add all environment variables in Railway's Variables tab
4. Set the start command to `python bot.py` or Railway will use the `Procfile` automatically

---

## Project structure

```
grocery-receipt-bot/
├── bot.py               # Telegram handlers, allowlist gate and entry point
├── receipt_parser.py    # Gemini vision API call and JSON extraction
├── sheets_writer.py     # Google Sheets append logic
├── review.py            # Duplicate and total checks run before saving
├── tracing.py           # Langfuse setup, agent spans and scores
├── agents/
│   ├── graph.py         # The fixed graph: reader -> auditor, with one optional re-read
│   ├── state.py         # ReceiptCase: the record all agents share
│   ├── reader.py        # Reader agent: photo -> structured receipt (Gemini)
│   ├── auditor.py       # Auditor agent: checks the total, asks Qwen for a hint, sends back once
│   ├── bookkeeper.py    # Bookkeeper agent: duplicate check, the only writer to the sheet, Undo
│   ├── categoriser.py   # Categoriser agent: categories from the sheet's history as a strong hint
│   └── concierge.py     # Concierge agent: live steps, questions, confirmations, retries
├── requirements.txt
├── Procfile             # Railway process definition
├── .env.example         # Template for environment variables
├── .gitignore
└── docs/
    ├── ARCHITECTURE.md  # Detailed technical design
    └── PRODUCT.md       # Product case study
tests/
├── test_review.py       # Unit tests for review.py (python -m unittest discover tests)
├── test_graph.py        # Graph and tracing tests with a fake Gemini and Groq
├── test_bookkeeper.py   # Save decisions, duplicate rule, Undo
├── test_concierge.py    # Live steps, asking, copies, retries
└── test_categoriser.py  # History matching, applying the model's answer, fallbacks
```
