"""In-memory adjacency-list graph built only from persisted FK metadata."""

from collections import defaultdict
from collections import deque
from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from app.models import PersistedSchemaColumn, PersistedSchemaResponse


class SchemaGraphError(ValueError):
    """Persisted schema metadata cannot be represented consistently as a graph."""


@dataclass(frozen=True)
class SchemaGraphNode:
    id: UUID
    table_name: str
    schema_name: str | None
    columns: tuple[PersistedSchemaColumn, ...]
    primary_key_name: str | None
    primary_key_columns: tuple[str, ...]


@dataclass(frozen=True)
class SchemaColumnMapping:
    source_column: str
    target_column: str
    ordinal_position: int | None


@dataclass(frozen=True)
class SchemaGraphEdge:
    id: str
    source_table_id: UUID
    target_table_id: UUID
    column_mappings: tuple[SchemaColumnMapping, ...]
    constraint_name: str | None
    on_delete: str | None
    join_condition_complete: bool


@dataclass(frozen=True)
class SchemaGraphArc:
    """A directional adjacency entry; reverse arcs retain the FK edge itself."""

    neighbor_table_id: UUID
    direction: Literal["forward", "reverse"]
    edge: SchemaGraphEdge


@dataclass(frozen=True)
class SchemaNeighbor:
    """A neighboring table node paired with one exact FK relationship."""

    table: SchemaGraphNode
    direction: Literal["forward", "reverse"]
    edge: SchemaGraphEdge

    @property
    def neighbor_table_id(self) -> UUID:
        return self.table.id


@dataclass(frozen=True)
class SchemaGraph:
    connection_id: UUID
    nodes: dict[UUID, SchemaGraphNode]
    edges: tuple[SchemaGraphEdge, ...]
    adjacency: dict[UUID, tuple[SchemaGraphArc, ...]]


@dataclass(frozen=True)
class SchemaPathStep:
    """One traversal hop, retaining the original FK and travel direction."""

    from_table_id: UUID
    to_table_id: UUID
    traversal_direction: Literal["forward", "reverse"]
    edge: SchemaGraphEdge


@dataclass(frozen=True)
class ShortestPathResult:
    """One canonical shortest route plus a compact DAG of every shortest route."""

    table_ids: tuple[UUID, ...]
    steps: tuple[SchemaPathStep, ...]
    distance: int
    ambiguous: bool
    # For each table, list every shortest-hop predecessor arc leading to it.
    # This preserves parallel and equally short alternatives without enumerating
    # a potentially exponential number of complete paths.
    shortest_path_predecessors: dict[UUID, tuple[SchemaPathStep, ...]]


@dataclass(frozen=True)
class GraphExpansionResult:
    """Bounded structural expansion connecting selected schema tables.

    ``candidate_paths`` contains the canonical shortest path chosen for each
    accepted connection. Each path also carries its shortest-path predecessor
    DAG, so callers can inspect equal-hop alternatives without enumerating all
    complete routes. Relationships are unique original FK edges; traversal
    steps retain direction and are unique by edge and direction of use.
    """

    selected_table_ids: tuple[UUID, ...]
    bridge_table_ids: tuple[UUID, ...]
    expanded_table_ids: tuple[UUID, ...]
    candidate_paths: tuple[ShortestPathResult, ...]
    relationships: tuple[SchemaGraphEdge, ...]
    traversal_steps: tuple[SchemaPathStep, ...]
    connected_components: tuple[tuple[UUID, ...], ...]
    disconnected_selected_table_ids: tuple[UUID, ...]
    limit_blocked_selected_table_ids: tuple[UUID, ...]
    limited_by_max_hops: bool
    limited_by_max_bridge_tables: bool

    @property
    def expansion_limited(self) -> bool:
        return self.limited_by_max_hops or self.limited_by_max_bridge_tables


def _table_id(value: UUID | str) -> UUID:
    try:
        return value if isinstance(value, UUID) else UUID(value)
    except (TypeError, ValueError, AttributeError) as exc:
        raise ValueError("Table ID must be a valid UUID.") from exc


def _require_node(graph: SchemaGraph, value: UUID | str) -> UUID:
    table_id = _table_id(value)
    if table_id not in graph.nodes:
        raise ValueError("Table ID is not present in this schema graph.")
    return table_id


