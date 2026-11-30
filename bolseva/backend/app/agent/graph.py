"""Builds the LangGraph. One invocation per event; every path ends at compose -> checkpoint -> END.

Routing is data: each branching node returns `route`, and the edge maps below are the
complete list of moves. A node cannot jump anywhere that is not listed here.
"""

from __future__ import annotations

from functools import partial

from langgraph.graph import END, START, StateGraph

from .deps import AgentDeps
from .nodes import acting, intake, output, reasoning
from .state import GraphState


def _route(s: GraphState) -> str:
    return s["route"]


NODES = {
    "ingest": intake.ingest,
    "handle_command": intake.handle_command,
    "understand": intake.understand,
    "update_facts": intake.update_facts,
    "apply_approval": intake.apply_approval,
    "handle_silence": intake.handle_silence,
    "handle_timer": intake.handle_timer,
    "resume_handoff": intake.resume_handoff,
    "load_context": reasoning.load_context,
    "decide": reasoning.decide,
    "guard": reasoning.guard,
    "ask": reasoning.ask,
    "request_approval": reasoning.request_approval,
    "remember": reasoning.remember,
    "respond": reasoning.respond,
    "switch_task": reasoning.switch_task,
    "execute": acting.execute,
    "digest": acting.digest,
    "verify": acting.verify,
    "save_step": acting.save_step,
    "progress_check": acting.progress_check,
    "assist": acting.assist,
    "wait": acting.wait,
    "handoff": acting.handoff,
    "finalize": acting.finalize,
    "budget_stop": acting.budget_stop,
    "yield": acting.yield_turn,
    "compose": output.compose_reply,
    "checkpoint": output.checkpoint,
}


def build_graph(deps: AgentDeps):
    g = StateGraph(GraphState)
    for name, fn in NODES.items():
        g.add_node(name, partial(fn, deps))

    g.add_edge(START, "ingest")
    g.add_conditional_edges("ingest", intake.route_after_ingest, {
        "end": END, "handle_command": "handle_command", "understand": "understand",
        "apply_approval": "apply_approval", "handle_silence": "handle_silence",
        "handle_timer": "handle_timer", "resume_handoff": "resume_handoff", "load_context": "load_context",
    })
    g.add_conditional_edges("handle_command", _route, {"compose": "compose", "load_context": "load_context"})
    g.add_edge("understand", "update_facts")
    g.add_conditional_edges("update_facts", _route, {
        "compose": "compose", "apply_approval": "apply_approval",
        "load_context": "load_context", "progress_check": "progress_check",
    })
    g.add_conditional_edges("apply_approval", _route, {
        "compose": "compose", "load_context": "load_context", "guard": "guard"})
    g.add_edge("handle_silence", "compose")
    g.add_conditional_edges("handle_timer", _route, {"compose": "compose", "load_context": "load_context"})
    g.add_conditional_edges("resume_handoff", _route, {"compose": "compose", "load_context": "load_context"})

    # Inner loop: decide -> guard -> execute -> (digest) -> verify -> save_step -> progress_check -> decide
    g.add_edge("load_context", "decide")
    g.add_conditional_edges("decide", _route, {
        "guard": "guard", "load_context": "load_context", "assist": "assist",
        "compose": "compose", "budget_stop": "budget_stop", "yield": "yield",
    })
    g.add_conditional_edges("guard", _route, {
        "load_context": "load_context", "assist": "assist", "handoff": "handoff",
        "request_approval": "request_approval", "ask": "ask", "wait": "wait", "finalize": "finalize",
        "execute": "execute", "remember": "remember", "respond": "respond", "switch_task": "switch_task",
    })
    g.add_conditional_edges("execute", _route, {"digest": "digest", "verify": "verify"})
    g.add_conditional_edges("digest", _route, {"verify": "verify"})
    g.add_conditional_edges("verify", _route, {"save_step": "save_step", "compose": "compose", "handoff": "handoff"})
    g.add_edge("save_step", "progress_check")
    g.add_conditional_edges("progress_check", _route, {
        "assist": "assist", "budget_stop": "budget_stop", "yield": "yield", "load_context": "load_context"})
    g.add_conditional_edges("assist", _route, {"load_context": "load_context", "compose": "compose"})

    for n in ("ask", "request_approval", "wait", "handoff", "finalize", "budget_stop", "yield",
              "remember", "respond", "switch_task"):
        g.add_edge(n, "compose")
    g.add_edge("compose", "checkpoint")
    g.add_edge("checkpoint", END)
    return g.compile()
