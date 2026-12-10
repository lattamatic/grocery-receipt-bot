"""The Reader agent on its own, as a public A2A (Agent-to-Agent) endpoint.

Other agents find it through its agent card at /.well-known/agent-card.json and send it a
receipt photo or PDF as a file part over JSON-RPC. It answers with the receipt as structured
data. It is the same Reader the Telegram bot uses: nothing is saved and the sheet is never
touched.

The endpoint is open, so two limits protect the free Gemini quota: a few requests per minute
from each caller, and a daily cap for everyone together.

Run with: python a2a_reader.py (Railway passes PORT; set A2A_PUBLIC_URL to the public address).
"""

import logging
import os
import time
import uuid
from collections import defaultdict, deque

from a2a.helpers.proto_helpers import new_message, new_data_part, new_text_part
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentProvider, AgentSkill
from a2a.utils.constants import PROTOCOL_VERSION_CURRENT, TransportProtocol
from dotenv import load_dotenv
from langfuse import propagate_attributes
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.responses import JSONResponse, RedirectResponse
from starlette.routing import Route

load_dotenv()

import tracing  # noqa: E402  (reads the Langfuse keys from the environment)
from agents.reader import reader  # noqa: E402
from receipt_parser import PDF  # noqa: E402

logger = logging.getLogger(__name__)

RPC_PATH = "/"
PUBLIC_URL = (os.environ.get("A2A_PUBLIC_URL") or "http://localhost:8000").rstrip("/")
PER_CALLER_PER_MINUTE = int(os.environ.get("A2A_PER_CALLER_PER_MINUTE", "5"))
DAILY_CAP = int(os.environ.get("A2A_DAILY_CAP", "100"))
MAX_FILE_BYTES = 10 * 1024 * 1024
# A file travels base64-encoded inside JSON, which makes it about a third larger.
MAX_BODY_BYTES = MAX_FILE_BYTES * 4 // 3 + 64 * 1024
ACCEPTED = ("image/jpeg", "image/png", "image/webp", "image/heic", PDF)

OUTPUT_EXAMPLE = {
    "receipt": {
        "store_name": "Carrefour Market",
        "receipt_date": "2026-12-04",
        "currency": "EUR",
        "items": [{"name": "POIVRON ROUGE", "category": "Groceries", "quantity": 1,
                   "unit_price": 1.34, "total": 1.34}],
        "subtotal": None, "tax": None, "total": 1.34,
    },
    "model": "gemini-3.5-flash-lite",
}

AGENT_CARD = AgentCard(
    name="Receipt Reader",
    description=(
        "Reads a grocery receipt (photo or PDF) and returns the store, date, currency, total "
        "and every line item with quantity, unit price and category (Groceries, Household, "
        "Personal care, Other). Loyalty savings, payment and VAT sections are left out. "
        "Stateless: nothing is stored. Open, but limited to "
        f"{PER_CALLER_PER_MINUTE} requests a minute per caller and {DAILY_CAP} a day in total."
    ),
    version="1.0.0",
    provider=AgentProvider(organization="lattamatic",
                           url="https://github.com/lattamatic/grocery-receipt-bot"),
    documentation_url="https://github.com/lattamatic/grocery-receipt-bot/blob/main/docs/ARCHITECTURE.md",
    supported_interfaces=[AgentInterface(
        url=PUBLIC_URL + RPC_PATH,
        protocol_binding=TransportProtocol.JSONRPC.value,
        protocol_version=PROTOCOL_VERSION_CURRENT,
    )],
    capabilities=AgentCapabilities(streaming=False, push_notifications=False),
    default_input_modes=list(ACCEPTED),
    default_output_modes=["application/json", "text/plain"],
    skills=[AgentSkill(
        id="read_receipt",
        name="Read a receipt",
        description=(
            "Send one receipt as a file part (raw bytes with its media type, up to 10 MB). "
            "PDFs are read from their text layer, first 3 pages only. The answer is a data part: "
            "{receipt: {store_name, receipt_date, currency, items: [{name, category, quantity, "
            "unit_price, total}], subtotal, tax, total}, model}. Reading takes 2 to 15 seconds, "
            "so allow at least 30 seconds before timing out."
        ),
        tags=["receipt", "ocr", "groceries", "expenses"],
        examples=["Read this receipt (attach the photo or PDF)."],
        input_modes=list(ACCEPTED),
        output_modes=["application/json"],
    )],
)


def _media_type(part) -> str:
    media = (part.media_type or "").lower()
    if not media and (part.filename or "").lower().endswith(".pdf"):
        return PDF
    return media


def _reply(context: RequestContext, *parts):
    return new_message(list(parts), context_id=context.context_id, task_id=context.task_id)


