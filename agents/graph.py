"""The fixed graph of agents that handles one receipt.

    START -> reader -> auditor -> categoriser -> bookkeeper -> END
               ^          |
               +----------+   when the Auditor sends a note (at most AUDITOR_MAX_REREADS times)

The Concierge (agents/concierge.py) runs this graph and talks to the user; it is not a node.
"""

from langgraph.graph import END, START, StateGraph

from .auditor import auditor
from .bookkeeper import bookkeeper
from .categoriser import categoriser
from .reader import reader
from .state import ReceiptCase


def _after_reader(case: ReceiptCase) -> str:
    # Nothing to audit when the photo couldn't be read.
    return END if case.get("error") else "auditor"


def _after_auditor(case: ReceiptCase) -> str:
    return "reader" if case.get("hint") else "categoriser"


def build_graph():
    graph = StateGraph(ReceiptCase)
    graph.add_node("reader", reader)
    graph.add_node("auditor", auditor)
    graph.add_node("categoriser", categoriser)
    graph.add_node("bookkeeper", bookkeeper)
    graph.add_edge(START, "reader")
    graph.add_conditional_edges("reader", _after_reader, ["auditor", END])
    graph.add_conditional_edges("auditor", _after_auditor, ["reader", "categoriser"])
    graph.add_edge("categoriser", "bookkeeper")
    graph.add_edge("bookkeeper", END)
    return graph.compile()


receipt_graph = build_graph()


async def run_case(case: ReceiptCase) -> ReceiptCase:
    return await receipt_graph.ainvoke(case)


async def stream_case(case: ReceiptCase):
    """Yield (agent, case so far) each time an agent finishes; the last case is the final one."""
    state = dict(case)
    async for step in receipt_graph.astream(case, stream_mode="updates"):
        for node, update in step.items():
            state.update(update or {})
            yield node, state
