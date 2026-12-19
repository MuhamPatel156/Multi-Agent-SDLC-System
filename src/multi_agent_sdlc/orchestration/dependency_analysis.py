"""Deterministic analysis of task dependency DAGs used by Judge/rework workflows."""

from __future__ import annotations

import heapq
from typing import Literal, TypedDict


class DependencyAnalysis(TypedDict):
    dependency_graph_valid: bool
    strategy: Literal["PARALLEL", "SEQUENTIAL", "HYBRID"]
    recommended_order: list[str]


def analyze_dependency_graph(dependencies: dict[str, list[str]]) -> DependencyAnalysis:
    """Validate a dependency graph and classify its executable frontiers.

    ``dependencies[task]`` contains the prerequisite task IDs for ``task``.
    A valid DAG with no dependency edges is fully parallel. A chain whose
    execution frontiers each contain one task is sequential. A valid graph with
    at least one multi-task frontier is hybrid. Invalid graphs are never
    classified as runnable; ``SEQUENTIAL`` is only a conservative placeholder
    strategy in the accompanying invalid report.
    """
    nodes = set(dependencies)
    valid_references = all(
        dependency in nodes
        for prerequisites in dependencies.values()
        for dependency in prerequisites
    )
    unique_edges = all(
        len(prerequisites) == len(set(prerequisites)) for prerequisites in dependencies.values()
    )
    if not valid_references or not unique_edges:
        return {
            "dependency_graph_valid": False,
            "strategy": "SEQUENTIAL",
            "recommended_order": [],
        }

    in_degree = {node: len(dependencies[node]) for node in nodes}
    dependents: dict[str, list[str]] = {node: [] for node in nodes}
    for node, prerequisites in dependencies.items():
        for prerequisite in prerequisites:
            dependents[prerequisite].append(node)

    # Kahn's algorithm both detects cycles and provides a deterministic order.
    ready = [node for node, degree in in_degree.items() if degree == 0]
    heapq.heapify(ready)
    order: list[str] = []
    while ready:
        node = heapq.heappop(ready)
        order.append(node)
        for dependent in dependents[node]:
            in_degree[dependent] -= 1
            if in_degree[dependent] == 0:
                heapq.heappush(ready, dependent)

    if len(order) != len(nodes):
        return {
            "dependency_graph_valid": False,
            "strategy": "SEQUENTIAL",
            "recommended_order": [],
        }

    if not any(dependencies.values()):
        return {
            "dependency_graph_valid": True,
            "strategy": "PARALLEL",
            "recommended_order": order,
        }

    level_by_node: dict[str, int] = {}
    for node in order:
        prerequisites = dependencies[node]
        level_by_node[node] = (
            0
            if not prerequisites
            else 1 + max(level_by_node[prerequisite] for prerequisite in prerequisites)
        )

    frontier_sizes: dict[int, int] = {}
    for level in level_by_node.values():
        frontier_sizes[level] = frontier_sizes.get(level, 0) + 1
    strategy: Literal["PARALLEL", "SEQUENTIAL", "HYBRID"] = (
        "SEQUENTIAL" if max(frontier_sizes.values(), default=1) == 1 else "HYBRID"
    )
    return {
        "dependency_graph_valid": True,
        "strategy": strategy,
        "recommended_order": order,
    }
