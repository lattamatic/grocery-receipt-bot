"""The Concierge's memory: every answer to a "please check" question, kept in Postgres.

Each answer is saved as its own row (an event log), not as a running count, so the rule for
suggesting can change later (3 in a row, 5 in a row, per person) and be re-checked against the
history. The memory is shared by the household: anyone's answer counts.

When the last STREAK answers to the same kind of question agree, the Concierge marks that answer
as the suggestion. It still asks; it never answers for the user.

The memory is optional. Without DATABASE_URL, or when the database can't be reached, there is
simply no suggestion and the question is asked as before.
"""

import logging
import os

import psycopg

from tracing import langfuse

logger = logging.getLogger(__name__)

DATABASE_URL = os.environ.get("DATABASE_URL")
STREAK = int(os.environ.get("MEMORY_STREAK", "3"))
CONNECT_TIMEOUT_S = 5

SCHEMA = """
CREATE TABLE IF NOT EXISTS concierge_answers (
    id          bigserial PRIMARY KEY,
    answered_at timestamptz NOT NULL DEFAULT now(),
    question    text NOT NULL,    -- kind of question, e.g. "duplicate" or "mismatch+repeated"
    answer      text NOT NULL,    -- save | fix | drop
    suggested   text,             -- the answer that was marked as the suggestion, if any
    answered_by bigint NOT NULL,  -- Telegram chat ID
    receipt_id  text NOT NULL,
    trace_id    text
);
CREATE INDEX IF NOT EXISTS concierge_answers_by_question
    ON concierge_answers (question, answered_at DESC);
"""

_schema_ready = False


def question_kind(duplicate: bool, mismatch: bool, repeated: bool) -> str:
    """Name the situation the user is asked about. The same kind always shows the same buttons."""
    parts = [name for name, present in
             (("duplicate", duplicate), ("mismatch", mismatch), ("repeated", repeated)) if present]
    return "+".join(parts) or "other"


async def _connect():
    global _schema_ready
    conn = await psycopg.AsyncConnection.connect(DATABASE_URL, connect_timeout=CONNECT_TIMEOUT_S,
                                                 autocommit=True)
    if not _schema_ready:
        await conn.execute(SCHEMA)
        _schema_ready = True
    return conn


async def check() -> int | None:
    """At startup: connect, create the table if needed, and report how many answers are saved."""
    if not DATABASE_URL:
        logger.info("Concierge memory off: DATABASE_URL is not set")
        return None
    try:
        async with await _connect() as conn:
            (count,) = await (await conn.execute("SELECT count(*) FROM concierge_answers")).fetchone()
    except Exception:
        logger.exception("Concierge memory unavailable at startup; questions will have no suggestion")
        return None
    logger.info("Concierge memory ready: %s answers saved", count)
    return count


async def suggestion(question: str) -> str | None:
    """The answer given the last STREAK times this kind of question came up, if they all agree."""
    if not DATABASE_URL:
        return None
    with langfuse.start_as_current_observation(name="db:read recent answers", as_type="tool",
                                               input={"question": question}) as span:
        try:
            async with await _connect() as conn:
                rows = await (await conn.execute(
                    "SELECT answer FROM concierge_answers WHERE question = %s "
                    "ORDER BY answered_at DESC, id DESC LIMIT %s", (question, STREAK))).fetchall()
        except Exception:
            logger.exception("Concierge memory unavailable; asking without a suggestion")
            span.update(output={"error": "unavailable"}, level="WARNING")
            return None
        answers = [r[0] for r in rows]
        suggested = answers[0] if len(answers) == STREAK and len(set(answers)) == 1 else None
        span.update(output={"answers": len(answers), "suggested": suggested})
        return suggested


async def remember(question: str, answer: str, suggested: str | None, answered_by: int,
                   receipt_id: str, trace_id: str | None) -> bool:
    """Save one answer. A failure is logged and otherwise ignored: the answer itself still counts."""
    if not DATABASE_URL:
        return False
    # Not traced: answers arrive when a button is tapped, outside the receipt's trace. The answer
    # is already scored on that trace as user_choice.
    try:
        async with await _connect() as conn:
            await conn.execute(
                "INSERT INTO concierge_answers "
                "(question, answer, suggested, answered_by, receipt_id, trace_id) "
                "VALUES (%s, %s, %s, %s, %s, %s)",
                (question, answer, suggested, answered_by, receipt_id, trace_id))
    except Exception:
        logger.exception("Could not save the answer for %s", receipt_id)
        return False
    return True
