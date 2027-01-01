from uuid import UUID

import pytest

from app.models import (
    PersistedSchemaColumn,
    PersistedSchemaRelationship,
    PersistedSchemaResponse,
    PersistedSchemaTable,
)
from app.schema_graph import (
    SchemaGraphError,
    build_schema_graph,
    expand_selected_tables,
    find_shortest_path,
    find_tables_within_depth,
    get_neighbors,
)


def tid(number: int) -> str:
    return f"00000000-0000-4000-8000-{number:012d}"


def table(number: int, name: str, schema: str, columns: list[str]) -> PersistedSchemaTable:
    return PersistedSchemaTable(
        id=tid(number),
        table_name=name,
        schema_name=schema,
        columns=[
            PersistedSchemaColumn(
                id=tid(100 + number * 10 + index),
                table_id=tid(number),
                column_name=column,
                data_type="integer",
                is_nullable=False,
                is_primary_key=(column == "id"),
                ordinal_position=index + 1,
                primary_key_position=1 if column == "id" else None,
                primary_key_name=f"{name}_pk" if column == "id" else None,
            )
            for index, column in enumerate(columns)
        ],
        primary_key_name=f"{name}_pk" if "id" in columns else None,
        primary_key_columns=["id"] if "id" in columns else [],
    )


def relationship(
    number: int,
    source: int,
    source_column: str,
    target: int,
    target_column: str,
    constraint: str | None,
    position: int | None = 1,
    on_delete: str | None = "CASCADE",
) -> PersistedSchemaRelationship:
    return PersistedSchemaRelationship(
        id=tid(500 + number),
        source_table_id=tid(source),
        source_column=source_column,
        target_table_id=tid(target),
        target_column=target_column,
        constraint_name=constraint,
        ordinal_position=position,
        on_delete=on_delete,
    )


def response(tables, relationships=()):
    return PersistedSchemaResponse(
        connection_id=tid(999),
        tables=tables,
        relationships=list(relationships),
    )


def test_parent_child_graph_keeps_fk_direction_and_bidirectional_adjacency():
    graph = build_schema_graph(
        response(
            [table(1, "parent", "public", ["id"]), table(2, "child", "public", ["id", "parent_id"])],
            [relationship(1, 2, "parent_id", 1, "id", "child_parent_fk")],
        )
    )
    edge = graph.edges[0]
    assert edge.source_table_id == UUID(tid(2))
    assert edge.target_table_id == UUID(tid(1))
    assert graph.adjacency[UUID(tid(2))][0].direction == "forward"
    assert graph.adjacency[UUID(tid(2))][0].neighbor_table_id == UUID(tid(1))
    assert graph.adjacency[UUID(tid(1))][0].direction == "reverse"
    assert graph.adjacency[UUID(tid(1))][0].edge is edge


def test_identical_table_names_in_different_schemas_remain_distinct_nodes():
    graph = build_schema_graph(
        response([table(1, "item", "sales", ["id"]), table(2, "item", "archive", ["id"])])
    )
    assert len(graph.nodes) == 2
    assert graph.nodes[UUID(tid(1))].schema_name == "sales"
    assert graph.nodes[UUID(tid(2))].schema_name == "archive"


def test_composite_foreign_key_mapping_uses_ordinal_order():
    graph = build_schema_graph(
        response(
            [table(1, "parent", "public", ["tenant_id", "record_id"]), table(2, "child", "public", ["tenant_ref", "record_ref"])],
            [
                relationship(1, 2, "record_ref", 1, "record_id", "fk_parent", 2),
                relationship(2, 2, "tenant_ref", 1, "tenant_id", "fk_parent", 1),
            ],
        )
    )
    assert len(graph.edges) == 1
    assert [(pair.source_column, pair.target_column) for pair in graph.edges[0].column_mappings] == [
        ("tenant_ref", "tenant_id"),
        ("record_ref", "record_id"),
    ]


def test_multiple_foreign_keys_between_same_tables_are_separate_edges():
    graph = build_schema_graph(
        response(
            [table(1, "person", "public", ["id"]), table(2, "message", "public", ["id", "from_id", "to_id"])],
            [relationship(1, 2, "from_id", 1, "id", "message_sender_fk"), relationship(2, 2, "to_id", 1, "id", "message_recipient_fk")],
        )
    )
    assert len(graph.edges) == 2
    assert {edge.constraint_name for edge in graph.edges} == {"message_sender_fk", "message_recipient_fk"}


