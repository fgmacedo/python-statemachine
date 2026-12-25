from dataclasses import dataclass

from ..model import ActionType
from ..model import DiagramAction
from ..model import DiagramGraph
from ..model import DiagramState
from ..model import DiagramTransition
from ..model import StateType


@dataclass
class MermaidRendererConfig:
    """Configuration for the Mermaid renderer."""

    direction: str = "LR"
    active_fill: str = "#40E0D0"
    active_stroke: str = "#333"


class MermaidRenderer:
    """Renders a DiagramGraph into a Mermaid stateDiagram-v2 source string.

    Mermaid's stateDiagram-v2 has a rendering bug
    (`mermaid-js/mermaid#4052 <https://github.com/mermaid-js/mermaid/issues/4052>`_)
    where transitions whose source or target is a compound state
    (``state X { ... }``) **inside a parallel region** crash with
    ``Cannot set properties of undefined (setting 'rank')``.  To work around
    this, the renderer rewrites compound-state endpoints that are descendants
    of a parallel state, redirecting them to the compound's initial child.
    Compound states outside parallel regions are left unchanged.
    """

    def __init__(self, config: MermaidRendererConfig | None = None):
        self.config = config or MermaidRendererConfig()
        self._active_ids: list[str] = []
        self._rendered_transitions: set[tuple] = set()
        self._compound_ids: set[str] = set()
        self._initial_child_map: dict[str, str] = {}
        self._parallel_descendant_ids: set[str] = set()
        self._all_descendants_map: dict[str, set[str]] = {}
        self._parallel_region_scopes: dict[str, list[set[str]]] = {}

    def render(self, graph: DiagramGraph) -> str:
        """Render a DiagramGraph to a Mermaid stateDiagram-v2 string."""
        self._active_ids = []
        self._rendered_transitions = set()
        self._compound_ids = graph.compound_state_ids
        self._initial_child_map = self._build_initial_child_map(graph.states)
        self._parallel_descendant_ids = self._collect_parallel_descendants(graph.states)
        self._all_descendants_map = self._build_all_descendants_map(graph.states)
        self._parallel_region_scopes = self._build_parallel_region_scopes(graph.states)

        lines: list[str] = []
        lines.append("stateDiagram-v2")
        lines.append(f"    direction {self.config.direction}")

        top_ids = {s.id for s in graph.states}
        self._render_states(graph.states, graph.transitions, lines, indent=1)
        self._render_initial_and_final(graph.states, lines, indent=1)
        self._render_scope_transitions(graph.transitions, top_ids, lines, indent=1)

        if self._active_ids:
            cfg = self.config
            lines.append("")
            lines.append(f"    classDef active fill:{cfg.active_fill},stroke:{cfg.active_stroke}")
            for sid in self._active_ids:
                lines.append(f"    {sid}:::active")

        return "\n".join(lines) + "\n"

    @staticmethod
    def _parallel_regions(state: DiagramState) -> list[DiagramState]:
        """Return the region children of a parallel state."""
        return [c for c in state.children if c.is_parallel_area or c.children]

    def _build_initial_child_map(self, states: list[DiagramState]) -> dict[str, str]:
        """Build a map from compound state ID to its initial child ID (recursive)."""
        result: dict[str, str] = {}
        for state in states:
            if state.children:
                initial = next((c for c in state.children if c.is_initial), None)
                if initial is None and state.type == StateType.PARALLEL:
                    initial = next(iter(self._parallel_regions(state)), None)
                if initial:
                    result[state.id] = initial.id
                result.update(self._build_initial_child_map(state.children))
        return result

    @staticmethod
    def _collect_parallel_descendants(
        states: list[DiagramState],
        inside_parallel: bool = False,
    ) -> set[str]:
        """Collect IDs of all states that are descendants of a parallel state."""
        result: set[str] = set()
        for state in states:
            if inside_parallel:
                result.add(state.id)
            child_inside = inside_parallel or state.type == StateType.PARALLEL
            result.update(
                MermaidRenderer._collect_parallel_descendants(state.children, child_inside)
            )
        return result

    def _build_all_descendants_map(self, states: list[DiagramState]) -> dict[str, set[str]]:
        """Map each compound state ID to the set of all its descendant IDs."""
        result: dict[str, set[str]] = {}
        for state in states:
            if state.children:
                result[state.id] = self._collect_recursive_descendants(state.children)
                result.update(self._build_all_descendants_map(state.children))
        return result

    @staticmethod
    def _collect_recursive_descendants(states: list[DiagramState]) -> set[str]:
        """Collect all state IDs in a subtree recursively."""
        ids: set[str] = set()
        for s in states:
            ids.add(s.id)
            ids.update(MermaidRenderer._collect_recursive_descendants(s.children))
        return ids

    def _build_parallel_region_scopes(
        self, states: list[DiagramState]
    ) -> dict[str, list[set[str]]]:
        """Map each parallel state ID to the scope sets owned by its regions.

        Each region owns itself together with all of its descendants so
        transitions confined to a single region (including from or to the
        region itself) render inside that region rather than inside the
        parallel block's ``--`` dividers, while cross-region transitions
        render at the parallel state's enclosing scope.
        """
        result: dict[str, list[set[str]]] = {}
        for state in states:
            if state.children:
                if state.type == StateType.PARALLEL:
                    result[state.id] = [
                        {region.id} | self._all_descendants_map.get(region.id, set())
                        for region in self._parallel_regions(state)
                    ]
                result.update(self._build_parallel_region_scopes(state.children))
        return result

    def _resolve_endpoint(self, state_id: str) -> str:
        """Resolve a transition endpoint for Mermaid compatibility.

        Only redirects compound states that are inside a parallel region —
        this is where Mermaid's rendering bug (mermaid-js/mermaid#4052) occurs.
        Follows initial children transitively until reaching a non-compound
        descendant.  Compound states outside parallel regions are left unchanged.
        """
        while (
            state_id in self._compound_ids
            and state_id in self._parallel_descendant_ids
            and state_id in self._initial_child_map
        ):
            state_id = self._initial_child_map[state_id]
        return state_id

    def _render_states(
        self,
        states: list[DiagramState],
        transitions: list[DiagramTransition],
        lines: list[str],
        indent: int,
    ) -> None:
        for state in states:
            if state.type in (StateType.HISTORY_SHALLOW, StateType.HISTORY_DEEP):
                label = "H*" if state.type == StateType.HISTORY_DEEP else "H"
                pad = "    " * indent
                lines.append(f'{pad}state "{label}" as {state.id}')
                continue

            if state.type == StateType.CHOICE:
                pad = "    " * indent
                lines.append(f"{pad}state {state.id} <<choice>>")
                continue

            if state.type == StateType.FORK:
                pad = "    " * indent
                lines.append(f"{pad}state {state.id} <<fork>>")
                continue

            if state.type == StateType.JOIN:
                pad = "    " * indent
                lines.append(f"{pad}state {state.id} <<join>>")
                continue

            if state.children:
                self._render_compound_state(state, transitions, lines, indent)
            else:
                self._render_atomic_state(state, lines, indent)

    def _render_atomic_state(
        self,
        state: DiagramState,
        lines: list[str],
        indent: int,
    ) -> None:
        pad = "    " * indent

        if state.name != state.id:
            lines.append(f'{pad}state "{state.name}" as {state.id}')

        actions = [a for a in state.actions if a.type != ActionType.INTERNAL or a.body]
        if actions:
            for action in actions:
                lines.append(f"{pad}{state.id} : {self._format_action(action)}")

        if state.is_active:
            self._active_ids.append(state.id)

    def _render_compound_state(
        self,
        state: DiagramState,
        transitions: list[DiagramTransition],
        lines: list[str],
        indent: int,
        extra_scope_ids: set[str] | None = None,
    ) -> None:
        pad = "    " * indent

        if state.type == StateType.PARALLEL:
            lines.append(f'{pad}state "{state.name}" as {state.id} {{')
            regions = self._parallel_regions(state)
            for i, region in enumerate(regions):
                if i > 0:
                    lines.append(f"{pad}    --")
                self._render_compound_state(
                    region, transitions, lines, indent + 1, extra_scope_ids={region.id}
                )
            lines.append(f"{pad}}}")
        else:
            label = state.name if state.name != state.id else ""
            if label:
                lines.append(f'{pad}state "{label}" as {state.id} {{')
            else:
                lines.append(f"{pad}state {state.id} {{")

            initial_child = next((c for c in state.children if c.is_initial), None)
            if initial_child:
                lines.append(f"{pad}    [*] --> {initial_child.id}")

            self._render_states(state.children, transitions, lines, indent + 1)

            # Render transitions scoped to this compound
            child_ids = self._collect_all_descendant_ids(state.children)
            self._render_scope_transitions(
                transitions, child_ids, lines, indent + 1, extra_scope_ids=extra_scope_ids
            )

            # Final state transitions
            for child in state.children:
                if child.type == StateType.FINAL:
                    lines.append(f"{pad}    {child.id} --> [*]")

            lines.append(f"{pad}}}")

        if state.is_active:
            self._active_ids.append(state.id)

    def _collect_all_descendant_ids(self, states: list[DiagramState]) -> set[str]:
        """Collect all state IDs in a subtree (direct children only for scope)."""
        ids: set[str] = set()
        for s in states:
            ids.add(s.id)
        return ids

    def _collect_scope_reach(
        self,
        scope_ids: set[str],
        extra_scope_ids: set[str] | None = None,
    ) -> tuple[set[str], list[set[str]]]:
        """Compute reachable IDs and inner delegated scopes for a scope level."""
        delegated_scopes: list[set[str]] = []
        expanded: set[str] = set(scope_ids)
        if extra_scope_ids:
            expanded |= extra_scope_ids
        for sid in scope_ids:
            if sid in self._parallel_region_scopes:
                delegated_scopes.extend(self._parallel_region_scopes[sid])
                expanded |= self._all_descendants_map[sid]
            elif sid in self._all_descendants_map:
                delegated_scopes.append(self._all_descendants_map[sid])
                expanded |= self._all_descendants_map[sid]
        return expanded, delegated_scopes

    def _render_scope_transitions(
        self,
        transitions: list[DiagramTransition],
        scope_ids: set[str],
        lines: list[str],
        indent: int,
        extra_scope_ids: set[str] | None = None,
    ) -> None:
        """Render transitions that belong to this scope level.

        A transition belongs to scope S if all its endpoints are *reachable*
        from S (either directly in S or descendants of a compound in S) **and**
        the transition is not fully internal to a delegated inner scope in S
        (a non-parallel compound's descendants, or a single region of a
        parallel state together with that region's descendants).

        This allows cross-boundary transitions (e.g., an outer state targeting
        a history pseudo-state inside a compound, or transitions crossing
        between regions of a parallel state) to be rendered at the correct
        scope level — Mermaid draws the arrow crossing the compound border.

        Mermaid crashes when the source or target is a compound state inside a
        parallel region (mermaid-js/mermaid#4052).  For those cases, endpoints
        are redirected to the compound's initial child via ``_resolve_endpoint``.
        """
        expanded, delegated_scopes = self._collect_scope_reach(scope_ids, extra_scope_ids)

        for t in transitions:
            if t.is_initial or t.is_internal:
                continue

            targets = t.targets if t.targets else [t.source]

            # All endpoints must be reachable from this scope
            if t.source not in expanded:
                continue
            if not all(target in expanded for target in targets):
                continue

            # Skip transitions fully internal to a single delegated inner scope —
            # those will be rendered by that inner scope.
            if self._is_fully_internal(t.source, targets, delegated_scopes):
                continue

            # Resolve endpoints for rendering (redirect compound → initial child)
            source = self._resolve_endpoint(t.source)
            resolved_targets = [self._resolve_endpoint(tid) for tid in targets]

            for target in resolved_targets:
                key = (source, target, t.event, tuple(t.guards))
                if key in self._rendered_transitions:
                    continue
                self._rendered_transitions.add(key)
                self._render_single_transition(t, source, target, lines, indent)

    @staticmethod
    def _is_fully_internal(
        source: str,
        targets: list[str],
        delegated_scopes: list[set[str]],
    ) -> bool:
        """Check if all endpoints belong to the same delegated inner scope."""
        return any(
            source in descendants and all(tgt in descendants for tgt in targets)
            for descendants in delegated_scopes
        )

    def _render_single_transition(
        self,
        transition: DiagramTransition,
        source: str,
        target: str,
        lines: list[str],
        indent: int,
    ) -> None:
        pad = "    " * indent
        label_parts: list[str] = []
        if transition.event:
            label_parts.append(transition.event)
        if transition.guards:
            label_parts.append(f"[{', '.join(transition.guards)}]")

        label = " ".join(label_parts)
        if label:
            lines.append(f"{pad}{source} --> {target} : {label}")
        else:
            lines.append(f"{pad}{source} --> {target}")

    @staticmethod
    def _format_action(action: DiagramAction) -> str:
        if action.type == ActionType.INTERNAL:
            return action.body
        return f"{action.type.value} / {action.body}"

    def _render_initial_and_final(
        self,
        states: list[DiagramState],
        lines: list[str],
        indent: int,
    ) -> None:
        """Render top-level [*] --> initial and final --> [*] arrows."""
        pad = "    " * indent
        initial = next((s for s in states if s.is_initial), None)
        if initial:
            lines.append(f"{pad}[*] --> {initial.id}")

        for state in states:
            if state.type == StateType.FINAL:
                lines.append(f"{pad}{state.id} --> [*]")
