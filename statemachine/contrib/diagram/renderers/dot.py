from dataclasses import dataclass
from dataclasses import field
from typing import Any

import pydot

from ..model import ActionType
from ..model import DiagramAction
from ..model import DiagramGraph
from ..model import DiagramState
from ..model import DiagramTransition
from ..model import StateType


def _escape_html(text: str) -> str:
    """Escape text for use inside HTML labels."""
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


@dataclass
class DotRendererConfig:
    """Configuration for the DOT renderer, matching DotGraphMachine's class attributes."""

    graph_rankdir: str = "LR"
    font_name: str = "Helvetica"
    state_font_size: str = "12"
    state_active_penwidth: int = 2
    state_active_fillcolor: str = "turquoise"
    transition_font_size: str = "10"
    graph_attrs: dict[str, str] = field(default_factory=dict)
    node_attrs: dict[str, str] = field(default_factory=dict)
    edge_attrs: dict[str, str] = field(default_factory=dict)


class DotRenderer:
    """Renders a DiagramGraph into a pydot.Dot graph with UML-inspired styling.

    Uses techniques inspired by state-machine-cat for cleaner visual output:
    - HTML TABLE labels for states with UML compartments
    - plaintext nodes with near-transparent fill
    - Refined graph/node/edge defaults
    """

    def __init__(self, config: DotRendererConfig | None = None):
        self.config = config or DotRendererConfig()
        self._compound_ids: set[str] = set()
        self._compound_bidir_ids: set[str] = set()
        self._compound_descendants: dict[str, set[str]] = {}
        self._compound_parent_graphs: dict[str, pydot.Dot | pydot.Subgraph] = {}
        self._waypoint_counter: int = 0
        self._initial_transitions: dict[str, DiagramTransition] = {}

    def render(self, graph: DiagramGraph) -> pydot.Dot:
        """Render a DiagramGraph to a pydot.Dot object."""
        self._compound_ids = graph.compound_state_ids
        self._compound_bidir_ids = graph.bidirectional_compound_ids
        self._compound_descendants = self._build_compound_descendants(graph.states)
        self._compound_parent_graphs = {}
        self._waypoint_counter = 0
        self._initial_transitions = {t.source: t for t in graph.transitions if t.is_initial}
        dot = self._create_graph(graph.name)
        self._render_states(graph.states, dot)
        self._add_transitions(graph.transitions, dot)
        return dot

    @classmethod
    def _build_compound_descendants(cls, states: list[DiagramState]) -> dict[str, set[str]]:
        """Map each compound state ID to the set of all its descendant state IDs."""
        result: dict[str, set[str]] = {}
        for state in states:
            if state.children:
                result[state.id] = cls._collect_descendant_ids(state.children)
                result.update(cls._build_compound_descendants(state.children))
        return result

    @classmethod
    def _collect_descendant_ids(cls, states: list[DiagramState]) -> set[str]:
        """Collect all state IDs in a subtree recursively."""
        ids: set[str] = set()
        for state in states:
            ids.add(state.id)
            ids.update(cls._collect_descendant_ids(state.children))
        return ids

    def _create_graph(self, name: str) -> pydot.Dot:
        cfg = self.config
        graph_attrs = {
            "fontname": cfg.font_name,
            "fontsize": cfg.state_font_size,
            "penwidth": "2.0",
            "splines": "true",
            "ordering": "out",
            "compound": "true",
            "nodesep": "0.3",
            "ranksep": "0.3",
            "forcelabels": "true",
        }
        graph_attrs.update(cfg.graph_attrs)

        dot = pydot.Dot(
            name,
            graph_type="digraph",
            label=name,
            rankdir=cfg.graph_rankdir,
            **graph_attrs,
        )

        # Set default node attributes
        node_defaults = {
            "fontname": cfg.font_name,
            "fontsize": cfg.state_font_size,
            "penwidth": "2.0",
        }
        node_defaults.update(cfg.node_attrs)
        dot.set_node_defaults(**node_defaults)

        # Set default edge attributes
        edge_defaults = {
            "fontname": cfg.font_name,
            "fontsize": cfg.transition_font_size,
            "labeldistance": "1.5",
        }
        edge_defaults.update(cfg.edge_attrs)
        dot.set_edge_defaults(**edge_defaults)

        return dot

    def _state_node_id(self, state_id: str) -> str:
        """Get the node ID to use for edges. Compound states use an anchor node."""
        if state_id in self._compound_ids:
            return self._compound_edge_anchor(state_id, "in")
        return state_id

    def _compound_edge_anchor(self, state_id: str, direction: str) -> str:
        """Return the appropriate anchor node ID for a compound ↔ other edge.

        Compound states that have both incoming and outgoing explicit transitions
        get separate ``_anchor_out`` / ``_anchor_in`` nodes so Graphviz can route
        the two directions through physically distinct points, avoiding overlap.
        """
        if state_id in self._compound_bidir_ids:
            return f"{state_id}_anchor_{direction}"
        return f"{state_id}_anchor"

    def _render_states(
        self,
        states: list[DiagramState],
        parent_graph: "pydot.Dot | pydot.Subgraph",
        extra_nodes: list[pydot.Node] | None = None,
        owner_state_id: "str | None" = None,
    ) -> None:
        """Render states and their initial arrows into the parent graph."""
        # The atomic subgraph groups all non-compound states and the inner
        # initial dot (when inside a compound cluster) so Graphviz places them
        # in the same rank region, keeping the initial arrow short.
        atomic_subgraph = pydot.Subgraph(
            graph_name=f"cluster___atomic_{id(parent_graph)}",
            label="",
            peripheries=0,
            margin=0,
            cluster="true",
        )
        has_atomic = False

        initial_t = self._initial_transitions.get(owner_state_id) if owner_state_id else None
        if initial_t is not None and initial_t.targets:
            has_atomic = (
                self._render_initial_targets(
                    initial_t.targets, initial_t.actions, states, parent_graph, atomic_subgraph
                )
                or has_atomic
            )
        else:
            initial_state = next((s for s in states if s.is_initial), None)
            if initial_state:
                has_atomic = (
                    self._render_initial_targets(
                        [initial_state.id], [], states, parent_graph, atomic_subgraph
                    )
                    or has_atomic
                )

        for state in states:
            if state.type in (StateType.HISTORY_SHALLOW, StateType.HISTORY_DEEP):
                atomic_subgraph.add_node(self._create_history_node(state))
                has_atomic = True
            elif state.children:
                subgraph = self._create_compound_subgraph(state)
                self._compound_parent_graphs[state.id] = parent_graph
                anchor_nodes = self._create_compound_anchor_nodes(state)
                self._render_states(
                    state.children,
                    subgraph,
                    extra_nodes=anchor_nodes,
                    owner_state_id=state.id,
                )
                parent_graph.add_subgraph(subgraph)
            else:
                atomic_subgraph.add_node(self._create_atomic_node(state))
                has_atomic = True

        has_atomic = self._place_extra_nodes(
            extra_nodes, atomic_subgraph, parent_graph, has_atomic
        )

        if has_atomic:
            parent_graph.add_subgraph(atomic_subgraph)

    @staticmethod
    def _place_extra_nodes(
        extra_nodes: list[pydot.Node] | None,
        atomic_subgraph: pydot.Subgraph,
        parent_graph: "pydot.Dot | pydot.Subgraph",
        has_atomic: bool,
    ) -> bool:
        """Place anchor nodes from the parent compound into the graph.

        Co-locates them with real states when possible. If there are no atomic
        states at this level (e.g. a parallel state with only compound children),
        adds them directly to the parent graph to avoid an empty cluster.

        Returns the updated ``has_atomic`` flag.
        """
        if not extra_nodes:
            return has_atomic
        target = atomic_subgraph if has_atomic else parent_graph
        for node in extra_nodes:
            target.add_node(node)
        return has_atomic or (target is atomic_subgraph)

    def _render_initial_targets(
        self,
        targets: list[str],
        actions: list[str],
        direct_children: list[DiagramState],
        parent_graph: "pydot.Dot | pydot.Subgraph",
        atomic_subgraph: pydot.Subgraph,
    ) -> bool:
        """Render the black-dot initial arrow(s) pointing to ``targets``.

        Returns True if nodes were added to ``atomic_subgraph``.
        """
        initial_node_id = f"__initial_{id(parent_graph)}"
        initial_node = self._create_initial_node(initial_node_id)
        added_to_atomic = False

        direct_by_id = {s.id: s for s in direct_children}
        direct_target = direct_by_id.get(targets[0])
        in_atomic = (
            not isinstance(parent_graph, pydot.Dot)
            and len(targets) == 1
            and direct_target is not None
            and not direct_target.children
        )

        if in_atomic:
            atomic_subgraph.add_node(initial_node)
            added_to_atomic = True
        else:
            wrapper = pydot.Subgraph(
                graph_name=f"{initial_node_id}_sg",
                label="",
                peripheries=0,
                margin=0,
            )
            wrapper.add_node(initial_node)
            parent_graph.add_subgraph(wrapper)

        action_text = f"/ {', '.join(actions)}" if actions else ""
        for index, target_id in enumerate(targets):
            extra: dict[str, Any] = {}
            if target_id in self._compound_ids:
                extra["lhead"] = f"cluster_{target_id}"
            label = self._build_edge_label(action_text, "", index) if action_text else ""
            parent_graph.add_edge(
                pydot.Edge(
                    initial_node_id,
                    self._state_node_id(target_id),
                    label=label,
                    minlen=1,
                    weight=100,
                    **extra,
                )
            )
        return added_to_atomic

    def _create_initial_node(self, node_id: str) -> pydot.Node:
        return pydot.Node(
            node_id,
            label="",
            shape="circle",
            style="filled",
            fillcolor="black",
            color="black",
            fixedsize="true",
            width=0.15,
            height=0.15,
            penwidth="0",
        )

    def _create_atomic_node(self, state: DiagramState) -> pydot.Node:
        """Create a node for an atomic state.

        All states use a native ``shape="rectangle"`` with ``style="rounded, filled"``
        so that Graphviz clips edges at the actual rounded border.  States with
        entry/exit actions embed an HTML TABLE (``border="0"``) inside the native
        shape to render UML-style compartments (name + separator + actions).
        """
        actions = [a for a in state.actions if a.type != ActionType.INTERNAL or a.body]
        fillcolor = self.config.state_active_fillcolor if state.is_active else "white"
        penwidth = self.config.state_active_penwidth if state.is_active else 2

        if not actions:
            # Simple state: native rounded rectangle
            node = pydot.Node(
                state.id,
                label=state.name,
                shape="rectangle",
                style="rounded, filled",
                fontname=self.config.font_name,
                fontsize=self.config.state_font_size,
                fillcolor=fillcolor,
                penwidth=penwidth,
                peripheries=2 if state.type == StateType.FINAL else 1,
            )
        else:
            # State with actions: native shape + HTML TABLE label (border=0).
            # The native shape handles edge clipping; the TABLE provides
            # UML compartment layout with <hr/> separator.
            label = self._build_html_table_label(state, actions)
            node = pydot.Node(
                state.id,
                label=f"<{label}>",
                shape="rectangle",
                style="rounded, filled",
                fontname=self.config.font_name,
                fontsize=self.config.state_font_size,
                fillcolor=fillcolor,
                penwidth=penwidth,
                margin="0",
                peripheries=2 if state.type == StateType.FINAL else 1,
            )

        return node

    def _build_html_table_label(
        self,
        state: DiagramState,
        actions: list[DiagramAction],
    ) -> str:
        """Build an HTML TABLE label with UML compartments (name | actions).

        The TABLE has ``border="0"`` because the visible border is drawn by
        the native Graphviz shape, ensuring edges are clipped correctly.
        """
        name = _escape_html(state.name)
        font_size = self.config.state_font_size
        action_font_size = self.config.transition_font_size

        action_lines = "<br/>".join(
            f'<font point-size="{action_font_size}">{_escape_html(self._format_action(a))}</font>'
            for a in actions
        )

        return (
            f'<table border="0" cellborder="0" cellspacing="0" cellpadding="0">'
            f'<tr><td cellpadding="4">'
            f'<font point-size="{font_size}">{name}</font>'
            f"</td></tr>"
            f"<hr/>"
            f'<tr><td align="left" cellpadding="6">'
            f"{action_lines}"
            f"</td></tr>"
            f"</table>"
        )

    @staticmethod
    def _format_action(action: DiagramAction) -> str:
        if action.type == ActionType.INTERNAL:
            return action.body
        return f"{action.type.value} / {action.body}"

    def _create_history_node(self, state: DiagramState) -> pydot.Node:
        label = "H*" if state.type == StateType.HISTORY_DEEP else "H"
        return pydot.Node(
            state.id,
            label=label,
            shape="circle",
            style="filled",
            fillcolor="white",
            fontname=self.config.font_name,
            fontsize="8pt",
            fixedsize="true",
            width=0.3,
            height=0.3,
        )

    def _create_compound_anchor_nodes(self, state: DiagramState) -> list[pydot.Node]:
        """Create invisible anchor nodes for edge routing inside a compound cluster.

        These nodes are injected into the children's atomic_subgraph so they
        share the same layout row as the real states, avoiding blank space at
        the top of the compound cluster.
        """
        # For bidirectional compounds, all edges route through _anchor_in/_anchor_out;
        # the generic _anchor node is never used and would become an orphan that
        # Graphviz places arbitrarily, creating blank vertical space in the cluster.
        if state.id not in self._compound_bidir_ids:
            nodes = [
                pydot.Node(
                    f"{state.id}_anchor",
                    shape="point",
                    style="invis",
                    width=0,
                    height=0,
                    fixedsize="true",
                )
            ]
        else:
            nodes = []
            for direction in ("in", "out"):
                nodes.append(
                    pydot.Node(
                        f"{state.id}_anchor_{direction}",
                        shape="point",
                        style="invis",
                        width=0,
                        height=0,
                        fixedsize="true",
                    )
                )
        return nodes

    def _create_compound_subgraph(self, state: DiagramState) -> pydot.Subgraph:
        """Create a cluster subgraph for a compound/parallel state."""
        style = "rounded, solid"
        if state.is_parallel_area:
            style = "rounded, dashed"

        label = self._build_compound_label(state)

        return pydot.Subgraph(
            graph_name=f"cluster_{state.id}",
            label=f"<{label}>",
            style=style,
            cluster="true",
            penwidth="2.0",
            fontname=self.config.font_name,
            fontsize=self.config.state_font_size,
            margin="4",
        )

    def _build_compound_label(self, state: DiagramState) -> str:
        """Build HTML label for a compound/parallel subgraph."""
        name = _escape_html(state.name)
        if state.type == StateType.PARALLEL:
            return f"<b>{name}</b> &#9783;"

        actions = [a for a in state.actions if a.type != ActionType.INTERNAL or a.body]
        if not actions:
            return f"<b>{name}</b>"

        rows = [f"<b>{name}</b>"]
        for action in actions:
            action_text = _escape_html(self._format_action(action))
            rows.append(
                f'<font point-size="{self.config.transition_font_size}">{action_text}</font>'
            )
        return "<br/>".join(rows)

    def _add_transitions(self, transitions: list[DiagramTransition], dot: pydot.Dot) -> None:
        """Add the edges of all transitions, except the internal and the initial ones.

        Graphviz places in a cluster every node named by an edge declared there, so the edges
        go in the root graph.
        """
        for transition in transitions:
            if transition.is_internal or transition.is_initial:
                continue
            for edge in self._create_edges(transition, dot=dot):
                dot.add_edge(edge)

    def _create_edges(
        self,
        transition: DiagramTransition,
        dot: pydot.Dot | None = None,
    ) -> list[pydot.Edge]:
        """Create pydot.Edge objects for a transition."""
        target_ids: list[str | None] = list(transition.targets) if transition.targets else [None]

        cond = ", ".join(transition.guards)
        cond_html = f"<br/>[{_escape_html(cond)}]" if cond else ""

        edges: list[pydot.Edge] = []
        for i, target_id in enumerate(target_ids):
            edges.extend(self._create_edges_for_target(transition, target_id, i, cond_html, dot))
        return edges

    def _is_compound_internal_target(self, source_id: str, target_id: str | None) -> bool:
        """Return True if *source_id* is a compound state and *target_id* lies inside it."""
        if source_id not in self._compound_ids:
            return False
        effective_target = source_id if target_id is None else target_id
        return effective_target == source_id or effective_target in self._compound_descendants.get(
            source_id, set()
        )

    def _create_edges_for_target(
        self,
        transition: DiagramTransition,
        target_id: str | None,
        index: int,
        cond_html: str,
        dot: pydot.Dot | None = None,
    ) -> list[pydot.Edge]:
        """Create one or two pydot.Edge objects for a single transition target.

        Graphviz ignores ``ltail=cluster_X`` and warns ``head is inside tail cluster``
        whenever the target node is inside ``cluster_X`` (a compound state's self-transition
        or transition to one of its own descendants).  Routing such edges through an
        invisible waypoint node placed outside ``cluster_X`` lets Graphviz clip the
        outgoing segment cleanly at the cluster border with no warnings.
        """
        src, dst, extra = self._resolve_edge_endpoints(transition, target_id)
        html_label = self._build_edge_label(transition.event, cond_html, index)

        if dot is not None and self._is_compound_internal_target(transition.source, target_id):
            waypoint_id = f"__edge_{transition.source}_{self._waypoint_counter}"
            self._waypoint_counter += 1
            parent_graph = self._compound_parent_graphs.get(transition.source, dot)
            parent_graph.add_node(
                pydot.Node(
                    waypoint_id,
                    shape="point",
                    style="invis",
                    width=0,
                    height=0,
                    fixedsize="true",
                )
            )
            out_extra: dict[str, Any] = {"ltail": extra["ltail"]}
            in_extra: dict[str, Any] = {}
            if "lhead" in extra:
                in_extra["lhead"] = extra["lhead"]
            return [
                pydot.Edge(src, waypoint_id, arrowhead="none", minlen=1, **out_extra),
                pydot.Edge(waypoint_id, dst, label=html_label, minlen=1, **in_extra),
            ]

        has_substates = bool(extra)
        return [
            pydot.Edge(
                src,
                dst,
                label=html_label,
                minlen=2 if has_substates else 1,
                **extra,
            )
        ]

    def _resolve_edge_endpoints(
        self,
        transition: DiagramTransition,
        target_id: str | None,
    ) -> "tuple[str, str, dict[str, Any]]":
        """Resolve source/destination node IDs and cluster attributes for an edge."""
        extra: dict[str, Any] = {}
        source_is_compound = transition.source in self._compound_ids
        target_is_compound = target_id is not None and target_id in self._compound_ids

        if source_is_compound:
            extra["ltail"] = f"cluster_{transition.source}"
        if target_is_compound:
            extra["lhead"] = f"cluster_{target_id}"

        dst = (
            self._state_node_id(target_id)
            if target_id is not None
            else self._state_node_id(transition.source)
        )
        src = self._state_node_id(transition.source)

        # For compound states in bidirectional pairs, route outgoing edges
        # through _anchor_out and incoming through _anchor_in so Graphviz
        # places them at different physical positions inside the cluster.
        if source_is_compound and transition.source in self._compound_bidir_ids:
            src = self._compound_edge_anchor(transition.source, "out")
            extra["ltail"] = f"cluster_{transition.source}"
        if target_is_compound and target_id in self._compound_bidir_ids:
            dst = self._compound_edge_anchor(target_id, "in")
            extra["lhead"] = f"cluster_{target_id}"

        return src, dst, extra

    def _build_edge_label(self, event: str, cond_html: str, index: int) -> str:
        """Build the HTML label for a transition edge."""
        event_text = _escape_html(event) if index == 0 else ""
        if not event_text and not (cond_html and index == 0):
            return ""

        label_content = f"{event_text}{cond_html}" if index == 0 else ""
        font_size = self.config.transition_font_size
        return (
            f'<<table border="0" cellborder="0" cellspacing="0" cellpadding="0">'
            f'<tr><td cellpadding="4">'
            f'<font point-size="{font_size}">{label_content}</font>'
            f"</td></tr>"
            f'<tr><td cellpadding="1"></td></tr>'
            f"</table>>"
        )