def test_self_referencing_fk_has_two_directional_arcs_on_one_node():
    graph = build_schema_graph(
        response([table(1, "category", "public", ["id", "parent_id"])], [relationship(1, 1, "parent_id", 1, "id", "category_parent_fk")])
    )
    arcs = graph.adjacency[UUID(tid(1))]
    assert [arc.direction for arc in arcs] == ["forward", "reverse"]
    assert all(arc.neighbor_table_id == UUID(tid(1)) for arc in arcs)


def test_cyclic_relationships_and_disconnected_tables_are_preserved():
    graph = build_schema_graph(
        response(
            [table(1, "a", "public", ["id", "b_id"]), table(2, "b", "public", ["id", "a_id"]), table(3, "isolated", "other", ["id"]), table(4, "separate", "public", ["id"])],
            [relationship(1, 1, "b_id", 2, "id", "a_b_fk"), relationship(2, 2, "a_id", 1, "id", "b_a_fk")],
        )
    )
    assert len(graph.edges) == 2
    assert len(graph.adjacency[UUID(tid(3))]) == 0
    assert len(graph.adjacency[UUID(tid(4))]) == 0
    assert len(graph.adjacency[UUID(tid(1))]) == 2
    assert len(graph.adjacency[UUID(tid(2))]) == 2


def test_empty_schema_builds_empty_graph():
    graph = build_schema_graph(response([]))
    assert graph.nodes == {}
    assert graph.edges == ()
    assert graph.adjacency == {}


def test_invalid_relationship_endpoint_is_not_discarded():
    metadata = response(
        [table(1, "parent", "public", ["id"])],
        [relationship(1, 1, "id", 9, "id", "bad_fk")],
    )
    with pytest.raises(SchemaGraphError, match="endpoint"):
        build_schema_graph(metadata)


def test_relationship_with_unknown_column_is_rejected():
    metadata = response(
        [table(1, "parent", "public", ["id"]), table(2, "child", "public", ["id"])],
        [relationship(1, 2, "missing", 1, "id", "bad_fk")],
    )
    with pytest.raises(SchemaGraphError, match="column"):
        build_schema_graph(metadata)


def test_unnamed_relationship_rows_are_not_guessed_into_composite_edge():
    graph = build_schema_graph(
        response(
            [table(1, "parent", "public", ["tenant_id", "record_id"]), table(2, "child", "public", ["tenant_ref", "record_ref"])],
            [relationship(1, 2, "tenant_ref", 1, "tenant_id", None, 1), relationship(2, 2, "record_ref", 1, "record_id", None, 2)],
        )
    )
    assert len(graph.edges) == 2
    assert all(len(edge.column_mappings) == 1 for edge in graph.edges)
    assert all(edge.join_condition_complete is False for edge in graph.edges)


def test_named_foreign_key_with_missing_leading_mapping_is_rejected():
    metadata = response(
        [table(1, "parent", "public", ["tenant_id", "record_id"]), table(2, "child", "public", ["record_ref"])],
        [relationship(1, 2, "record_ref", 1, "record_id", "fk_parent", 2)],
    )
    with pytest.raises(SchemaGraphError, match="missing earlier"):
        build_schema_graph(metadata)


def test_shortest_path_returns_direct_edge_and_forward_reverse_directions():
    graph = build_schema_graph(
        response(
            [table(1, "parent", "public", ["id"]), table(2, "child", "public", ["id", "parent_id"])],
            [relationship(1, 2, "parent_id", 1, "id", "child_parent_fk")],
        )
    )
    reverse = find_shortest_path(graph, tid(1), tid(2))
    forward = find_shortest_path(graph, tid(2), tid(1))
    assert reverse is not None and forward is not None
    assert reverse.table_ids == (UUID(tid(1)), UUID(tid(2)))
    assert reverse.steps[0].edge is graph.edges[0]
    assert reverse.steps[0].traversal_direction == "reverse"
    assert forward.steps[0].traversal_direction == "forward"


