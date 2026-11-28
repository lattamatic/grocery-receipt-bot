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
