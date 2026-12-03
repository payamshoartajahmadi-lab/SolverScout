"""General action loop; scientific routing is delegated to native tool calls."""
from typing import TypedDict

from langgraph.graph import END, START, StateGraph


class State(TypedDict):
    job_id: str
    action: str


def build_graph(engine):
    graph = StateGraph(State)

    def call_model(state):
        return {"action": engine.call_model(state["job_id"])}

    def dispatch_tools(state):
        return {"action": engine.dispatch_tools(state["job_id"])}

    def load_state(state):
        return {"action": engine.next_action(state["job_id"])}

    graph.add_node("load_state", load_state)
    graph.add_node("call_model", call_model)
    graph.add_node("dispatch_tools", dispatch_tools)
    graph.add_edge(START, "load_state")
    for node in ("load_state", "call_model", "dispatch_tools"):
        graph.add_conditional_edges(node, lambda state: state["action"],
                                    {"model": "call_model", "tools": "dispatch_tools", "stop": END})
    return graph.compile()