def test_shortest_path_uses_intermediate_nodes_and_preserves_composite_mapping():
    graph = build_schema_graph(
        response(
            [
                table(1, "tenant", "public", ["tenant_id"]),
                table(2, "account", "public", ["tenant_id", "account_id"]),
                table(3, "entry", "public", ["tenant_ref", "account_ref"]),
            ],
            [
                relationship(1, 2, "tenant_id", 1, "tenant_id", "account_tenant_fk"),
                relationship(2, 3, "account_ref", 2, "account_id", "entry_account_fk", 2),
                relationship(3, 3, "tenant_ref", 2, "tenant_id", "entry_account_fk", 1),
            ],
        )
    )
    path = find_shortest_path(graph, tid(1), tid(3))
    assert path is not None
    assert path.distance == 2
    assert path.table_ids == (UUID(tid(1)), UUID(tid(2)), UUID(tid(3)))
    assert [step.traversal_direction for step in path.steps] == ["reverse", "reverse"]
    assert [(pair.source_column, pair.target_column) for pair in path.steps[1].edge.column_mappings] == [
        ("tenant_ref", "tenant_id"),
        ("account_ref", "account_id"),
    ]


def test_shortest_path_prefers_direct_route_over_longer_routes():
    graph = build_schema_graph(
        response(
            [table(1, "a", "public", ["id", "b_id", "c_id"]), table(2, "b", "public", ["id", "d_id"]), table(3, "c", "public", ["id", "d_id"]), table(4, "d", "public", ["id"])],
            [
                relationship(1, 1, "b_id", 2, "id", "a_b_fk"),
                relationship(2, 2, "d_id", 4, "id", "b_d_fk"),
                relationship(3, 1, "c_id", 3, "id", "a_c_fk"),
                relationship(4, 3, "d_id", 4, "id", "c_d_fk"),
                relationship(5, 1, "id", 4, "id", "a_d_direct_fk"),
            ],
        )
    )
    path = find_shortest_path(graph, tid(1), tid(4))
    assert path is not None
    assert path.table_ids == (UUID(tid(1)), UUID(tid(4)))
    assert path.distance == 1


def test_equally_short_paths_are_deterministic_and_alternatives_remain_visible():
    tables = [table(1, "source", "public", ["id", "left_id", "right_id"]), table(2, "left", "public", ["id", "target_id"]), table(3, "right", "public", ["id", "target_id"]), table(4, "target", "public", ["id"])]
    edges = [
        relationship(1, 2, "id", 1, "left_id", "source_left_fk"),
        relationship(2, 3, "id", 1, "right_id", "source_right_fk"),
        relationship(3, 4, "id", 2, "target_id", "left_target_fk"),
        relationship(4, 4, "id", 3, "target_id", "right_target_fk"),
    ]
    first = find_shortest_path(build_schema_graph(response(tables, edges)), tid(1), tid(4))
    second = find_shortest_path(build_schema_graph(response(tables, list(reversed(edges)))), tid(1), tid(4))
    assert first is not None and second is not None
    assert first.table_ids == second.table_ids == (UUID(tid(1)), UUID(tid(2)), UUID(tid(4)))
    assert first.ambiguous is True
    target_predecessors = first.shortest_path_predecessors[UUID(tid(4))]
    assert {step.from_table_id for step in target_predecessors} == {UUID(tid(2)), UUID(tid(3))}


def test_parallel_relationships_are_preserved_in_neighbors_and_shortest_path_dag():
    graph = build_schema_graph(
        response(
            [table(1, "person", "public", ["id"]), table(2, "message", "public", ["id", "from_id", "to_id"])],
            [relationship(1, 2, "from_id", 1, "id", "sender_fk"), relationship(2, 2, "to_id", 1, "id", "recipient_fk")],
        )
    )
    neighbors = get_neighbors(graph, tid(2))
    assert len(neighbors) == 2
    assert {arc.edge.constraint_name for arc in neighbors} == {"sender_fk", "recipient_fk"}
    path = find_shortest_path(graph, tid(2), tid(1))
    assert path is not None and path.ambiguous is True
    assert len(path.shortest_path_predecessors[UUID(tid(1))]) == 2


def test_shortest_path_handles_self_reference_cycle_and_identical_nodes():
    graph = build_schema_graph(
        response(
            [table(1, "a", "public", ["id", "parent_id", "b_id"]), table(2, "b", "public", ["id", "a_id"])],
            [relationship(1, 1, "parent_id", 1, "id", "a_parent_fk"), relationship(2, 1, "b_id", 2, "id", "a_b_fk"), relationship(3, 2, "a_id", 1, "id", "b_a_fk")],
        )
    )
    same = find_shortest_path(graph, tid(1), tid(1))
    across_cycle = find_shortest_path(graph, tid(1), tid(2))
    assert same is not None and same.distance == 0 and same.table_ids == (UUID(tid(1)),)
    assert same.steps == ()
    assert across_cycle is not None and across_cycle.distance == 1
    assert len(get_neighbors(graph, tid(1))) == 4  # self-loop forward/reverse plus two other FKs


