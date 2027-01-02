import re
from collections.abc import Iterator
from dataclasses import dataclass
from dataclasses import replace

from ..model import ActionType
from ..model import DiagramAction
from ..model import DiagramGraph
from ..model import DiagramState
from ..model import DiagramTransition
from ..model import StateType


def _ascii_word(match: re.Match[str]) -> str:
    char = match[0]
    return "_" if char.isascii() else f"u{ord(char):x}"


def _node_ids(states: list[DiagramState]) -> dict[str, str]:
    """Map each state id to one made only of ASCII letters, digits and ``_``.

    The ``class`` statement of Mermaid accepts only these characters. Mermaid also names the
    ``[*]`` nodes of a compound state ``<id>_start`` and ``<id>_end``, with ``root`` for the top
    level, so the names in use are not available.
    """
    result: dict[str, str] = {}
    reserved = _edge_node_ids("root", states)
    for state in _iter_states(states):
        result[state.id] = re.sub(r"\W", _ascii_word, state.id, flags=re.ASCII)
        if state.children:
            reserved |= _edge_node_ids(result[state.id], state.children)
    kept = {state_id for state_id, node_id in result.items() if node_id == state_id} - reserved
    taken = kept | reserved
    for state_id, node_id in result.items():
        if state_id in kept:
            continue
        while node_id in taken:
            node_id += "_"
        taken.add(node_id)
        result[state_id] = node_id
    return result


def _edge_node_ids(owner: str, children: list[DiagramState]) -> set[str]:
    has_final = any(child.type == StateType.FINAL for child in children)
    return {f"{owner}_start", f"{owner}_end"} if has_final else {f"{owner}_start"}


def _quoted(name: str) -> str:
    """*name* between double quotes, as the ``state "<name>" as <id>`` statement takes it.

    Mermaid has no escape character: a ``"`` inside the name ends it and the diagram is not
    parsed. The entity ``#quot;`` is drawn as a double quote.
    """
    return '"{}"'.format(name.replace('"', "#quot;"))


def _iter_states(states: list[DiagramState]) -> Iterator[DiagramState]:
    for state in states:
        yield state
        yield from _iter_states(state.children)


def _rename_states(states: list[DiagramState], node_ids: dict[str, str]) -> list[DiagramState]:
    return [
        replace(state, id=node_ids[state.id], children=_rename_states(state.children, node_ids))
        for state in states
    ]


