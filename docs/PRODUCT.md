# Product case study: grocery-receipt-bot

How a two-person household kept its grocery log alive after the automation tool it ran on became a paid subscription, and how I then rebuilt the bot as a small team of AI agents: to make it better at catching its own mistakes, and to learn how agents work together.

## Summary

| | |
|---|---|
| **Problem** | Logging grocery spend item by item is useful, and nobody wants to type it |
| **Users** | Two people in one household, sharing one spreadsheet |
| **Solution** | Send a receipt photo to a Telegram bot. Five agents read it, check it, categorise it and log every line item in Google Sheets |
| **My role** | Product owner and tech lead: scope, every product decision, acceptance testing, PR review. The code was written with an AI coding assistant |
| **Status** | Live. Version 1 (one bot) replaced an n8n workflow; version 2 (five agents) replaced version 1, one agent at a time |
| **Running cost** | No new subscriptions: free AI tiers (Gemini, Groq), free Sheets, free Langfuse tier, a worker on a hosting plan I already had |

## The problem

We wanted to know what we spend on groceries at item level: not "€80 at the supermarket" but what the €80 was. Bank statements stop at the receipt total. Typing each line into a spreadsheet takes minutes per receipt, and a habit that costs minutes per shop does not survive a busy week.

I first solved this with a no-code workflow in n8n: Telegram trigger, vision model, Google Sheets. It worked, and it proved the idea. Then the 14-day trial ended. The question became whether a workflow with six nodes and two users justified a monthly subscription, or whether it could be rebuilt to run on things I already had.

## Users and the job to be done

> When I get home with a receipt, I want to capture it in one gesture, so that our spending log stays complete without either of us doing data entry.

Two constraints came from the users rather than the technology:

- **No new app.** Both of us already use Telegram. A capture flow that needs a new install or login would lose the second user.
- **One shared log.** Both people write to the same sheet, and the sheet is where analysis happens. The bot is a way in, not a destination.

## Goals and non-goals

**Goals**

1. Same experience as the n8n version: send a photo, get a confirmation.
2. No new recurring cost.
3. Continuity of data: new rows look exactly like the rows already in the sheet.
4. The bot catches its own likely mistakes and either fixes them or asks, instead of saving bad rows.
5. (Version 2) Every step is observable, so decisions can be made from measurements rather than guesses.

**Non-goals (for now)**

- Budgets, charts or dashboards. The spreadsheet already does this.
- Receipts other than groceries, or multi-household use.
- Perfect extraction. The aim is to be right most of the time and honest when not.

---

## Version 1: one bot

```
Receipt photo in Telegram  →  vision model extracts JSON  →  one row per item in Google Sheets  →  summary reply
```

**Key decisions**

| Decision | Why | What it costs |
|---|---|---|
| Keep Telegram as the only interface | Zero onboarding for either user; the habit from the n8n version carries over unchanged | No rich UI for corrections; fixes happen in the sheet |
| Keep the existing sheet schema exactly | Weeks of history stay usable with no migration | The schema inherited some choices I might not make from scratch |
| Free-tier Gemini, lighter model first, larger one as fallback | Meets "no new cost"; in testing the larger free-tier models were often overloaded while the lighter one answered in seconds | Capacity is not guaranteed |
| Append-only writes | The bot can never damage existing data, which made it safe to point at the real sheet from day one | Mistakes that get through must be cleaned by hand, so checks happen before saving |
| Ask before saving when something looks wrong | A possible duplicate or a total that doesn't add up is shown with a proposed fix and one-tap buttons | One extra tap on the receipts that need it |
| Allowlist of chat IDs, with an alert to me when anyone else tries | The bot writes to a personal sheet | A new user needs a one-time setup step |

**What testing showed**

- **Model availability mattered more than model quality.** A real receipt failed after about 100 seconds on an overloaded model. Timing six models side by side changed the design from "pick the best model" to "use an ordered fallback list".
- **A warning is not a fix.** A butcher's receipt seemed €1.44 short; it was tax added below the items, so the check learned to accept items plus tax. Two weeks in, a hand review of all 62 saved items found 8 bad rows: one receipt sent twice, and two stray lines on another. The warning had fired, but the rows were already saved. That changed the design from "save, then warn" to "check, then ask".
- **Hidden migration work.** A retired model, a webhook still pointing at the old workflow, and a different column layout were all invisible in the six-box diagram I started from.

