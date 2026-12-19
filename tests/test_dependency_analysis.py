from multi_agent_sdlc.orchestration.dependency_analysis import analyze_dependency_graph


def test_dependency_analysis_classifies_all_independent_tasks_as_parallel() -> None:
    result = analyze_dependency_graph({"a": [], "b": [], "c": []})
    assert result["dependency_graph_valid"] is True
    assert result["strategy"] == "PARALLEL"
    assert result["recommended_order"] == ["a", "b", "c"]


def test_dependency_analysis_classifies_a_chain_as_sequential() -> None:
    result = analyze_dependency_graph({"a": [], "b": ["a"], "c": ["b"]})
    assert result["dependency_graph_valid"] is True
    assert result["strategy"] == "SEQUENTIAL"
    assert result["recommended_order"] == ["a", "b", "c"]


def test_dependency_analysis_classifies_a_diamond_as_hybrid() -> None:
    result = analyze_dependency_graph({"a": [], "b": ["a"], "c": ["a"], "d": ["b", "c"]})
    assert result["dependency_graph_valid"] is True
    assert result["strategy"] == "HYBRID"
    assert result["recommended_order"] == ["a", "b", "c", "d"]


def test_dependency_analysis_rejects_missing_nodes_cycles_and_duplicate_edges() -> None:
    missing = analyze_dependency_graph({"a": ["missing"]})
    cycle = analyze_dependency_graph({"a": ["b"], "b": ["a"]})
    duplicate = analyze_dependency_graph({"a": [], "b": ["a", "a"]})
    assert missing["dependency_graph_valid"] is False
    assert cycle["dependency_graph_valid"] is False
    assert duplicate["dependency_graph_valid"] is False
    assert missing["recommended_order"] == []
    assert cycle["recommended_order"] == []
    assert duplicate["recommended_order"] == []
