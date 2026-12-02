from pentora.agents.engine.engine import AgentEngine


def test_agent_engine_exposes_langgraph_run_and_round_graphs(client):
    database = client.app.state.database
    engine = AgentEngine(database)
    run_graph = engine.graph.run_graph.get_graph()
    round_graph = engine.graph.round_graph.get_graph()
    run_nodes = set(run_graph.nodes)
    round_nodes = set(round_graph.nodes)
    assert {"prepare", "goals", "plan", "execute", "evaluate"} <= run_nodes
    assert {"prepare", "goals", "plan", "execute"} <= round_nodes
    assert "evaluate" not in round_nodes