def test_shortest_path_returns_none_for_disconnected_tables_and_rejects_invalid_ids():
    graph = build_schema_graph(response([table(1, "connected", "public", ["id"]), table(2, "isolated", "public", ["id"])]))
    assert find_shortest_path(graph, tid(1), tid(2)) is None
    with pytest.raises(ValueError, match="valid UUID"):
        get_neighbors(graph, "not-a-uuid")
    with pytest.raises(ValueError, match="not present"):
        find_shortest_path(graph, tid(1), tid(99))


def test_depth_limited_traversal_returns_minimum_hops_and_handles_cycles():
    graph = build_schema_graph(
        response(
            [table(1, "a", "public", ["id", "b_id"]), table(2, "b", "public", ["id", "a_id", "c_id"]), table(3, "c", "public", ["id"]), table(4, "isolated", "public", ["id"])],
            [relationship(1, 1, "b_id", 2, "id", "a_b_fk"), relationship(2, 2, "a_id", 1, "id", "b_a_fk"), relationship(3, 2, "c_id", 3, "id", "b_c_fk")],
        )
    )
    assert find_tables_within_depth(graph, tid(1), 0) == {UUID(tid(1)): 0}
    within_two = find_tables_within_depth(graph, tid(1), 2)
    assert within_two == {UUID(tid(1)): 0, UUID(tid(2)): 1, UUID(tid(3)): 2}
    assert UUID(tid(4)) not in within_two
    with pytest.raises(ValueError, match="non-negative integer"):
        find_tables_within_depth(graph, tid(1), -1)
    with pytest.raises(ValueError, match="non-negative integer"):
        find_tables_within_depth(graph, tid(1), True)


def test_neighbor_lookup_and_depth_traversal_reject_absent_node():
    graph = build_schema_graph(response([table(1, "a", "public", ["id"])]))
    with pytest.raises(ValueError, match="not present"):
        get_neighbors(graph, tid(2))
    with pytest.raises(ValueError, match="not present"):
        find_tables_within_depth(graph, tid(2), 1)


def _expansion_graph():
    # selected: 1, 3, 6; bridges: 2, 4, 5. Node 7 is an unrelated neighbor.
    return build_schema_graph(
        response(
            [
                table(1, "a", "public", ["id", "b_id", "left_id", "right_id"]),
                table(2, "bridge_ab", "public", ["id", "a_id", "c_id"]),
                table(3, "c", "public", ["id", "bridge_id", "d_id"]),
                table(4, "bridge_cd", "public", ["id", "c_id", "e_id"]),
                table(5, "bridge_shared", "public", ["id", "a_id", "f_id"]),
                table(6, "f", "public", ["id", "bridge_id"]),
                table(7, "unrelated", "public", ["id", "a_id"]),
                table(8, "isolated", "public", ["id"]),
            ],
            [
                relationship(1, 1, "b_id", 2, "id", "a_bridge_fk"),
                relationship(2, 2, "c_id", 3, "id", "bridge_c_fk"),
                relationship(3, 3, "d_id", 4, "id", "c_bridge_fk"),
                relationship(4, 4, "e_id", 6, "id", "bridge_f_fk"),
                relationship(5, 1, "left_id", 5, "id", "a_shared_fk"),
                relationship(6, 5, "f_id", 6, "id", "shared_f_fk"),
                relationship(7, 7, "a_id", 1, "id", "unrelated_a_fk"),
            ],
        )
    )


def test_expand_empty_and_single_selection():
    graph = _expansion_graph()
    empty = expand_selected_tables(graph, [], max_hops=3, max_bridge_tables=4)
    assert empty.selected_table_ids == empty.expanded_table_ids == ()
    assert empty.candidate_paths == ()

    single = expand_selected_tables(graph, [tid(1)], max_hops=0, max_bridge_tables=0)
    assert single.selected_table_ids == (UUID(tid(1)),)
    assert single.expanded_table_ids == (UUID(tid(1)),)
    assert single.connected_components == ((UUID(tid(1)),),)
    assert not single.expansion_limited