---

## Version 2: a team of agents

### Why rebuild something that worked

Two reasons, and I was explicit that both counted:

1. **Learning.** I wanted to understand how agents hand work to each other, where they fail, and how to observe them, on a product I use every week rather than a demo.
2. **Product.** Version 1's failures each had a different cause: misreading the photo, numbers that don't add up, duplicates, wrong categories, an unavailable model. In one bot they were tangled in one function. Giving each concern an owner made each one testable, traceable and improvable on its own.

### The agents

```
          ┌────────────────────────── Concierge ───────────────────────────┐
photo ──▶ │  reader ──▶ auditor ──▶ categoriser ──▶ bookkeeper  ──▶ reply   │
          │     ▲          │                                                │
          │     └──────────┘  one re-read, with a note, if the total is off │
          └─────────────────────────────────────────────────────────────────┘
```

| Agent | Job | How it works | Why it exists |
|---|---|---|---|
| **Concierge** | Everything the user sees | Code around the graph: live progress, questions, confirmations, retries | One voice to the user, however many agents work behind it |
| **Reader** | Photo → structured receipt | Gemini vision | Reading is the hardest step and the most likely to fail |
| **Auditor** | Is the reading right? | Code checks the total; on a mismatch, a different model family (Qwen on Groq) looks at the photo and writes a note for one re-read | A second pair of eyes that doesn't share the Reader's blind spots |
| **Categoriser** | One category per item | Gemini text, with each item's past category in the sheet as a strong hint | Learns from corrections without anyone retraining anything |
| **Bookkeeper** | The only writer to the sheet | Code: duplicate check, save, Undo | One place that can damage data, so one place to make safe |

All agents share one record (the "receipt case") and run in a fixed LangGraph graph. Every receipt is one Langfuse trace, with a step per agent, a step per model call and a step per spreadsheet call.

### How I ran the rebuild

- **One agent per pull request, while the bot stayed live.** I chose this over a big-bang rewrite because that is how a real product with users changes: each PR replaced one part of the old bot and shipped on its own. Five agent PRs plus three follow-ups, each reviewed and merged by me, each tested live before the next.
- **Measure before changing.** The first PR changed nothing users could see. It only added tracing and scores, so later decisions had a baseline.
- **Fixed graph first, supervisor later.** A supervisor agent that decides the order of work is more flexible, but harder to test and to reason about. For a pipeline with a known order, a fixed graph was enough. I've kept the supervisor pattern for future use cases where the order genuinely varies.

### Decisions I made

| Decision | Options considered | What I chose and why |
|---|---|---|
| Auditor's model | Same model as the Reader; another Gemini; another provider | **A different family (Qwen 3.8 27B on Groq, free tier).** Same-family checking tends to agree with its own mistakes. Cost: a second provider and a second rate limit to depend on |
| Re-reads before asking the user | 0 to 3 | **1, and measure.** Each re-read costs time and free-tier calls; `rereads` and `reread_fixed` scores will show whether more would help |
| What the Auditor tells the Reader | A specific hint; a plain "read again" | **A specific hint**, later tightened (see below) |
| When the Auditor is happy | Ask every time; save with Undo | **Save automatically with a 24-hour Undo.** Better for the user, and `undone` shows how often auto-save was wrong |
| Who sees what | Each sees their own; both get copies | **Both get every confirmation**, with Undo; each person approves their own receipts |
| While agents work | One "Analysing…" message; live steps | **Live steps.** Users of AI products should see what is happening, and it costs nothing: they are message edits, not model calls |
| When the reading model is down | Ask the user to resend; retry | **Say so once, retry for 24 hours, reply to the original photo**, then say clearly if it gave up |
| Categories | Fixed four; user-defined | **Keep four, let me add more with `/category`** (only me) |
| How categories learn | From the sheet; from Telegram rules | **From the sheet, as a strong hint.** The sheet is where corrections already happen |
| Loyalty-card savings | Record them; ignore them | **Ignore them** |
| What counts as a duplicate | Date + total; + store; same photo | **Same date, total and store** |
| Growing sheet cost | Cache, read less, keep a lookup | **Measure first.** Each sheet call is now its own traced step |

### What testing showed

