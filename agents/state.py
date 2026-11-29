from typing import TypedDict


class ReceiptCase(TypedDict, total=False):
    """The shared record every agent reads from and writes to.

    Each agent returns only the keys it changes; LangGraph merges them in.
    """

    # Set by the Concierge (today: bot.py) when the photo arrives.
    receipt_id: str
    chat_id: int
    image: bytes
    mime_type: str

    # Set by the Reader.
    receipt: dict | None
    model: str | None
    error: str | None

    # Set by the Auditor.
    audit: dict  # status ("ok" | "tax_on_top" | "mismatch"), items_sum, diagnosis, repeated
    hint: str | None  # note for the Reader; when set, the graph sends the receipt back for a re-read
    rereads: int

    # Set by the Categoriser.
    categorised: dict  # changed, with_history, followed_history

    # Set by the Bookkeeper.
    decision: str  # "saved" | "ask" | "save_failed"
    saved_rows: int
    duplicate: dict | None