def get_neighbors(graph: SchemaGraph, table_id: UUID | str) -> tuple[SchemaNeighbor, ...]:
    """Return each adjacent relationship, including parallel FK alternatives.

    Each result contains the neighboring node and one exact FK edge. Its
    `direction` says whether this lookup follows or reverses the original FK.
    """
    normalized_id = _require_node(graph, table_id)
    return tuple(
        SchemaNeighbor(
            table=graph.nodes[arc.neighbor_table_id],
            direction=arc.direction,
            edge=arc.edge,
        )
        for arc in graph.adjacency.get(normalized_id, ())
    )


def find_shortest_path(
    graph: SchemaGraph,
    source_id: UUID | str,
    target_id: UUID | str,
) -> ShortestPathResult | None:
    """Find a deterministic minimum-hop path and retain all shortest alternatives.

    Breadth-first search traverses both forward and reverse adjacency. A `None`
    result means the nodes are valid but disconnected. Invalid or absent IDs
    raise `ValueError`. The returned route is structural only; it does not
    imply the join is semantically correct for a particular question.
    """
    source = _require_node(graph, source_id)
    target = _require_node(graph, target_id)
    if source == target:
        return ShortestPathResult((source,), (), 0, False, {source: ()})

    distances: dict[UUID, int] = {source: 0}
    predecessors: dict[UUID, list[SchemaPathStep]] = defaultdict(list)
    queue: deque[UUID] = deque([source])
    target_distance: int | None = None

    while queue:
        current = queue.popleft()
        current_distance = distances[current]
        if target_distance is not None and current_distance >= target_distance:
            # All shortest predecessor options to target are collected by
            # expanding every node one level before the target.
            continue
        for arc in graph.adjacency.get(current, ()):
            neighbor = arc.neighbor_table_id
            next_distance = current_distance + 1
            step = SchemaPathStep(
                from_table_id=current,
                to_table_id=neighbor,
                traversal_direction=arc.direction,
                edge=arc.edge,
            )
            known_distance = distances.get(neighbor)
            if known_distance is None:
                distances[neighbor] = next_distance
                predecessors[neighbor].append(step)
                queue.append(neighbor)
                if neighbor == target:
                    target_distance = next_distance
            elif known_distance == next_distance:
                predecessors[neighbor].append(step)

    if target not in distances:
        return None

    # Retain only predecessor arcs that participate in some shortest route to
    # the target. This is a compact shortest-path DAG, not path enumeration.
    relevant: set[UUID] = {target}
    relevant_order = [target]
    stack = [target]
    while stack:
        current = stack.pop()
        for step in predecessors.get(current, ()):
            if step.from_table_id not in relevant:
                relevant.add(step.from_table_id)
                relevant_order.append(step.from_table_id)
                stack.append(step.from_table_id)
    dag = {
        node_id: tuple(predecessors.get(node_id, ()))
        for node_id in relevant_order
    }

    # Pick the same canonical predecessor at each step, independent of input
    # row order, while exposing the complete DAG to callers.
    reverse_steps: list[SchemaPathStep] = []
    current = target
    while current != source:
        options = dag.get(current, ())
        if not options:  # Defensive consistency check for a malformed graph.
            raise SchemaGraphError("Shortest-path predecessor metadata is inconsistent.")
        # The builder stores each adjacency list in stable neighbor/edge order,
        # so predecessor insertion order makes the canonical path deterministic.
        chosen = options[0]
        reverse_steps.append(chosen)
        current = chosen.from_table_id
    steps = tuple(reversed(reverse_steps))
    table_ids = (source, *(step.to_table_id for step in steps))
    return ShortestPathResult(
        table_ids=table_ids,
        steps=steps,
        distance=distances[target],
        ambiguous=any(len(options) > 1 for options in dag.values()),
        shortest_path_predecessors=dag,
    )


def find_tables_within_depth(
    graph: SchemaGraph,
    table_id: UUID | str,
    max_depth: int,
) -> dict[UUID, int]:
    """Return reachable metadata table IDs and their minimum relationship hops."""
    start = _require_node(graph, table_id)
    if type(max_depth) is not int or max_depth < 0:
        raise ValueError("Maximum depth must be a non-negative integer.")

    distances: dict[UUID, int] = {start: 0}
    queue: deque[UUID] = deque([start])
    while queue:
        current = queue.popleft()
        distance = distances[current]
        if distance >= max_depth:
            continue
        for arc in graph.adjacency.get(current, ()):
            if arc.neighbor_table_id not in distances:
                distances[arc.neighbor_table_id] = distance + 1
                queue.append(arc.neighbor_table_id)
    return distances


