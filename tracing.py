"""Langfuse tracing. Off unless LANGFUSE_PUBLIC_KEY and LANGFUSE_SECRET_KEY are set.

Every receipt becomes one trace: a root span for the case, an agent span per graph
node, and a generation per model call with its token usage. Scores on the trace
record what the user had to do, so re-read and review choices can be tuned from data.
"""

import logging
import os

import asyncio
import functools

from langfuse import Langfuse

logger = logging.getLogger(__name__)

ENABLED = bool(os.environ.get("LANGFUSE_PUBLIC_KEY") and os.environ.get("LANGFUSE_SECRET_KEY"))


def _mask(*, data, **_):
    """Keep receipt images out of traces: replace raw bytes with their size."""
    if isinstance(data, (bytes, bytearray)):
        return f"<image, {len(data)} bytes>"
    if isinstance(data, dict):
        return {k: _mask(data=v) for k, v in data.items()}
    if isinstance(data, (list, tuple)):
        return [_mask(data=v) for v in data]
    return data


# With tracing off, placeholder keys keep the SDK from logging an authentication error
# on every start; nothing is sent either way.
langfuse = Langfuse(
    tracing_enabled=ENABLED,
    mask=_mask,
    **({} if ENABLED else {"public_key": "disabled", "secret_key": "disabled"}),
)


def agent(name: str):
    """Wrap a graph node so it shows in the trace as an agent, with its model calls inside it."""

    def wrap(node):
        @functools.wraps(node)
        async def run(case):
            # Looked up at call time so tests can swap in their own client.
            with langfuse.start_as_current_observation(name=name, as_type="agent", input=case) as span:
                update = await node(case)
                span.update(output=update)
                return update

        return run

    return wrap


def score(trace_id: str | None, name: str, value, data_type: str, comment: str | None = None,
          session_id: str | None = None) -> None:
    """Score a trace, or a session (one Receipt ID) when the trace isn't known any more."""
    if not (ENABLED and (trace_id or session_id)):
        return
    try:
        langfuse.create_score(trace_id=trace_id, session_id=None if trace_id else session_id,
                              name=name, value=value, data_type=data_type, comment=comment)
    except Exception:
        logger.exception("Could not record score %s", name)


async def sheet_call(name: str, fn, *args):
    """Run a blocking Google Sheets call in a thread, traced as its own step.

    Only the size of the result goes into the trace, never the sheet's contents, so the time
    spent on the sheet can be followed as it grows.
    """
    with langfuse.start_as_current_observation(name=f"sheet:{name}", as_type="tool") as span:
        result = await asyncio.to_thread(fn, *args)
        if isinstance(result, list):
            span.update(output={"rows": len(result)})
        elif isinstance(result, int):
            span.update(output={"rows_written": result})
        return result