class ReaderExecutor(AgentExecutor):
    """Hands the first receipt file in the message to the Reader and answers with what it read."""

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        await event_queue.enqueue_event(await self.answer(context))

    async def answer(self, context: RequestContext):
        parts = context.message.parts if context.message else []
        if any(p.HasField("url") for p in parts) and not any(p.HasField("raw") for p in parts):
            return _reply(context, new_text_part(
                "Please send the receipt itself as a file (raw bytes); links aren't fetched."))
        files = [p for p in parts if p.HasField("raw")]
        if not files:
            return _reply(context, new_text_part(
                "Send a receipt photo or PDF as a file part, with its media type."))
        part = files[0]
        media = _media_type(part)
        if media not in ACCEPTED:
            return _reply(context, new_text_part(
                f"Unsupported file type {media or 'unknown'}. Send one of: {', '.join(ACCEPTED)}."))
        if len(part.raw) > MAX_FILE_BYTES:
            return _reply(context, new_text_part("That file is over 10 MB."))

        case = {"receipt_id": f"a2a-{uuid.uuid4().hex[:12]}", "image": part.raw, "mime_type": media}
        with propagate_attributes(session_id=case["receipt_id"], trace_name="a2a receipt", tags=["a2a"]), \
                tracing.langfuse.start_as_current_observation(
                    name="a2a receipt", as_type="chain", input={"mime_type": media, "bytes": len(part.raw)},
                ) as span:
            result = await reader(case)
            span.update(output={"error": result.get("error"),
                                "items": len((result.get("receipt") or {}).get("items") or [])})

        if result.get("error") == "unavailable":
            return _reply(context, new_text_part(
                "The reading service is busy right now. Please try again in a few minutes."))
        if result.get("error") == "no_items":
            return _reply(context, new_text_part(
                "I couldn't find any items. Is this a receipt, and is it sharp and complete?"))
        return _reply(context, new_data_part(
            {"receipt": result["receipt"], "model": result["model"]}, media_type="application/json"))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        raise NotImplementedError("Reading a receipt takes a few seconds and can't be cancelled.")


class Limits:
    """In-memory request limits: per caller per minute, and for everyone per UTC day."""

    def __init__(self, per_minute: int = PER_CALLER_PER_MINUTE, per_day: int = DAILY_CAP, clock=time.time):
        self.per_minute, self.per_day, self.clock = per_minute, per_day, clock
        self.recent: dict[str, deque] = defaultdict(deque)
        self.day, self.today = None, 0

    def check(self, caller: str) -> str | None:
        """Count one request; return why it's refused, or None when it may go ahead."""
        now = self.clock()
        day = int(now // 86400)
        if day != self.day:
            self.day, self.today = day, 0
            self.recent.clear()
        if self.today >= self.per_day:
            return "The daily limit for this agent is used up. Please try again tomorrow (UTC)."
        times = self.recent[caller]
        while times and now - times[0] >= 60:
            times.popleft()
        if len(times) >= self.per_minute:
            return f"Too many requests: at most {self.per_minute} a minute. Please wait a little."
        times.append(now)
        self.today += 1
        return None


def caller_of(request) -> str:
    """The caller's address, as Railway's edge reports it.

    The edge overwrites X-Real-IP with the address it received the call from, so callers
    can't fake it. The entries of X-Forwarded-For are less dependable: in a live test the
    last one changed between calls from the same caller.
    """
    real_ip = request.headers.get("x-real-ip")
    if real_ip:
        return real_ip.strip()
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


class Guard(BaseHTTPMiddleware):
    """Checks size and limits before a JSON-RPC call reaches the agent; card reads are free."""

    def __init__(self, app, limits: Limits):
        super().__init__(app)
        self.limits = limits

    async def dispatch(self, request, call_next):
        if request.method == "POST" and request.url.path == RPC_PATH:
            length = request.headers.get("content-length")
            if length is None or not length.isdigit():
                return JSONResponse({"error": "Content-Length is required."}, status_code=411)
            if int(length) > MAX_BODY_BYTES:
                return JSONResponse({"error": "Request too large: the file may be at most 10 MB."},
                                    status_code=413)
            refused = self.limits.check(caller_of(request))
            if refused:
                return JSONResponse({"error": refused}, status_code=429, headers={"Retry-After": "60"})
        return await call_next(request)


def build_app(executor: AgentExecutor | None = None, limits: Limits | None = None) -> Starlette:
    handler = DefaultRequestHandler(
        agent_executor=executor or ReaderExecutor(),
        task_store=InMemoryTaskStore(),
        agent_card=AGENT_CARD,
    )
    routes = [
        *create_agent_card_routes(AGENT_CARD, cache_control="public, max-age=300"),
        Route("/.well-known/agent.json",
              lambda _: RedirectResponse("/.well-known/agent-card.json", status_code=301)),
        *create_jsonrpc_routes(handler, rpc_url=RPC_PATH, enable_v0_3_compat=True),
    ]
    app = Starlette(routes=routes)
    app.add_middleware(Guard, limits=limits or Limits())
    return app


app = build_app()

if __name__ == "__main__":
    import uvicorn

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    # Railway's proxy is the only direct client, so trust its forwarded headers.
    uvicorn.run(app, host="0.0.0.0", port=int(os.environ.get("PORT", "8000")),
                proxy_headers=True, forwarded_allow_ips="*")