def expand_selected_tables(
    graph: SchemaGraph,
    selected_table_ids: list[UUID | str] | tuple[UUID | str, ...],
    max_hops: int,
    max_bridge_tables: int,
) -> GraphExpansionResult:
    """Connect selected tables with deterministic, bounded shortest paths.

    This uses a greedy incremental strategy: selected IDs are normalized and
    sorted, then each not-yet-connected selection is joined to the current
    accepted subgraph by its shortest available path. Ties prefer fewer new
    bridge nodes, then stable endpoint/path/edge IDs. It is intentionally a
    practical bounded heuristic, not a globally optimal Steiner tree.

    A path rejected by ``max_hops`` or the remaining bridge budget leaves all
    selected nodes in the result. A selected node is classified as genuinely
    disconnected only when its whole-graph component contains no other
    selected node. If a shortest path is ambiguous, its predecessor DAG is
    retained on the selected ``ShortestPathResult``; alternative full paths
    are not enumerated.
    """
    if type(max_hops) is not int or max_hops < 0:
        raise ValueError("Maximum hops must be a non-negative integer.")
    if type(max_bridge_tables) is not int or max_bridge_tables < 0:
        raise ValueError("Maximum bridge tables must be a non-negative integer.")

    normalized: set[UUID] = set()
    try:
        for value in selected_table_ids:
            normalized.add(_require_node(graph, value))
    except TypeError as exc:
        raise ValueError("Selected table IDs must be a collection of valid table IDs.") from exc
    selected = tuple(sorted(normalized, key=lambda value: value.hex))
    selected_set = set(selected)
    if not selected:
        return GraphExpansionResult((), (), (), (), (), (), (), (), (), False, False)

    # Whole-graph components distinguish genuinely disconnected selections
    # from paths omitted only because configured expansion bounds were reached.
    graph_component_by_id: dict[UUID, int] = {}
    component_index = 0
    for node_id in sorted(graph.nodes, key=lambda value: value.hex):
        if node_id in graph_component_by_id:
            continue
        queue: deque[UUID] = deque([node_id])
        graph_component_by_id[node_id] = component_index
        while queue:
            current = queue.popleft()
            for arc in graph.adjacency.get(current, ()):
                neighbor = arc.neighbor_table_id
                if neighbor not in graph_component_by_id:
                    graph_component_by_id[neighbor] = component_index
                    queue.append(neighbor)
        component_index += 1

    selection_groups: dict[int, list[UUID]] = defaultdict(list)
    for node_id in selected:
        selection_groups[graph_component_by_id[node_id]].append(node_id)
    selected_graph_components = tuple(
        tuple(group) for _, group in sorted(selection_groups.items(), key=lambda item: min(x.hex for x in item[1]))
    )
    disconnected = tuple(
        node_id
        for component in selected_graph_components
        if len(component) == 1 and len(selected) > 1
        for node_id in component
    )

    accepted_paths: list[ShortestPathResult] = []
    selected_steps: list[SchemaPathStep] = []
    included: set[UUID] = set(selected)
    hop_limited_ids: set[UUID] = set()
    bridge_limited_ids: set[UUID] = set()

    # Process each true graph component independently. Within it, the first
    # selection is an anchor and later selections join the accumulated subgraph.
    for component in selected_graph_components:
        anchor = component[0]
        network: set[UUID] = {anchor}
        for target in component[1:]:
            if target in network:
                continue

            options: list[ShortestPathResult] = []
            for endpoint in sorted(network, key=lambda value: value.hex):
                path = find_shortest_path(graph, target, endpoint)
                if path is not None:
                    options.append(path)

            if not options:
                # This should be unreachable after whole-graph componenting,
                # but do not invent an edge if metadata is inconsistent.
                continue
            options.sort(
                key=lambda path: (
                    path.distance,
                    sum(1 for node in path.table_ids if node not in network and node not in selected_set),
                    path.table_ids[-1].hex,
                    tuple(node.hex for node in path.table_ids),
                    tuple(step.edge.id for step in path.steps),
                )
            )
            shortest_distance = options[0].distance
            if shortest_distance > max_hops:
                hop_limited_ids.add(target)
                continue

            chosen: ShortestPathResult | None = None
            remaining_bridges = max_bridge_tables - sum(1 for node in included if node not in set(selected))
            for path in options:
                if path.distance > max_hops:
                    continue
                additions = {
                    node for node in path.table_ids
                    if node not in network and node not in selected_set
                }
                if len(additions) <= remaining_bridges:
                    chosen = path
                    break
            if chosen is None:
                bridge_limited_ids.add(target)
                continue

            accepted_paths.append(chosen)
            selected_steps.extend(chosen.steps)
            network.update(chosen.table_ids)
            included.update(chosen.table_ids)

    # Deduplicate exact used steps while retaining different parallel FKs and
    # distinct forward/reverse usage. Original edge metadata is deduped by ID.
    unique_steps: dict[tuple[str, str, str, str], SchemaPathStep] = {}
    for step in selected_steps:
        unique_steps.setdefault(
            (step.edge.id, step.from_table_id.hex, step.to_table_id.hex, step.traversal_direction),
            step,
        )
    traversal_steps = tuple(unique_steps[key] for key in sorted(unique_steps))
    edge_by_id: dict[str, SchemaGraphEdge] = {}
    for step in traversal_steps:
        edge_by_id.setdefault(step.edge.id, step.edge)
    relationships = tuple(edge_by_id[key] for key in sorted(edge_by_id))

    # Components describe only the returned expansion edges, not every possible
    # FK among nodes that happened to be included.
    result_adjacency: dict[UUID, set[UUID]] = {node: set() for node in included}
    for step in traversal_steps:
        result_adjacency[step.from_table_id].add(step.to_table_id)
        result_adjacency[step.to_table_id].add(step.from_table_id)
    components: list[tuple[UUID, ...]] = []
    unseen = set(included)
    while unseen:
        start = min(unseen, key=lambda value: value.hex)
        queue = deque([start])
        unseen.remove(start)
        members: list[UUID] = []
        while queue:
            current = queue.popleft()
            members.append(current)
            for neighbor in sorted(result_adjacency[current], key=lambda value: value.hex):
                if neighbor in unseen:
                    unseen.remove(neighbor)
                    queue.append(neighbor)
        components.append(tuple(sorted(members, key=lambda value: value.hex)))
    components.sort(key=lambda group: group[0].hex)

    # Bound-blocked selections are those in a non-singleton original graph
    # component that remain outside the anchor's returned relationship component.
    selected_result_component: dict[UUID, int] = {}
    for index, group in enumerate(components):
        for node in group:
            if node in selected_set:
                selected_result_component[node] = index
    limit_blocked = tuple(
        node_id
        for component in selected_graph_components
        if len(component) > 1
        for node_id in component
        if node_id not in selected_result_component
        or selected_result_component.get(node_id) != selected_result_component.get(component[0])
    )

    limited_by_hops = bool(set(limit_blocked) & hop_limited_ids)
    limited_by_bridges = bool(set(limit_blocked) & bridge_limited_ids)

    bridge_ids = tuple(sorted((included - selected_set), key=lambda value: value.hex))
    return GraphExpansionResult(
        selected_table_ids=selected,
        bridge_table_ids=bridge_ids,
        expanded_table_ids=tuple(sorted(included, key=lambda value: value.hex)),
        candidate_paths=tuple(accepted_paths),
        relationships=relationships,
        traversal_steps=traversal_steps,
        connected_components=tuple(components),
        disconnected_selected_table_ids=disconnected,
        limit_blocked_selected_table_ids=limit_blocked,
        limited_by_max_hops=limited_by_hops,
        limited_by_max_bridge_tables=limited_by_bridges,
    )