def test_expand_directly_connected_tables_preserves_fk_step():
    graph = _expansion_graph()
    result = expand_selected_tables(graph, [tid(1), tid(2)], max_hops=1, max_bridge_tables=0)
    assert result.bridge_table_ids == ()
    assert result.expanded_table_ids == (UUID(tid(1)), UUID(tid(2)))
    assert len(result.relationships) == len(result.traversal_steps) == 1
    step = result.traversal_steps[0]
    assert step.edge.constraint_name == "a_bridge_fk"
    assert step.edge.source_table_id == UUID(tid(1))
    assert step.traversal_direction == "reverse"  # canonical traversal starts at selected ID 2


def test_expand_two_selected_tables_through_bridge_and_excludes_neighbors():
    graph = _expansion_graph()
    result = expand_selected_tables(graph, [tid(1), tid(3)], max_hops=2, max_bridge_tables=1)
    assert result.bridge_table_ids == (UUID(tid(2)),)
    assert set(result.expanded_table_ids) == {UUID(tid(1)), UUID(tid(2)), UUID(tid(3))}
    assert len(result.candidate_paths) == 1
    assert result.candidate_paths[0].table_ids == (UUID(tid(3)), UUID(tid(2)), UUID(tid(1)))
    assert UUID(tid(7)) not in result.expanded_table_ids
    assert result.connected_components == ((UUID(tid(1)), UUID(tid(2)), UUID(tid(3))),)


def test_expand_three_selections_reuses_shared_bridge_and_deduplicates_edges():
    graph = _expansion_graph()
    result = expand_selected_tables(graph, [tid(1), tid(3), tid(6)], max_hops=3, max_bridge_tables=3)
    assert result.selected_table_ids == (UUID(tid(1)), UUID(tid(3)), UUID(tid(6)))
    assert len(result.candidate_paths) == 2
    assert set(result.expanded_table_ids) == {UUID(tid(1)), UUID(tid(2)), UUID(tid(3)), UUID(tid(5)), UUID(tid(6))}
    assert len(result.relationships) == len({edge.id for edge in result.relationships})
    assert len(result.traversal_steps) == 4
    assert result.limit_blocked_selected_table_ids == ()


def test_expand_deduplicates_a_bridge_shared_by_multiple_selected_paths():
    graph = build_schema_graph(
        response(
            [table(1, "a", "public", ["id", "bridge_id"]), table(2, "shared_bridge", "public", ["id", "a_id", "c_id", "d_id"]), table(3, "c", "public", ["id", "bridge_id"]), table(4, "d", "public", ["id", "bridge_id"])],
            [relationship(1, 1, "bridge_id", 2, "id", "a_bridge_fk"), relationship(2, 3, "bridge_id", 2, "id", "c_bridge_fk"), relationship(3, 4, "bridge_id", 2, "id", "d_bridge_fk")],
        )
    )
    result = expand_selected_tables(graph, [tid(1), tid(3), tid(4)], max_hops=2, max_bridge_tables=1)
    assert result.bridge_table_ids == (UUID(tid(2)),)
    assert len(result.candidate_paths) == 2
    assert len(result.relationships) == 3
    assert result.expanded_table_ids == tuple(UUID(tid(value)) for value in (1, 2, 3, 4))


def test_expand_deduplicates_selection_and_is_input_order_independent():
    graph = _expansion_graph()
    first = expand_selected_tables(graph, [tid(3), tid(1), tid(3)], 2, 2)
    second = expand_selected_tables(graph, [tid(1), tid(3)], 2, 2)
    assert first == second


def test_expand_uses_deterministic_shortest_route_and_retains_equal_route_dag():
    graph = build_schema_graph(
        response(
            [table(1, "a", "public", ["id", "b_id", "c_id"]), table(2, "b", "public", ["id", "d_id"]), table(3, "c", "public", ["id", "d_id"]), table(4, "d", "public", ["id"])],
            [relationship(1, 1, "b_id", 2, "id", "a_b_fk"), relationship(2, 2, "d_id", 4, "id", "b_d_fk"), relationship(3, 1, "c_id", 3, "id", "a_c_fk"), relationship(4, 3, "d_id", 4, "id", "c_d_fk")],
        )
    )
    result = expand_selected_tables(graph, [tid(1), tid(4)], 2, 1)
    assert len(result.candidate_paths) == 1
    assert result.candidate_paths[0].ambiguous
    assert {step.from_table_id for step in result.candidate_paths[0].shortest_path_predecessors[UUID(tid(1))]} == {UUID(tid(2)), UUID(tid(3))}
    assert result.bridge_table_ids == (UUID(tid(2)),)


