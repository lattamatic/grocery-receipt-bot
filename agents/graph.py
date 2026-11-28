"""The fixed graph of agents that handles one receipt.

Today it has one agent. Later PRs add the Auditor, Bookkeeper, Concierge and
Categoriser as nodes, replacing the matching code in bot.py one at a time:

    START -> reader -> END
"""

from langgraph.graph import END, START, StateGraph

from .reader import reader
from .state import ReceiptCase


def build_graph():
    graph = StateGraph(ReceiptCase)
    graph.add_node("reader", reader)
    graph.add_edge(START, "reader")
    graph.add_edge("reader", END)
    return graph.compile()


receipt_graph = build_graph()


async def run_case(case: ReceiptCase) -> ReceiptCase:
    return await receipt_graph.ainvoke(case)
