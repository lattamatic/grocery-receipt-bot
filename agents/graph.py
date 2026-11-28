"""The fixed graph of agents that handles one receipt.

    START -> reader -> auditor -> END
               ^          |
               +----------+   when the Auditor sends a note (at most AUDITOR_MAX_REREADS times)

Later PRs add the Bookkeeper, Concierge and Categoriser as nodes, replacing the matching code in
bot.py one at a time.
"""

from langgraph.graph import END, START, StateGraph

from .auditor import auditor
from .reader import reader
from .state import ReceiptCase


def _after_reader(case: ReceiptCase) -> str:
    # Nothing to audit when the photo couldn't be read.
    return END if case.get("error") else "auditor"


def _after_auditor(case: ReceiptCase) -> str:
    return "reader" if case.get("hint") else END


def build_graph():
    graph = StateGraph(ReceiptCase)
    graph.add_node("reader", reader)
    graph.add_node("auditor", auditor)
    graph.add_edge(START, "reader")
    graph.add_conditional_edges("reader", _after_reader, ["auditor", END])
    graph.add_conditional_edges("auditor", _after_auditor, ["reader", END])
    return graph.compile()


receipt_graph = build_graph()


async def run_case(case: ReceiptCase) -> ReceiptCase:
    return await receipt_graph.ainvoke(case)