def test_expand_preserves_parallel_fk_alternatives_and_composite_mapping():
    graph = build_schema_graph(
        response(
            [table(1, "parent", "public", ["tenant_id", "id"]), table(2, "child", "public", ["tenant_ref", "parent_ref", "other_ref"])],
            [
                relationship(1, 2, "tenant_ref", 1, "tenant_id", "child_parent_composite", 1),
                relationship(2, 2, "parent_ref", 1, "id", "child_parent_composite", 2),
                relationship(3, 2, "other_ref", 1, "id", "child_other_fk"),
            ],
        )
    )
    result = expand_selected_tables(graph, [tid(1), tid(2)], 1, 0)
    assert len(result.relationships) == 1  # deterministic canonical candidate, not every parallel alternative
    assert result.candidate_paths[0].ambiguous
    dag = result.candidate_paths[0].shortest_path_predecessors[UUID(tid(1))]
    assert len(dag) == 2
    composite = next(step.edge for step in dag if step.edge.constraint_name == "child_parent_composite")
    assert [(mapping.source_column, mapping.target_column) for mapping in composite.column_mappings] == [
        ("tenant_ref", "tenant_id"),
        ("parent_ref", "id"),
    ]


def test_expand_distinguishes_disconnected_selections_from_hop_and_bridge_limits():
    graph = _expansion_graph()
    disconnected = expand_selected_tables(graph, [tid(1), tid(8)], 4, 5)
    assert disconnected.disconnected_selected_table_ids == (UUID(tid(1)), UUID(tid(8)))
    assert not disconnected.limit_blocked_selected_table_ids

    hop_limited = expand_selected_tables(graph, [tid(1), tid(3)], 1, 5)
    assert hop_limited.limited_by_max_hops
    assert hop_limited.limit_blocked_selected_table_ids == (UUID(tid(3)),)
    assert {UUID(tid(1)), UUID(tid(3))}.issubset(hop_limited.expanded_table_ids)

    bridge_limited = expand_selected_tables(graph, [tid(1), tid(3)], 2, 0)
    assert bridge_limited.limited_by_max_bridge_tables
    assert bridge_limited.limit_blocked_selected_table_ids == (UUID(tid(3)),)
    assert bridge_limited.expanded_table_ids == (UUID(tid(1)), UUID(tid(3)))


def test_expand_cycles_self_relationships_and_unnamed_edges_remain_structural_only():
    graph = build_schema_graph(
        response(
            [table(1, "a", "public", ["id", "parent_id", "b_id"]), table(2, "b", "public", ["id", "a_id"])],
            [relationship(1, 1, "parent_id", 1, "id", "a_parent_fk"), relationship(2, 1, "b_id", 2, "id", None), relationship(3, 2, "a_id", 1, "id", "b_a_fk")],
        )
    )
    result = expand_selected_tables(graph, [tid(1), tid(2)], 2, 1)
    assert len(result.candidate_paths) == 1
    assert result.bridge_table_ids == ()
    if any(not edge.join_condition_complete for edge in result.relationships):
        assert any(not step.edge.join_condition_complete for step in result.traversal_steps)
    assert all(edge.source_table_id in graph.nodes and edge.target_table_id in graph.nodes for edge in result.relationships)


def test_expand_rejects_invalid_ids_and_limits():
    graph = _expansion_graph()
    with pytest.raises(ValueError, match="valid UUID"):
        expand_selected_tables(graph, ["bad"], 2, 1)
    with pytest.raises(ValueError, match="not present"):
        expand_selected_tables(graph, [tid(999)], 2, 1)
    with pytest.raises(ValueError, match="Maximum hops"):
        expand_selected_tables(graph, [tid(1)], -1, 1)
    with pytest.raises(ValueError, match="Maximum hops"):
        expand_selected_tables(graph, [tid(1)], True, 1)
    with pytest.raises(ValueError, match="Maximum bridge"):
        expand_selected_tables(graph, [tid(1)], 1, -1)