def build_schema_graph(metadata: PersistedSchemaResponse) -> SchemaGraph:
    """Build nodes and directed FK edges without inferring relationships.

    Named relationship rows sharing the same source, target, and constraint are
    combined into one ordered logical edge. Unnamed rows remain individual
    edges because the persisted table has no safe grouping key for unnamed
    composite constraints.
    """
    try:
        connection_id = UUID(metadata.connection_id)
    except (TypeError, ValueError) as exc:
        raise SchemaGraphError("The schema index has an invalid connection ID.") from exc

    nodes: dict[UUID, SchemaGraphNode] = {}
    for table in metadata.tables:
        try:
            table_id = UUID(table.id)
        except (TypeError, ValueError) as exc:
            raise SchemaGraphError("A table has an invalid metadata ID.") from exc
        if table_id in nodes:
            raise SchemaGraphError("The schema index contains duplicate table IDs.")
        column_names = [column.column_name for column in table.columns]
        if len(column_names) != len(set(column_names)):
            raise SchemaGraphError("A table contains duplicate column metadata.")
        if any(name not in set(column_names) for name in table.primary_key_columns):
            raise SchemaGraphError("A primary key references a column absent from its table.")
        nodes[table_id] = SchemaGraphNode(
            id=table_id,
            table_name=table.table_name,
            schema_name=table.schema_name,
            columns=tuple(table.columns),
            primary_key_name=table.primary_key_name,
            primary_key_columns=tuple(table.primary_key_columns),
        )

    # Group only explicitly named constraints. Similar names or endpoints never
    # imply a relationship; null constraint names are deliberately not grouped.
    named_groups: dict[tuple[UUID, UUID, str], list] = defaultdict(list)
    edge_groups: list[tuple[str, list]] = []
    relationship_ids: set[str] = set()
    for relationship in metadata.relationships:
        if relationship.id in relationship_ids:
            raise SchemaGraphError("The schema index contains duplicate relationship metadata IDs.")
        relationship_ids.add(relationship.id)
        try:
            source_id = UUID(relationship.source_table_id)
            target_id = UUID(relationship.target_table_id)
        except (TypeError, ValueError) as exc:
            raise SchemaGraphError("A relationship has an invalid endpoint ID.") from exc
        if source_id not in nodes or target_id not in nodes:
            raise SchemaGraphError("A relationship endpoint is outside this connection's schema.")
        source_names = {column.column_name for column in nodes[source_id].columns}
        target_names = {column.column_name for column in nodes[target_id].columns}
        if relationship.source_column not in source_names or relationship.target_column not in target_names:
            raise SchemaGraphError("A relationship references a missing source or target column.")
        if relationship.constraint_name:
            named_groups[(source_id, target_id, relationship.constraint_name)].append(relationship)
        else:
            edge_groups.append((f"row:{relationship.id}", [relationship]))

    for (source_id, target_id, constraint_name), rows in named_groups.items():
        on_delete_values = {row.on_delete for row in rows}
        if len(on_delete_values) > 1:
            raise SchemaGraphError("Rows for one foreign-key constraint disagree on delete behavior.")
        edge_groups.append((f"constraint:{source_id}:{target_id}:{constraint_name}", rows))

    edges: list[SchemaGraphEdge] = []
    for edge_id, rows in edge_groups:
        if len(rows) > 1:
            positions = [row.ordinal_position for row in rows]
            if any(position is None or position < 1 for position in positions):
                raise SchemaGraphError("Composite foreign-key ordering is missing or invalid.")
            if sorted(positions) != list(range(1, len(rows) + 1)):
                raise SchemaGraphError("Composite foreign-key positions are duplicated or incomplete.")
            rows = sorted(rows, key=lambda row: row.ordinal_position)
        else:
            position = rows[0].ordinal_position
            if position is not None and position < 1:
                raise SchemaGraphError("A foreign-key position is invalid.")
            if rows[0].constraint_name and position not in (None, 1):
                raise SchemaGraphError("A named foreign-key constraint is missing earlier column mappings.")

        mappings = tuple(
            SchemaColumnMapping(
                source_column=row.source_column,
                target_column=row.target_column,
                ordinal_position=row.ordinal_position,
            )
            for row in rows
        )
        first = rows[0]
        edges.append(
            SchemaGraphEdge(
                id=edge_id,
                source_table_id=UUID(first.source_table_id),
                target_table_id=UUID(first.target_table_id),
                column_mappings=mappings,
                constraint_name=first.constraint_name,
                on_delete=first.on_delete,
                # Unnamed rows cannot be proven complete or grouped safely from
                # the current persisted schema_relationships shape.
                join_condition_complete=bool(first.constraint_name),
            )
        )

    adjacency: dict[UUID, list[SchemaGraphArc]] = {table_id: [] for table_id in nodes}
    for edge in edges:
        adjacency[edge.source_table_id].append(
            SchemaGraphArc(edge.target_table_id, "forward", edge)
        )
        adjacency[edge.target_table_id].append(
            SchemaGraphArc(edge.source_table_id, "reverse", edge)
        )

    for arcs in adjacency.values():
        arcs.sort(
            key=lambda arc: (
                arc.neighbor_table_id.hex,
                arc.edge.id,
                arc.direction,
            )
        )

    return SchemaGraph(
        connection_id=connection_id,
        nodes=nodes,
        edges=tuple(edges),
        adjacency={table_id: tuple(arcs) for table_id, arcs in adjacency.items()},
    )