def _with_node_ids(graph: DiagramGraph) -> DiagramGraph:
    """The states and transitions of *graph*, with ids that every Mermaid statement accepts."""
    node_ids = _node_ids(graph.states)
    return DiagramGraph(
        name=graph.name,
        states=_rename_states(graph.states, node_ids),
        transitions=[
            replace(
                transition,
                source=node_ids.get(transition.source, transition.source),
                targets=[node_ids.get(target, target) for target in transition.targets],
            )
            for transition in graph.transitions
        ],
    )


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
        self._initial_transitions: dict[str, DiagramTransition] = {}
        self._initial_child_map: dict[str, str] = {}
        self._parallel_descendant_ids: set[str] = set()
        self._all_descendants_map: dict[str, set[str]] = {}

    def render(self, graph: DiagramGraph) -> str:
        """Render a DiagramGraph to a Mermaid stateDiagram-v2 string."""
        graph = _with_node_ids(graph)
        self._active_ids = []
        self._rendered_transitions = set()
        self._initial_transitions = {t.source: t for t in graph.transitions if t.is_initial}
        self._initial_child_map = self._build_initial_child_map(graph.states)
        self._parallel_descendant_ids = self._collect_parallel_descendants(graph.states)
        self._all_descendants_map = self._build_all_descendants_map(graph.states)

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
                lines.append(f"    class {sid} active")

        return "\n".join(lines) + "\n"

    def _build_initial_child_map(self, states: list[DiagramState]) -> dict[str, str]:
        """Build a map from compound state ID to its initial target ID (recursive)."""
        result: dict[str, str] = {}
        for state in states:
            if state.children:
                initial_t = self._initial_transitions.get(state.id)
                if initial_t and initial_t.targets:
                    result[state.id] = initial_t.targets[0]
                else:
                    initial = next((c for c in state.children if c.is_initial), None)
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

    def _resolve_endpoint(self, state_id: str) -> str:
        """Resolve a transition endpoint for Mermaid compatibility.

        Only redirects compound states that are inside a parallel region —
        this is where Mermaid's rendering bug (mermaid-js/mermaid#4052) occurs.
        Compound states outside parallel regions are left unchanged.
        """
        while state_id in self._parallel_descendant_ids and state_id in self._initial_child_map:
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
            lines.append(f"{pad}state {_quoted(state.name)} as {state.id}")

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
    ) -> None:
        pad = "    " * indent

        if state.type == StateType.PARALLEL:
            lines.append(f"{pad}state {_quoted(state.name)} as {state.id} {{")
            regions = [c for c in state.children if c.is_parallel_area or c.children]
            for i, region in enumerate(regions):
                if i > 0:
                    lines.append(f"{pad}    --")
                self._render_compound_state(region, transitions, lines, indent + 1)
            lines.append(f"{pad}}}")
        else:
            label = state.name if state.name != state.id else ""
            if label:
                lines.append(f"{pad}state {_quoted(label)} as {state.id} {{")
            else:
                lines.append(f"{pad}state {state.id} {{")

            self._render_states(state.children, transitions, lines, indent + 1)
            self._render_compound_initial(state, lines, pad)

            # Render transitions scoped to this compound
            child_ids = self._collect_all_descendant_ids(state.children)
            self._render_scope_transitions(transitions, child_ids, lines, indent + 1)

            # Final state transitions
            for child in state.children:
                if child.type == StateType.FINAL:
                    lines.append(f"{pad}    {child.id} --> [*]")

            lines.append(f"{pad}}}")

        actions = [a for a in state.actions if a.type != ActionType.INTERNAL or a.body]
        if actions:
            lines.append(f"{pad}note right of {state.id}")
            for action in actions:
                lines.append(f"{pad}    {self._format_action(action)}")
            lines.append(f"{pad}end note")

        if state.is_active:
            self._active_ids.append(state.id)

    def _render_compound_initial(self, state: DiagramState, lines: list[str], pad: str) -> None:
        initial_t = self._initial_transitions.get(state.id)
        if initial_t and initial_t.targets:
            action_label = f" : / {', '.join(initial_t.actions)}" if initial_t.actions else ""
            for target_id in initial_t.targets:
                lines.append(f"{pad}    [*] --> {target_id}{action_label}")
            return
        initial_child = next((c for c in state.children if c.is_initial), None)
        if initial_child:
            lines.append(f"{pad}    [*] --> {initial_child.id}")

    def _collect_all_descendant_ids(self, states: list[DiagramState]) -> set[str]:
        """Collect all state IDs in a subtree (direct children only for scope)."""
        ids: set[str] = set()
        for s in states:
            ids.add(s.id)
        return ids

    def _render_scope_transitions(
        self,
        transitions: list[DiagramTransition],
        scope_ids: set[str],
        lines: list[str],
        indent: int,
    ) -> None:
        """Render transitions that belong to this scope level.

        A transition belongs to scope S if all its endpoints are *reachable*
        from S (either directly in S or descendants of a compound in S) **and**
        the transition is not fully internal to a single compound in S (those
        are rendered by the compound's inner scope).

        This allows cross-boundary transitions (e.g., an outer state targeting
        a history pseudo-state inside a compound) to be rendered at the correct
        scope level — Mermaid draws the arrow crossing the compound border.

        Mermaid crashes when the source or target is a compound state inside a
        parallel region (mermaid-js/mermaid#4052).  For those cases, endpoints
        are redirected to the compound's initial child via ``_resolve_endpoint``.
        """
        # Build the descendant sets for compounds in this scope
        compound_descendants: dict[str, set[str]] = {}
        expanded: set[str] = set(scope_ids)
        for sid in scope_ids:
            if sid in self._all_descendants_map:
                compound_descendants[sid] = self._all_descendants_map[sid]
                expanded |= self._all_descendants_map[sid]

        # Mermaid-js 11 only draws the last of multiple self-transitions on the
        # same compound state.  Merge their labels into a single edge so every
        # self-transition remains visible.
        compound_self_labels: dict[str, list[str]] = {}
        pending: list[tuple[str, str, DiagramTransition | None]] = []

        for t in transitions:
            if t.is_initial or t.is_internal:
                continue

            targets = t.targets if t.targets else [t.source]

            # All endpoints must be reachable from this scope
            if t.source not in expanded or not all(target in expanded for target in targets):
                continue

            # Skip transitions fully internal to a single compound —
            # those will be rendered by the compound's inner scope.
            if self._is_fully_internal(t.source, targets, compound_descendants):
                continue

            # Resolve endpoints for rendering (redirect compound → initial child)
            source = self._resolve_endpoint(t.source)
            resolved_targets = [self._resolve_endpoint(tid) for tid in targets]
            self._queue_scope_targets(t, source, resolved_targets, compound_self_labels, pending)

        self._flush_scope_transitions(pending, compound_self_labels, lines, indent)

    def _queue_scope_targets(
        self,
        transition: DiagramTransition,
        source: str,
        resolved_targets: list[str],
        compound_self_labels: dict[str, list[str]],
        pending: list[tuple[str, str, DiagramTransition | None]],
    ) -> None:
        for target in resolved_targets:
            key = (source, target, transition.event)
            if key in self._rendered_transitions:
                continue
            self._rendered_transitions.add(key)
            if source == target and source in self._all_descendants_map:
                if source not in compound_self_labels:
                    compound_self_labels[source] = []
                    pending.append((source, target, None))
                label = self._format_transition_label(transition)
                if label:
                    compound_self_labels[source].append(label)
            else:
                pending.append((source, target, transition))

    def _flush_scope_transitions(
        self,
        pending: list[tuple[str, str, DiagramTransition | None]],
        compound_self_labels: dict[str, list[str]],
        lines: list[str],
        indent: int,
    ) -> None:
        pad = "    " * indent
        for source, target, transition in pending:
            if transition is None:
                merged = ", ".join(compound_self_labels[source])
                if merged:
                    lines.append(f"{pad}{source} --> {target} : {merged}")
                else:
                    lines.append(f"{pad}{source} --> {target}")
            else:
                self._render_single_transition(transition, source, target, lines, indent)

    @staticmethod
    def _is_fully_internal(
        source: str,
        targets: list[str],
        compound_descendants: dict[str, set[str]],
    ) -> bool:
        """Check if all endpoints belong to the same compound's descendants."""
        for descendants in compound_descendants.values():
            if source in descendants and all(tgt in descendants for tgt in targets):
                return True
        return False

    @staticmethod
    def _format_transition_label(transition: DiagramTransition) -> str:
        label_parts: list[str] = []
        if transition.event:
            label_parts.append(transition.event)
        if transition.guards:
            label_parts.append(f"[{', '.join(transition.guards)}]")
        return " ".join(label_parts)

    def _render_single_transition(
        self,
        transition: DiagramTransition,
        source: str,
        target: str,
        lines: list[str],
        indent: int,
    ) -> None:
        pad = "    " * indent
        label = self._format_transition_label(transition)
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
