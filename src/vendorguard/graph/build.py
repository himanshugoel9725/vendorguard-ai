"""Graph construction: StateGraph, nodes, conditional edges, checkpointer, human-review pause."""

from functools import partial
from typing import Any

from langgraph.checkpoint.base import BaseCheckpointSaver
from langgraph.graph import END, START, StateGraph

from vendorguard.graph.nodes import make_nodes, route_after_assess, route_after_triage
from vendorguard.graph.runtime import GraphRuntime
from vendorguard.graph.state import GraphState


def build_graph(rt: GraphRuntime, checkpointer: BaseCheckpointSaver[Any]) -> Any:
    """Compile the assessment graph::

        START -> prepare -> assess_next (loops while controls are pending) -> triage
        triage -> [PAUSE] human_review -> finalize   (a control is unsettled)
        triage -> finalize                            (all settled)
        finalize -> END

    The graph is compiled with ``interrupt_before=["human_review"]`` when
    ``graph.interrupt_for_review`` is on, so it stops before that node and waits for an analyst.
    """
    enabled = rt.ctx.settings.graph.interrupt_for_review
    nodes = make_nodes(rt)
    g: StateGraph[GraphState] = StateGraph(GraphState)
    for name, fn in nodes.items():
        g.add_node(name, fn)  # type: ignore[call-overload]
    g.add_edge(START, "prepare")
    g.add_edge("prepare", "assess_next")
    g.add_conditional_edges(
        "assess_next", route_after_assess, {"assess_next": "assess_next", "triage": "triage"}
    )
    g.add_conditional_edges(
        "triage",
        partial(route_after_triage, interrupt_enabled=enabled),
        {"human_review": "human_review", "finalize": "finalize"},
    )
    g.add_edge("human_review", "finalize")
    g.add_edge("finalize", END)
    return g.compile(
        checkpointer=checkpointer, interrupt_before=["human_review"] if enabled else []
    )


__all__ = ["build_graph"]