- **A confident second opinion can make things worse.** In a live test, Qwen said a line read as 0.34 "is 0.74". The photo says 0.34, and the Reader, which had read it correctly, changed it to 0.74 on its re-read. The safety net held (a re-read that doesn't fix the total is never saved, so I was asked), but the hint made the reading worse. I changed the rule to **"point, don't answer"**: the Auditor may say which lines to look at but never what the value is (enforced in code, not only in the prompt), and the Reader is told the photo outranks the note. Re-running the same receipt: the correct value survived 3 of 3 times. The loyalty-card case the hint was built for: still fixed 3 of 3 times.
- **The original bug was a loyalty section, not repeated lines.** Two lines I had first read as "repeats" were a "with your card you saved" section below the total. The Reader now skips sections outside the purchase list, and when it doesn't, the Auditor's note points at that section by name.
- **The model is a minority of the wait.** On one receipt, Gemini took 1.9 s of 4.4 s; downloading the photo and reading the spreadsheet took the rest. Later the Bookkeeper (2.2 s, two spreadsheet calls) took longer than the Reader.
- **"Strong hint" behaves as designed, which can surprise.** After adding a Baby category, baby wipes went to Baby, but nappies stayed in Personal care, because that is what the sheet said. One correction in the sheet changes it from then on.
- **Free tiers have shapes, not just sizes.** Groq allows 8,000 tokens per minute and one audit uses about 1,700, so back-to-back tests hit the limit. For two people it never matters; the Auditor skips the re-read and asks instead.
- **State has to live somewhere.** Pending questions and the retry queue live on a small Railway volume. A question asked before a restart could still be answered after it.

### What is measured now

Every receipt trace carries:
- `outcome`
- `needed_user` and `user_choice`
- `rereads` and `reread_fixed`
- `categories_changed` and `categories_from_history`
- `retry_attempt`
- `undone`, recorded on the receipt's session

It also records latency and tokens per agent and per model call, and how many rows each spreadsheet call reads or writes. These answer the questions I deferred: is one re-read enough, how often is auto-save undone, how often does the Categoriser overrule the Reader, and when does the growing sheet start to cost real time.

| Metric | Target |
|---|---|
| Receipts that need the user (`needed_user`) | Under 10%, trending down |
| Re-reads that fix the total (`reread_fixed`) | Over half; otherwise the re-read isn't worth its time |
| Auto-saved receipts that get undone (`undone`) | Under 5% |
| Captures that fail even after retries | Under 1% |
| Monthly running cost | No new spend |

## Known limitations

- **No labelled test set yet.** Accuracy claims come from a handful of real and generated receipts, not a benchmark.
- **Duplicate detection depends on reading date, total and store correctly.** The user can always save anyway.
- **Corrections only through the sheet.** There is no "that's wrong" reply in Telegram yet.
- **Free tiers change without notice.** One model was retired between the n8n version and version 1; rate limits shape behaviour.
- **Privacy.** Receipt photos go to two AI providers (Google and Groq); traces keep only the image's size, never the image.
- **Every receipt reads the whole spreadsheet.** Now measured; not yet optimised.
- **Pending questions and retries need the persistent disk.** Without the volume, a redeploy loses them.

## What I would do next

1. **A labelled set of real receipts in Langfuse**, to compare models and prompts on accuracy rather than on a few examples.
2. **Corrections by reply** ("that's Baby", "total is 27.61"), so fixes don't require opening the sheet, and so the Categoriser learns faster.
3. **A monthly summary message**, so the log pays the user back without opening a spreadsheet.
4. **A supervisor agent** for use cases where the order of work genuinely varies (for example, non-grocery receipts or questions about spending).

## What I took from this

- **A no-code prototype was the right first step.** It validated the habit before any code existed.
- **"Replicate the workflow" hid most of the real work.** The diagram showed six boxes; the migration was in the schema, the retired model and the webhook.
- **Agents are a way to give each failure an owner.** The value wasn't "more AI"; it was that each kind of mistake now has one place to be caught, traced and fixed.
- **Trace before you change.** Instrumenting first turned "should the Auditor get more re-reads?" from an opinion into a number to watch.
- **A second model is not automatically a check.** It is another opinion, and a confident wrong one can override a correct first answer. The fix was a product rule (point, don't answer), not a better model.
- **Decide the failure states.** Undo windows, retry limits and what the user is told when something gives up were product decisions, and the ones users notice most.
- **Reviewing through pull requests kept me in the decision seat.** Each change arrived with its test status and open questions, every product choice was mine, and nothing shipped unreviewed.
