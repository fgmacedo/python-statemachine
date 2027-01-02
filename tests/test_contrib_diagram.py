import json
import re
from contextlib import contextmanager
from unittest import mock
from urllib.parse import urljoin
from xml.etree import ElementTree

import pytest
from docutils import nodes
from sphinx.testing.util import SphinxTestApp
from statemachine.contrib.diagram import DotGraphMachine
from statemachine.contrib.diagram import main
from statemachine.contrib.diagram import quickchart_write_svg
from statemachine.contrib.diagram.extract import _format_event_names
from statemachine.contrib.diagram.model import ActionType
from statemachine.contrib.diagram.model import StateType
from statemachine.contrib.diagram.renderers.dot import DotRenderer
from statemachine.event import Event

from statemachine import State
from statemachine import StateChart

pytestmark = pytest.mark.usefixtures("requires_dot_installed")

SVG_NS = {"svg": "http://www.w3.org/2000/svg"}


def _parse_svg(graph):
    """Generate SVG from a pydot graph and parse it as XML."""
    svg_bytes = graph.create_svg()
    return ElementTree.fromstring(svg_bytes)


def _find_state_node(svg_root, state_id):
    """Find the SVG <g> element for a state node by its title text."""
    for g in svg_root.iter("{http://www.w3.org/2000/svg}g"):
        if g.get("class") != "node":
            continue
        title = g.find("{http://www.w3.org/2000/svg}title")
        if title is not None and title.text == state_id:
            return g
    return None


def _has_rectangular_fill(node_g):
    """Check if a node group has a <polygon> with a colored fill.

    A <polygon> fill inside a state node means the background is rectangular
    (no rounded corners), which is a visual regression — state backgrounds
    should use <path> with curves to match the rounded border.

    Ignores white fills and arrow-related polygons (which are in edge groups).
    """
    for polygon in node_g.findall("{http://www.w3.org/2000/svg}polygon"):
        fill = polygon.get("fill", "none")
        if fill not in ("none", "white", "black", "#ffffff"):
            return True
    return False


def _path_has_curves(d_attr):
    """Check if an SVG path `d` attribute contains curve commands (C, c, Q, q, A, a).

    Rounded corners are drawn with cubic Bezier curves (C command).
    A rectangular shape only has M (move) and L (line) commands.
    """
    return bool(re.search(r"[CcQqAa]", d_attr))


@pytest.fixture(
    params=[
        (
            "_repr_svg_",
            '<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n<!DOCTYPE svg',
        ),
        (
            "_repr_html_",
            '<div class="statemachine"><?xml version="1.0" encoding="UTF-8" standalone=',
        ),
    ]
)
def expected_reprs(request):
    return request.param


@pytest.mark.parametrize(
    "machine_name",
    [
        "AllActionsMachine",
        "OrderControl",
    ],
)
def test_machine_repr_custom_(request, machine_name, expected_reprs):
    machine_cls = request.getfixturevalue(machine_name)
    machine = machine_cls()

    magic_method, expected_repr = expected_reprs
    repr = getattr(machine, magic_method)()
    assert repr.startswith(expected_repr)


def test_machine_dot(OrderControl):
    machine = OrderControl()

    graph = DotGraphMachine(machine)
    dot = graph()

    dot_str = dot.to_string()  # or dot.to_string()
    assert dot_str.startswith("digraph OrderControl {")


class TestDiagramCmdLine:
    def test_generate_image(self, tmp_path):
        out = tmp_path / "sm.svg"

        main(["tests.examples.traffic_light_machine.TrafficLightMachine", str(out)])

        assert out.read_text().startswith(
            '<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n<!DOCTYPE svg'
        )

    def test_generate_image_from_module_path(self, tmp_path):
        """Accept a module path without the class name and auto-discover the SM class."""
        out = tmp_path / "sm.svg"

        main(["tests.examples.traffic_light_machine", str(out)])

        assert out.read_text().startswith(
            '<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n<!DOCTYPE svg'
        )

    def test_generate_complain_about_bad_sm_path(self, capsys, tmp_path):
        out = tmp_path / "sm.svg"

        expected_error = "TrafficLightMachineXXX is not a subclass of StateMachine"
        with pytest.raises(ValueError, match=expected_error):
            main(
                [
                    "tests.examples.traffic_light_machine.TrafficLightMachineXXX",
                    str(out),
                ]
            )

    def test_generate_image_with_events(self, tmp_path):
        """CLI --events instantiates the machine and sends events before rendering."""
        out = tmp_path / "sm.png"

        main(
            [
                "tests.examples.traffic_light_machine.TrafficLightMachine",
                str(out),
                "--events",
                "cycle",
                "cycle",
                "cycle",
            ]
        )

        assert out.exists()
        assert out.stat().st_size > 0

    def test_generate_complain_about_module_without_sm(self, tmp_path):
        out = tmp_path / "sm.svg"

        expected_error = "No StateMachine subclass found in module"
        with pytest.raises(ValueError, match=expected_error):
            main(["tests.examples", str(out)])

    def test_format_mermaid(self, tmp_path):
        out = tmp_path / "sm.mmd"

        main(
            [
                "tests.examples.traffic_light_machine.TrafficLightMachine",
                str(out),
                "--format",
                "mermaid",
            ]
        )

        content = out.read_text()
        assert "stateDiagram-v2" in content
        assert "green --> yellow : Cycle" in content

    def test_format_md(self, tmp_path):
        out = tmp_path / "sm.md"

        main(
            [
                "tests.examples.traffic_light_machine.TrafficLightMachine",
                str(out),
                "--format",
                "md",
            ]
        )

        content = out.read_text()
        assert "| State" in content
        assert "Cycle" in content

    def test_format_rst(self, tmp_path):
        out = tmp_path / "sm.rst"

        main(
            [
                "tests.examples.traffic_light_machine.TrafficLightMachine",
                str(out),
                "--format",
                "rst",
            ]
        )

        content = out.read_text()
        assert "+---" in content
        assert "Cycle" in content

    def test_format_mermaid_stdout(self, capsys):
        main(
            [
                "tests.examples.traffic_light_machine.TrafficLightMachine",
                "-",
                "--format",
                "mermaid",
            ]
        )

        captured = capsys.readouterr()
        assert "stateDiagram-v2" in captured.out

    def test_format_md_stdout(self, capsys):
        main(
            [
                "tests.examples.traffic_light_machine.TrafficLightMachine",
                "-",
                "--format",
                "md",
            ]
        )

        captured = capsys.readouterr()
        assert "| State" in captured.out

    def test_stdout_default_svg(self, capsys):
        """Default format to stdout writes SVG bytes."""
        main(
            [
                "tests.examples.traffic_light_machine.TrafficLightMachine",
                "-",
            ]
        )

        captured = capsys.readouterr()
        assert "<svg" in captured.out or b"<svg" in captured.out.encode()

    def test_format_mermaid_with_events(self, tmp_path):
        out = tmp_path / "sm.mmd"

        main(
            [
                "tests.examples.traffic_light_machine.TrafficLightMachine",
                str(out),
                "--format",
                "mermaid",
                "--events",
                "cycle",
            ]
        )

        content = out.read_text()
        assert "class yellow active" in content


class TestQuickChart:
    @contextmanager
    def mock_quickchart(self, origin_img_path):
        with open(origin_img_path) as f:
            expected_image = f.read()

        with mock.patch("statemachine.contrib.diagram.urlopen", spec=True) as p:
            p().read.side_effect = lambda: expected_image.encode()
            yield p

    def test_should_call_write_svg(self, OrderControl):
        sm = OrderControl()
        with self.mock_quickchart("docs/images/_oc_machine_processing.svg"):
            quickchart_write_svg(sm, "docs/images/oc_machine_processing.svg")


def test_compound_state_diagram():
    """Diagram renders compound state subgraphs."""

    class SM(StateChart):
        class parent(State.Compound, name="Parent"):
            child1 = State(initial=True)
            child2 = State(final=True)

            go = child1.to(child2)

        start = State(initial=True)
        end = State(final=True)

        enter = start.to(parent)
        finish = parent.to(end)

    graph = DotGraphMachine(SM)
    result = graph()
    assert result is not None
    dot = result.to_string()
    assert "cluster_parent" in dot


def test_parallel_state_diagram():
    """Diagram renders parallel state with dashed style."""

    class SM(StateChart):
        class p(State.Parallel, name="p"):
            class r1(State.Compound, name="r1"):
                a = State(initial=True)
                a_done = State(final=True)
                finish_a = a.to(a_done)

            class r2(State.Compound, name="r2"):
                b = State(initial=True)
                b_done = State(final=True)
                finish_b = b.to(b_done)

        start = State(initial=True)
        begin = start.to(p)

    graph = DotGraphMachine(SM)
    result = graph()
    dot = result.to_string()
    assert "cluster_p" in dot
    assert "cluster_r1" in dot
    assert "cluster_r2" in dot


def test_nested_compound_state_diagram():
    """Diagram renders nested compound states."""

    class SM(StateChart):
        class outer(State.Compound, name="Outer"):
            class inner(State.Compound, name="Inner"):
                deep = State(initial=True)
                deep_final = State(final=True)
                go_deep = deep.to(deep_final)

            start_inner = State(initial=True)
            to_inner = start_inner.to(inner)

        begin = State(initial=True)
        enter = begin.to(outer)

    graph = DotGraphMachine(SM)
    result = graph()
    dot = result.to_string()
    assert "cluster_outer" in dot
    assert "cluster_inner" in dot


def test_subgraph_dashed_style_for_parallel_parent():
    """Subgraph uses dashed border when parent state is parallel."""

    class SM(StateChart):
        class p(State.Parallel, name="p"):
            class r1(State.Compound, name="r1"):
                a = State(initial=True)

        start = State(initial=True)
        begin = start.to(p)

    dot = DotGraphMachine(SM)().to_string()
    # The region subgraph inside a parallel state should have dashed style
    assert "dashed" in dot


def test_initial_edge_with_compound_state_has_lhead():
    """Initial edge to a compound state sets lhead cluster attribute."""

    class SM(StateChart):
        class parent(State.Compound, name="Parent"):
            child1 = State(initial=True)
            child2 = State(final=True)
            go = child1.to(child2)

        start = State(initial=True)
        enter = start.to(parent)

    dot = DotGraphMachine(SM)().to_string()
    assert "lhead=" in dot
    assert "cluster_parent" in dot


def test_initial_edge_inside_compound_subgraph():
    """Compound substate has an initial edge from dot to initial child."""

    class SM(StateChart):
        class parent(State.Compound, name="Parent"):
            child1 = State(initial=True)
            child2 = State(final=True)

            go = child1.to(child2)

        start = State(initial=True)
        end = State(final=True)

        enter = start.to(parent)
        finish = parent.to(end)

    graph = DotGraphMachine(SM)
    dot = graph().to_string()
    # The compound subgraph should contain an initial point node and an edge to child1
    assert "parent_anchor" in dot
    assert "child1" in dot
    # Verify the initial edge exists (from the black-dot initial node to child1)
    # The implicit initial transition from the compound state itself is NOT rendered
    # as an edge — it is represented only by the black-dot initial node inside the cluster.
    assert "parent_anchor -> child1" not in dot
    assert "-> child1" in dot


def test_history_state_shallow_diagram():
    """DOT output contains an 'H' circle node for shallow history state."""
    from statemachine.contrib.diagram.model import DiagramState

    state = DiagramState(id="h_shallow", name="H", type=StateType.HISTORY_SHALLOW)
    renderer = DotRenderer()
    node = renderer._create_history_node(state)
    attrs = node.obj_dict["attributes"]
    assert attrs["label"] in ("H", '"H"')
    assert attrs["shape"] == "circle"


def test_history_state_deep_diagram():
    """DOT output contains an 'H*' circle node for deep history state."""
    from statemachine.contrib.diagram.model import DiagramState

    state = DiagramState(id="h_deep", name="H*", type=StateType.HISTORY_DEEP)
    renderer = DotRenderer()
    node = renderer._create_history_node(state)
    dot_str = node.to_string()
    assert "H*" in dot_str
    assert "circle" in dot_str


def test_history_state_default_transition():
    """History state's default transition appears as an edge in the diagram."""
    from statemachine.contrib.diagram.model import DiagramTransition

    transition = DiagramTransition(source="hist", targets=["child1"], event="")
    renderer = DotRenderer()
    renderer._compound_ids = set()
    edges = renderer._create_edges(transition)
    assert len(edges) == 1
    edge = edges[0]
    assert edge.obj_dict["points"] == ("hist", "child1")


def test_parallel_state_label_indicator():
    """Parallel subgraph label includes a visual indicator."""

    class SM(StateChart):
        class p(State.Parallel, name="p"):
            class r1(State.Compound, name="r1"):
                a = State(initial=True)

            class r2(State.Compound, name="r2"):
                b = State(initial=True)

        start = State(initial=True)
        begin = start.to(p)

    graph = DotGraphMachine(SM)
    dot = graph().to_string()
    # The parallel state label should contain an HTML-like label with the indicator
    assert "&#9783;" in dot


def test_history_state_in_graph_states():
    """History pseudo-state nodes appear in the full graph output."""
    from tests.examples.statechart_history_machine import PersonalityMachine

    graph = DotGraphMachine(PersonalityMachine)
    dot = graph().to_string()
    # History node should render as an 'H' circle
    assert '"H"' in dot or "H" in dot


def test_multi_target_transition_diagram():
    """Edges are created for all targets of a multi-target transition."""
    from statemachine.contrib.diagram.model import DiagramTransition

    transition = DiagramTransition(source="source", targets=["target1", "target2"], event="go")
    renderer = DotRenderer()
    renderer._compound_ids = set()
    edges = renderer._create_edges(transition)
    assert len(edges) == 2
    assert edges[0].obj_dict["points"] == ("source", "target1")
    assert edges[1].obj_dict["points"] == ("source", "target2")
    # Only the first edge gets a label
    assert "go" in edges[0].obj_dict["attributes"]["label"]
    assert edges[1].obj_dict["attributes"]["label"] == ""


def test_compound_and_parallel_mixed():
    """Full diagram with compound and parallel states renders without error."""

    class SM(StateChart):
        class top(State.Compound, name="Top"):
            class par(State.Parallel, name="Par"):
                class region1(State.Compound, name="Region1"):
                    r1_a = State(initial=True)
                    r1_b = State(final=True)
                    r1_go = r1_a.to(r1_b)

                class region2(State.Compound, name="Region2"):
                    r2_a = State(initial=True)
                    r2_b = State(final=True)
                    r2_go = r2_a.to(r2_b)

            entry = State(initial=True)
            start_par = entry.to(par)

        begin = State(initial=True)
        enter_top = begin.to(top)

    graph = DotGraphMachine(SM)
    dot = graph().to_string()
    assert "cluster_top" in dot
    assert "cluster_par" in dot
    assert "cluster_region1" in dot
    assert "cluster_region2" in dot
    # Parallel indicator
    assert "&#9783;" in dot
    # Implicit initial transitions from compound states are NOT rendered as edges —
    # they are represented by the black-dot initial node inside each cluster.
    assert "top_anchor -> entry" not in dot
    assert "-> entry" in dot


class TestSVGShapeConsistency:
    """Verify that active and inactive states render with the same shape in SVG.

    These tests parse the generated SVG to catch visual regressions that are
    hard to spot by inspecting DOT source alone. For example, using `bgcolor`
    on a `<td>` instead of a `<table>` causes Graphviz to render a rectangular
    `<polygon>` behind a rounded `<path>` border — the DOT looks fine but the
    visual result is broken.
    """

    def test_active_state_has_no_rectangular_fill(self):
        """Active state background must use rounded <path>, not rectangular <polygon>."""
        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()  # starts in Green
        graph = DotGraphMachine(sm).get_graph()
        svg = _parse_svg(graph)

        green_node = _find_state_node(svg, "green")
        assert green_node is not None, "Could not find 'green' node in SVG"
        assert not _has_rectangular_fill(green_node), (
            "Active state 'green' has a rectangular <polygon> fill — "
            "expected a rounded <path> fill to match the border shape"
        )

    def test_active_and_inactive_states_use_same_svg_element_type(self):
        """Active and inactive states must both render as rounded <path> elements.

        With ``shape=rectangle`` + ``style="rounded, filled"``, Graphviz renders
        each state as a single ``<path>`` with cubic Bezier curves (``C`` commands)
        for rounded corners. Both the fill and stroke are in the same ``<path>``.

        A regression would be if the active state rendered differently — e.g., a
        rectangular ``<polygon>`` for the fill behind a rounded ``<path>`` border.
        """
        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        graph = DotGraphMachine(sm).get_graph()
        svg = _parse_svg(graph)

        for state_id in ("green", "yellow", "red"):
            node = _find_state_node(svg, state_id)
            assert node is not None, f"Could not find '{state_id}' node in SVG"

            # Each state should have at least one <path> with rounded curves
            paths = node.findall("{http://www.w3.org/2000/svg}path")
            assert len(paths) >= 1, (
                f"State '{state_id}' should have at least 1 <path>, found {len(paths)}"
            )
            for p in paths:
                assert _path_has_curves(p.get("d", "")), (
                    f"State '{state_id}' has a <path> without curves — not rounded"
                )

    def test_no_state_node_has_rectangular_colored_fill(self):
        """No state in the diagram should have a rectangular <polygon> colored fill."""

        class SM(StateChart):
            s1 = State(initial=True)
            s2 = State()
            s3 = State(final=True)
            go = s1.to(s2)
            finish = s2.to(s3)

        sm = SM()
        sm.go()  # move to s2
        graph = DotGraphMachine(sm).get_graph()
        svg = _parse_svg(graph)

        for state_id in ("s1", "s2", "s3"):
            node = _find_state_node(svg, state_id)
            if node is None:
                continue
            assert not _has_rectangular_fill(node), (
                f"State '{state_id}' has a rectangular <polygon> colored fill"
            )


class TestExtract:
    """Tests for extract.py edge cases."""

    def test_deep_history_state_type(self):
        """Deep history state is correctly typed in the extracted graph."""
        from statemachine.contrib.diagram.extract import extract

        from tests.machines.showcase_deep_history import DeepHistorySC

        graph = extract(DeepHistorySC)
        # Find the history state in the outer compound's children
        outer = next(s for s in graph.states if s.id == "outer")
        h_state = next(s for s in outer.children if s.type == StateType.HISTORY_DEEP)
        assert h_state is not None

    def test_top_level_history_state_and_default_extracted(self):
        """Top-level history states and their default transitions appear in the extracted graph."""
        from statemachine.contrib.diagram.extract import extract

        from statemachine import HistoryState

        class Lamp(StateChart):
            off = State(initial=True)
            on = State()
            h = HistoryState()
            default = h.to(off)
            press = off.to(on)
            reset = on.to(h)

        graph = extract(Lamp)
        state_ids = {s.id for s in graph.states}
        assert state_ids == {"off", "on", "h"}
        assert any(t.source == "h" and t.targets == ["off"] for t in graph.transitions)

    def test_internal_transition_actions_extracted(self):
        """Internal transitions with actions are extracted into state actions."""
        from statemachine.contrib.diagram.extract import extract

        from tests.machines.showcase_internal import InternalSC

        graph = extract(InternalSC)
        monitoring = next(s for s in graph.states if s.id == "monitoring")
        internal_actions = [a for a in monitoring.actions if a.type == ActionType.INTERNAL]
        assert len(internal_actions) >= 1
        assert any("check" in a.body for a in internal_actions)

    def test_internal_transition_skipped_in_bidirectional(self):
        """Internal transitions are skipped in _collect_bidirectional_compound_ids."""
        from statemachine.contrib.diagram.extract import extract

        class SM(StateChart):
            class parent(State.Compound, name="Parent"):
                child1 = State(initial=True)
                child2 = State(final=True)

                def log(self): ...

                check = child1.to.itself(internal=True, on="log")
                go = child1.to(child2)

            start = State(initial=True)
            end = State(final=True)

            enter = start.to(parent)
            finish = parent.to(end)

        graph = extract(SM)
        # parent has both incoming and outgoing, so it should be bidirectional
        assert "parent" in graph.bidirectional_compound_ids

    def test_internal_transition_without_action(self):
        """Internal transition without on action has no internal action in diagram."""
        from statemachine.contrib.diagram.extract import extract

        class SM(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)

            noop = s1.to.itself(internal=True)
            go = s1.to(s2)

        graph = extract(SM)
        s1 = next(s for s in graph.states if s.id == "s1")
        internal_actions = [a for a in s1.actions if a.type == ActionType.INTERNAL]
        assert internal_actions == []

    def test_internal_transitions_that_exit_or_enter_states_are_edges(self):
        """Only an atomic internal self-transition is an in-state action."""
        from statemachine.contrib.diagram.extract import extract

        class Ticket(StateChart):
            class open(State.Compound, name="Open"):
                new = State(initial=True)
                escalated = State()

                note = new.to.itself(internal=True, on="log")

            closed = State(final=True)

            def log(self): ...

            escalate = open.to(open.escalated, internal=True, on="log")
            restart = open.to.itself(internal=True, on="log")
            triage = open.to(open.escalated, internal=True, cond="urgent")
            close = open.to(closed)

            urgent = False

        graph = extract(Ticket)
        by_event = {t.event.lower(): t for t in graph.transitions if t.event}
        assert by_event["escalate"].targets == ["escalated"]
        assert by_event["restart"].targets == ["open"]
        assert [event for event, t in by_event.items() if t.is_internal] == ["note"]

        open_state = next(s for s in graph.states if s.id == "open")
        assert [a for a in open_state.actions if a.type == ActionType.INTERNAL] == []
        new = next(s for s in open_state.children if s.id == "new")
        assert [a.body for a in new.actions if a.type == ActionType.INTERNAL] == ["note / log"]

    def test_only_initial_transitions_are_marked_initial(self):
        """An eventless transition from a compound state to a child is drawn as an edge."""
        from statemachine.contrib.diagram.extract import extract

        class Ticket(StateChart):
            class open(State.Compound, name="Open"):
                new = State(initial=True)
                escalated = State()

            closed = State(final=True)

            open.to(open.escalated, internal=True, cond="urgent")
            close = open.to(closed)

            urgent = False

        graph = extract(Ticket)
        from_open = [t for t in graph.transitions if t.source == "open" and not t.event]
        assert sorted((t.targets, t.is_initial) for t in from_open) == [
            (["escalated"], False),
            (["new"], True),
        ]

    @pytest.mark.parametrize("fmt", ["dot", "mermaid", "md"])
    def test_internal_transitions_of_compound_states_are_rendered(self, fmt):
        class Ticket(StateChart):
            class open(State.Compound, name="Open"):
                new = State(initial=True)
                escalated = State()

            closed = State(final=True)

            escalate = open.to(open.escalated, internal=True)
            restart = open.to.itself(internal=True)
            close = open.to(closed)

        text = format(Ticket, fmt).lower()
        assert "escalate" in text
        assert "restart" in text

    def test_eventless_transition_leaving_a_compound_state_is_an_edge(self):
        from statemachine.contrib.diagram.extract import extract

        class Ticket(StateChart):
            class open(State.Compound, name="Open"):
                new = State(initial=True)

            closed = State(final=True)

            open.to(closed, cond="resolved")

            resolved = False

        graph = extract(Ticket)
        leaving = next(t for t in graph.transitions if t.targets == ["closed"])
        assert not leaving.is_initial
        assert "| Open  |       | resolved | Closed |" in format(Ticket, "md")

    def test_initial_transition_does_not_make_a_compound_bidirectional(self):
        from statemachine.contrib.diagram.extract import extract

        class Ticket(StateChart):
            draft = State(initial=True)

            class open(State.Compound, name="Open"):
                new = State(initial=True, final=True)

            submit = draft.to(open)

        assert extract(Ticket).bidirectional_compound_ids == set()

    def test_dot_edges_of_a_bidirectional_compound_use_declared_anchors(self):
        class Ticket(StateChart):
            class open(State.Compound, name="Open"):
                new = State(initial=True)
                assigned = State(final=True)

                assign = new.to(assigned)

            closed = State(final=True)

            restart = open.to.itself(internal=True)
            comment = open.to(None, on="add_comment")
            close = open.to(closed)

            def add_comment(self): ...

        endpoints = re.findall(r"^(\w+) -> (\w+)", format(Ticket, "dot"), flags=re.MULTILINE)
        anchors = {node for edge in endpoints for node in edge if "anchor" in node}
        assert anchors == {"open_anchor_in", "open_anchor_out"}

    def test_extract_invalid_type_raises(self):
        """extract() raises TypeError for invalid input."""
        from statemachine.contrib.diagram.extract import extract

        with pytest.raises(TypeError, match="Expected a StateChart"):
            extract("not a machine")  # type: ignore[arg-type]

    def test_resolve_initial_fallback(self):
        """When no explicit initial, first candidate gets is_initial=True."""
        from statemachine.contrib.diagram.extract import _resolve_initial_states
        from statemachine.contrib.diagram.model import DiagramState

        states = [
            DiagramState(id="a", name="A", type=StateType.REGULAR),
            DiagramState(id="b", name="B", type=StateType.REGULAR),
        ]
        _resolve_initial_states(states)
        assert states[0].is_initial is True


class TestFormatEventNames:
    """Tests for _format_event_names — alias filtering for diagram display."""

    def test_simple_event_uses_name(self):
        """A plain event displays its human-readable name."""

        class SM(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            go = s1.to(s2)

        t = SM.s1.transitions[0]
        assert _format_event_names(t) == "Go"

    def test_done_state_alias_filtered(self):
        """done_state_X registers both underscore and dot forms; only underscore is shown."""

        class SM(StateChart):
            class parent(State.Compound):
                child = State(initial=True)
                done = State(final=True)
                finish = child.to(done)

            end = State(final=True)
            done_state_parent = parent.to(end)

        t = next(t for t in SM.parent.transitions if t.event and "done_state" in t.event)
        result = _format_event_names(t)
        assert result == "Done state parent"
        assert "done.state" not in result

    def test_done_invoke_alias_filtered(self):
        """done_invoke_X alias filtering works the same as done_state_X."""

        class SM(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            done_invoke_child = s1.to(s2)

        t = SM.s1.transitions[0]
        result = _format_event_names(t)
        assert result == "Done invoke child"
        assert "done.invoke" not in result

    def test_error_alias_filtered(self):
        """error_X registers both error_X and error.X; only underscore is shown."""

        class SM(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            error_execution = s1.to(s2)

        t = SM.s1.transitions[0]
        result = _format_event_names(t)
        assert result == "Error execution"
        assert "error.execution" not in result

    def test_multiple_distinct_events_preserved(self):
        """Multiple distinct events on one transition are all preserved."""

        class SM(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            go = s1.to(s2)
            also = s1.to(s2)

        # Add a second event to the first transition
        t = SM.s1.transitions[0]
        t.add_event("also")
        result = _format_event_names(t)
        assert "Go" in result
        assert "Also" in result

    def test_eventless_transition_returns_empty(self):
        """A transition with no events returns an empty string."""

        class SM(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            s1.to(s2, cond="always_true")

            def always_true(self):
                return True

        # Find the eventless transition
        t = next(t for t in SM.s1.transitions if not list(t.events))
        assert _format_event_names(t) == ""

    def test_dot_only_event_preserved(self):
        """An event whose ID contains dots but has no underscore alias is preserved."""

        class SM(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)
            go = s1.to(s2)

        from statemachine.transition import Transition

        t = Transition(source=SM.s1, target=SM.s2, event="custom.event")
        assert _format_event_names(t) == "Custom event"

    def test_explicit_event_name_displayed(self):
        """An Event with an explicit name= shows the human-readable name."""

        class SM(StateChart):
            active = State(initial=True)
            suspended = State(final=True)

            suspend = Event(
                active.to(suspended),
                name="Human Suspend",
            )

        t = SM.active.transitions[0]
        assert _format_event_names(t) == "Human Suspend"


class TestDotRendererEdgeCases:
    """Tests for dot.py edge cases."""

    def test_compound_state_with_actions_label(self):
        """Compound state with entry/exit actions renders action rows in label."""

        class SM(StateChart):
            class parent(State.Compound, name="Parent"):
                child = State(initial=True)

                def on_enter_parent(self): ...

            start = State(initial=True)
            enter = start.to(parent)

        dot = DotGraphMachine(SM)().to_string()
        # The compound label should contain the entry action
        assert "entry" in dot.lower() or "on_enter_parent" in dot

    def test_internal_action_format(self):
        """Internal action uses body directly (no 'entry /' prefix)."""
        renderer = DotRenderer()
        from statemachine.contrib.diagram.model import DiagramAction

        action = DiagramAction(type=ActionType.INTERNAL, body="check / log_status")
        result = renderer._format_action(action)
        assert result == "check / log_status"

    def test_targetless_transition_self_loop(self):
        """Transition with no target falls back to source as destination."""
        from statemachine.contrib.diagram.model import DiagramTransition

        transition = DiagramTransition(source="s1", targets=[], event="tick")
        renderer = DotRenderer()
        renderer._compound_ids = set()
        edges = renderer._create_edges(transition)
        assert len(edges) == 1
        # With no targets, target_ids becomes [None], and dst becomes source
        assert edges[0].obj_dict["points"][1] == "s1"

    def test_compound_edge_anchor_non_bidirectional(self):
        """Non-bidirectional compound state uses generic _anchor node."""
        renderer = DotRenderer()
        renderer._compound_bidir_ids = {"other"}
        result = renderer._compound_edge_anchor("my_state", "out")
        assert result == "my_state_anchor"


class TestDiagramMainModule:
    """Tests for __main__.py."""

    def test_main_module_execution(self, tmp_path):
        """python -m statemachine.contrib.diagram works."""
        import runpy

        out = tmp_path / "sm.svg"
        with mock.patch(
            "sys.argv",
            [
                "statemachine.contrib.diagram",
                "tests.examples.traffic_light_machine.TrafficLightMachine",
                str(out),
            ],
        ):
            with pytest.raises(SystemExit) as exc_info:
                runpy.run_module(
                    "statemachine.contrib.diagram", run_name="__main__", alter_sys=True
                )
            assert exc_info.value.code is None
        assert out.exists()


class TestSphinxDirective:
    """Unit tests for the statemachine-diagram Sphinx directive."""

    def test_parse_events(self):
        from statemachine.contrib.diagram.sphinx_ext import _parse_events

        assert _parse_events("start, ship") == ["start", "ship"]
        assert _parse_events("single") == ["single"]
        assert _parse_events(" a , b , c ") == ["a", "b", "c"]
        assert _parse_events("") == []

    def test_import_and_render_class(self, tmp_path):
        """Directive logic: import a class and generate SVG."""
        from statemachine.contrib.diagram import DotGraphMachine
        from statemachine.contrib.diagram import import_sm

        sm_class = import_sm("tests.examples.order_control_machine.OrderControl")
        graph = DotGraphMachine(sm_class).get_graph()
        svg_bytes = graph.create_svg()
        assert svg_bytes.startswith(b"<?xml")

    def test_import_and_render_with_events(self, tmp_path):
        """Directive logic: import, instantiate, send events, render SVG."""
        from statemachine.contrib.diagram import DotGraphMachine
        from statemachine.contrib.diagram import import_sm
        from statemachine.contrib.diagram.sphinx_ext import _parse_events

        sm_class = import_sm("tests.examples.traffic_light_machine.TrafficLightMachine")
        machine = sm_class()
        for event_name in _parse_events("cycle"):
            machine.send(event_name)

        graph = DotGraphMachine(machine).get_graph()
        svg_bytes = graph.create_svg()
        assert svg_bytes.startswith(b"<?xml")

    def test_import_invalid_qualname(self):
        """import_sm raises for invalid class paths."""
        from statemachine.contrib.diagram import import_sm

        with pytest.raises((ValueError, ModuleNotFoundError)):
            import_sm("nonexistent.module.SomeMachine")


class TestSplitLength:
    """Tests for the _split_length helper."""

    def test_split_pt(self):
        from statemachine.contrib.diagram.sphinx_ext import _split_length

        value, unit = _split_length("702pt")
        assert value == pytest.approx(702.0)
        assert unit == "pt"

    def test_split_px(self):
        from statemachine.contrib.diagram.sphinx_ext import _split_length

        value, unit = _split_length("100px")
        assert value == pytest.approx(100.0)
        assert unit == "px"

    def test_split_float(self):
        from statemachine.contrib.diagram.sphinx_ext import _split_length

        value, unit = _split_length("12.5em")
        assert value == pytest.approx(12.5)
        assert unit == "em"

    def test_split_no_match(self):
        from statemachine.contrib.diagram.sphinx_ext import _split_length

        value, unit = _split_length("auto")
        assert value == pytest.approx(0.0)
        assert unit == "auto"


class TestAlignSpec:
    """Tests for _align_spec option validator."""

    def test_valid_values(self):
        from statemachine.contrib.diagram.sphinx_ext import _align_spec

        assert _align_spec("left") == "left"
        assert _align_spec("center") == "center"
        assert _align_spec("right") == "right"

    def test_invalid_value(self):
        from statemachine.contrib.diagram.sphinx_ext import _align_spec

        with pytest.raises(ValueError, match="top"):
            _align_spec("top")


class TestSetup:
    """Tests for the Sphinx extension setup function."""

    def test_setup_returns_metadata(self):
        from statemachine.contrib.diagram.sphinx_ext import setup

        app = mock.MagicMock()
        result = setup(app)
        assert result["version"] == "0.1"
        assert result["parallel_read_safe"] is True
        assert result["parallel_write_safe"] is True
        app.add_directive.assert_called_once_with("statemachine-diagram", mock.ANY)


class TestPrepareSvg:
    """Tests for StateMachineDiagram._prepare_svg."""

    def _make_directive(self, options=None):
        from statemachine.contrib.diagram.sphinx_ext import StateMachineDiagram

        directive = StateMachineDiagram.__new__(StateMachineDiagram)
        directive.options = options or {}
        directive.arguments = ["test.Module"]
        return directive

    def test_strips_xml_prologue(self):
        svg_text = (
            '<?xml version="1.0"?>\n<!DOCTYPE svg>\n'
            '<svg width="100pt" height="50pt" viewBox="0 0 100 50">'
            "<circle/></svg>"
        )
        directive = self._make_directive()
        svg_tag, _, _ = directive._prepare_svg(svg_text)

        assert not svg_tag.startswith("<?xml")
        assert svg_tag.startswith("<svg")
        assert "</svg>" in svg_tag

    def test_extracts_intrinsic_dimensions(self):
        svg_text = '<svg width="702pt" height="170pt"><rect/></svg>'
        directive = self._make_directive()
        _, w, h = directive._prepare_svg(svg_text)

        assert w == "702pt"
        assert h == "170pt"

    def test_removes_fixed_dimensions(self):
        svg_text = '<svg width="702pt" height="170pt" viewBox="0 0 702 170"><rect/></svg>'
        directive = self._make_directive()
        svg_tag, _, _ = directive._prepare_svg(svg_text)

        assert 'width="702pt"' not in svg_tag
        assert 'height="170pt"' not in svg_tag
        assert "viewBox" in svg_tag

    def test_handles_no_dimensions(self):
        svg_text = '<svg viewBox="0 0 100 50"><rect/></svg>'
        directive = self._make_directive()
        _, w, h = directive._prepare_svg(svg_text)

        assert w == ""
        assert h == ""

    def test_handles_px_dimensions(self):
        svg_text = '<svg width="200px" height="100px"><rect/></svg>'
        directive = self._make_directive()
        _, w, h = directive._prepare_svg(svg_text)

        assert w == "200px"
        assert h == "100px"


class TestBuildSvgStyles:
    """Tests for StateMachineDiagram._build_svg_styles."""

    def _make_directive(self, options=None):
        from statemachine.contrib.diagram.sphinx_ext import StateMachineDiagram

        directive = StateMachineDiagram.__new__(StateMachineDiagram)
        directive.options = options or {}
        return directive

    def test_intrinsic_width_as_max_width(self):
        directive = self._make_directive()
        result = directive._build_svg_styles("702pt", "170pt")
        assert "max-width: 702pt" in result
        assert "height: auto" in result

    def test_explicit_width(self):
        directive = self._make_directive({"width": "400px"})
        result = directive._build_svg_styles("702pt", "170pt")
        assert "width: 400px" in result
        assert "max-width" not in result

    def test_explicit_height(self):
        directive = self._make_directive({"height": "200px"})
        result = directive._build_svg_styles("702pt", "170pt")
        assert "height: 200px" in result
        assert "height: auto" not in result

    def test_scale(self):
        directive = self._make_directive({"scale": "50%"})
        result = directive._build_svg_styles("702pt", "170pt")
        assert "width: 351.0pt" in result
        assert "height: 85.0pt" in result

    def test_scale_without_intrinsic(self):
        directive = self._make_directive({"scale": "50%"})
        result = directive._build_svg_styles("", "")
        # No width/height when no intrinsic dimensions to scale
        assert "max-width" not in result
        assert "height: auto" in result

    def test_no_dimensions(self):
        directive = self._make_directive()
        result = directive._build_svg_styles("", "")
        assert "height: auto" in result

    def test_explicit_width_overrides_scale(self):
        directive = self._make_directive({"width": "300px", "scale": "50%"})
        result = directive._build_svg_styles("702pt", "170pt")
        assert "width: 300px" in result
        assert "351" not in result


class TestBuildWrapperClasses:
    """Tests for StateMachineDiagram._build_wrapper_classes."""

    def _make_directive(self, options=None):
        from statemachine.contrib.diagram.sphinx_ext import StateMachineDiagram

        directive = StateMachineDiagram.__new__(StateMachineDiagram)
        directive.options = options or {}
        return directive

    def test_default_center_align(self):
        directive = self._make_directive()
        classes = directive._build_wrapper_classes()
        assert classes == ["statemachine-diagram", "align-center"]

    def test_custom_align(self):
        directive = self._make_directive({"align": "left"})
        classes = directive._build_wrapper_classes()
        assert classes == ["statemachine-diagram", "align-left"]

    def test_extra_css_classes(self):
        directive = self._make_directive({"class": ["my-class", "another"]})
        classes = directive._build_wrapper_classes()
        assert classes == ["statemachine-diagram", "align-center", "my-class", "another"]


class TestResolveTarget:
    """Tests for StateMachineDiagram._resolve_target."""

    def _make_directive(self, options=None, tmp_path=None):
        from statemachine.contrib.diagram.sphinx_ext import StateMachineDiagram

        directive = StateMachineDiagram.__new__(StateMachineDiagram)
        directive.options = options or {}
        directive.arguments = ["my.module.MyMachine"]
        if tmp_path is not None:
            directive.state = mock.MagicMock()
            directive.state.document.settings.env.app.outdir = str(tmp_path)
        return directive

    def test_no_target_option(self):
        directive = self._make_directive()
        assert directive._resolve_target("<svg/>") == ("", "")

    def test_explicit_target_url(self):
        directive = self._make_directive({"target": "https://example.com/diagram.svg"})
        assert directive._resolve_target("<svg/>") == ("https://example.com/diagram.svg", "")

    def test_empty_target_generates_file(self, tmp_path):
        directive = self._make_directive({"target": ""}, tmp_path=tmp_path)
        svg_data = "<svg><rect/></svg>"
        href, filename = directive._resolve_target(svg_data)

        assert filename.startswith("statemachine-")
        assert filename.endswith(".svg")
        assert href == f"_images/{filename}"

        # Verify the file was written
        images_dir = tmp_path / "_images"
        svg_files = list(images_dir.glob("statemachine-*.svg"))
        assert len(svg_files) == 1
        assert svg_files[0].read_text(encoding="utf-8") == svg_data

    def test_empty_target_deterministic_filename(self, tmp_path):
        """Same qualname + events produces the same filename."""
        directive1 = self._make_directive({"target": "", "events": "go"}, tmp_path=tmp_path)
        directive2 = self._make_directive({"target": "", "events": "go"}, tmp_path=tmp_path)
        result1 = directive1._resolve_target("<svg>1</svg>")
        result2 = directive2._resolve_target("<svg>2</svg>")
        assert result1 == result2

    def test_different_events_different_filename(self, tmp_path):
        """Different events produce different filenames."""
        d1 = self._make_directive({"target": "", "events": "a"}, tmp_path=tmp_path)
        d2 = self._make_directive({"target": "", "events": "b"}, tmp_path=tmp_path)
        assert d1._resolve_target("<svg/>") != d2._resolve_target("<svg/>")


@pytest.mark.parametrize("buildername", ["html", "dirhtml", "singlehtml"])
@pytest.mark.parametrize("docname", ["index", "guide/overview", "guide/index"])
def test_sphinx_zoom_link_resolves_under_documentation_prefix(
    tmp_path, request, buildername, docname
):
    srcdir = tmp_path / "src"
    srcdir.mkdir()
    (srcdir / "conf.py").write_text(
        'extensions = ["statemachine.contrib.diagram.sphinx_ext"]\n', encoding="utf-8"
    )
    document = srcdir / f"{docname}.rst"
    document.parent.mkdir(parents=True, exist_ok=True)
    document.write_text(
        "Diagram\n=======\n\n"
        ".. statemachine-diagram:: tests.examples.traffic_light_machine.TrafficLightMachine\n"
        "   :target:\n",
        encoding="utf-8",
    )
    if docname != "index":
        (srcdir / "index.rst").write_text(
            f"Index\n=====\n\n.. toctree::\n\n   {docname}\n", encoding="utf-8"
        )
    app = SphinxTestApp(
        buildername=buildername, srcdir=srcdir, builddir=tmp_path / "build", freshenv=True
    )
    request.addfinalizer(app.cleanup)
    app.build()
    assert app.statuscode == 0
    assert app.warning.getvalue() == ""
    page = (
        app.outdir / "index.html"
        if buildername == "singlehtml"
        else app.builder.get_outfilename(docname)
    )
    with open(page, encoding="utf-8") as f:
        match = re.search(r'href="([^"]*statemachine-[^"]+\.svg)"', f.read())
    assert match is not None
    href = match.group(1)
    filename = href.rsplit("/", 1)[-1]
    prefix = "https://example.com/project/en/stable/"
    page_url = urljoin(prefix, app.builder.get_target_uri(docname))
    assert urljoin(page_url, href) == f"{prefix}_images/{filename}"
    assert (app.outdir / "_images" / filename).is_file()


class TestResolveZoomLinks:
    """Tests for the ``doctree-resolved`` handler that relativizes zoom hrefs."""

    def _doctree(self, html):
        doctree = nodes.document(None, None)
        raw = nodes.raw("", html, format="html")
        doctree += raw
        return doctree, raw

    def _app(self, fmt="html", page_uri="guide/overview.html"):
        app = mock.MagicMock()
        app.builder.format = fmt
        app.builder.get_target_uri.return_value = page_uri
        return app

    def test_rewrites_href_relative_to_page(self):
        from statemachine.contrib.diagram.sphinx_ext import _resolve_zoom_links

        doctree, raw = self._doctree('<a href="_images/statemachine-abc.svg">x</a>')
        raw["zoom_filename"] = "statemachine-abc.svg"
        _resolve_zoom_links(self._app(), doctree, "guide/overview")
        assert raw.astext() == '<a href="../_images/statemachine-abc.svg">x</a>'

    def test_strips_fragment_from_singlehtml_page_uri(self):
        from statemachine.contrib.diagram.sphinx_ext import _resolve_zoom_links

        doctree, raw = self._doctree('<a href="_images/statemachine-abc.svg">x</a>')
        raw["zoom_filename"] = "statemachine-abc.svg"
        _resolve_zoom_links(self._app(page_uri="#document-index"), doctree, "index")
        assert raw.astext() == '<a href="_images/statemachine-abc.svg">x</a>'

    def test_skips_raw_nodes_without_zoom_file(self):
        from statemachine.contrib.diagram.sphinx_ext import _resolve_zoom_links

        doctree, raw = self._doctree('<a href="https://example.com/x.svg">x</a>')
        _resolve_zoom_links(self._app(), doctree, "guide/overview")
        assert raw.astext() == '<a href="https://example.com/x.svg">x</a>'

    def test_skips_non_html_builders(self):
        from statemachine.contrib.diagram.sphinx_ext import _resolve_zoom_links

        doctree, raw = self._doctree('<a href="_images/statemachine-abc.svg">x</a>')
        raw["zoom_filename"] = "statemachine-abc.svg"
        _resolve_zoom_links(self._app(fmt="latex"), doctree, "guide/overview")
        assert raw.astext() == '<a href="_images/statemachine-abc.svg">x</a>'


class TestDirectiveRun:
    """Integration tests for StateMachineDiagram.run()."""

    _QUALNAME = "tests.examples.traffic_light_machine.TrafficLightMachine"

    def _make_directive(self, tmp_path, options=None):
        from statemachine.contrib.diagram.sphinx_ext import StateMachineDiagram

        directive = StateMachineDiagram.__new__(StateMachineDiagram)
        directive.options = options or {}
        directive.lineno = 1
        directive.state_machine = mock.MagicMock()
        directive.state = mock.MagicMock()
        directive.state.document.settings.env.app.outdir = str(tmp_path)
        directive.content_offset = 0
        return directive

    def _run(self, tmp_path, qualname=None, options=None):
        directive = self._make_directive(tmp_path, options=options)
        directive.arguments = [qualname or self._QUALNAME]
        return directive, directive.run()

    def test_render_class_diagram(self, tmp_path):
        """Renders a class diagram (no events) as inline SVG."""
        _, result = self._run(tmp_path)

        assert len(result) == 1
        node = result[0]
        assert isinstance(node, nodes.raw)
        assert node["format"] == "html"
        html = node.astext()
        assert "<svg" in html
        assert "statemachine-diagram" in html
        assert "align-center" in html

    def test_render_with_events(self, tmp_path):
        """Renders a diagram after sending events."""
        _, result = self._run(tmp_path, options={"events": "cycle"})

        assert len(result) == 1
        assert isinstance(result[0], nodes.raw)
        assert "<svg" in result[0].astext()

    def test_render_with_empty_events(self, tmp_path):
        """Empty :events: instantiates the machine (highlights initial state)."""
        _, result = self._run(tmp_path, options={"events": ""})

        assert len(result) == 1
        assert isinstance(result[0], nodes.raw)

    def test_render_with_caption(self, tmp_path):
        """Caption wraps the diagram in a <figure> element."""
        _, result = self._run(tmp_path, options={"caption": "My caption"})

        html = result[0].astext()
        assert "<figure" in html
        assert "<figcaption>My caption</figcaption>" in html

    def test_render_with_figclass(self, tmp_path):
        """figclass adds extra CSS classes to the figure wrapper."""
        _, result = self._run(tmp_path, options={"caption": "Test", "figclass": ["extra-fig"]})

        assert "extra-fig" in result[0].astext()

    def test_render_with_alt(self, tmp_path):
        """Custom alt text appears in aria-label."""
        _, result = self._run(tmp_path, options={"alt": "Traffic light diagram"})

        assert 'aria-label="Traffic light diagram"' in result[0].astext()

    def test_render_default_alt(self, tmp_path):
        """Default alt text uses the class name from the qualname."""
        _, result = self._run(tmp_path)

        assert 'aria-label="TrafficLightMachine"' in result[0].astext()

    def test_render_with_explicit_target(self, tmp_path):
        """Explicit target wraps diagram in a link."""
        _, result = self._run(tmp_path, options={"target": "https://example.com"})

        html = result[0].astext()
        assert 'href="https://example.com"' in html
        assert 'target="_blank"' in html

    def test_render_with_empty_target(self, tmp_path):
        """Empty target auto-generates a zoom SVG file."""
        _, result = self._run(tmp_path, options={"target": ""})

        assert 'href="_images/statemachine-' in result[0].astext()
        images_dir = tmp_path / "_images"
        assert any(images_dir.glob("statemachine-*.svg"))

    def test_render_with_align(self, tmp_path):
        """Align option controls CSS class."""
        _, result = self._run(tmp_path, options={"align": "left"})

        assert "align-left" in result[0].astext()

    def test_render_with_width(self, tmp_path):
        """Width option is applied as inline style."""
        _, result = self._run(tmp_path, options={"width": "400px"})

        assert "width: 400px" in result[0].astext()

    def test_render_with_name(self, tmp_path):
        """Name option calls add_name for cross-referencing."""
        directive = self._make_directive(tmp_path, options={"name": "my-diagram"})
        directive.arguments = [self._QUALNAME]
        result = directive.run()

        assert len(result) == 1

    def test_render_with_class(self, tmp_path):
        """Custom CSS classes appear in the wrapper."""
        _, result = self._run(tmp_path, options={"class": ["custom-class"]})

        assert "custom-class" in result[0].astext()

    def test_invalid_qualname_returns_warning(self, tmp_path):
        """Invalid qualname returns a warning node."""
        directive, result = self._run(tmp_path, qualname="nonexistent.module.BadMachine")

        assert len(result) == 1
        directive.state_machine.reporter.warning.assert_called_once()
        call_args = directive.state_machine.reporter.warning.call_args
        assert "could not import" in call_args[0][0]

    def test_render_failure_returns_warning(self, tmp_path):
        """Diagram generation failure returns a warning node."""
        with mock.patch(
            "statemachine.contrib.diagram.DotGraphMachine",
            side_effect=RuntimeError("render failed"),
        ):
            directive, result = self._run(tmp_path)

        assert len(result) == 1
        directive.state_machine.reporter.warning.assert_called_once()
        call_args = directive.state_machine.reporter.warning.call_args
        assert "failed to generate" in call_args[0][0]

    def test_render_without_caption_uses_div(self, tmp_path):
        """Without caption, the wrapper is a plain <div>."""
        _, result = self._run(tmp_path)

        html = result[0].astext()
        assert "<figure" not in html
        assert "<div" in html


class TestGraphMethod:
    """Test the ``_graph()`` convenience method on state machine instances."""

    def test_graph_returns_pydot_dot(self):
        import pydot

        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        graph = sm._graph()
        assert isinstance(graph, pydot.Dot)

    def test_graph_reflects_active_state(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        sm.send("cycle")
        svg_root = _parse_svg(sm._graph())
        yellow_node = _find_state_node(svg_root, "yellow")
        assert yellow_node is not None


class TestFormat:
    """Tests for StateChart.__format__ (instance and class)."""

    def test_format_mermaid_instance(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        result = f"{sm:mermaid}"
        assert "stateDiagram-v2" in result
        assert "class green active" in result

    def test_format_mermaid_class(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = f"{TrafficLightMachine:mermaid}"
        assert "stateDiagram-v2" in result
        assert "green --> yellow : Cycle" in result

    def test_format_md_instance(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        result = f"{sm:md}"
        assert "| State" in result
        assert "Cycle" in result

    def test_format_md_class(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = f"{TrafficLightMachine:md}"
        assert "| State" in result

    def test_format_markdown_alias(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = format(TrafficLightMachine, "markdown")
        assert "| State" in result

    def test_format_rst_instance(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        result = f"{sm:rst}"
        assert "+---" in result

    def test_format_rst_class(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = f"{TrafficLightMachine:rst}"
        assert "+---" in result

    def test_format_dot_instance(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        result = f"{sm:dot}"
        assert result.startswith("digraph TrafficLightMachine {")
        assert "green" in result

    def test_format_dot_class(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = f"{TrafficLightMachine:dot}"
        assert result.startswith("digraph TrafficLightMachine {")

    def test_format_empty_falls_back_to_repr(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        result = f"{sm:}"
        assert "TrafficLightMachine(" in result

    def test_format_empty_class(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = f"{TrafficLightMachine:}"
        assert "TrafficLightMachine" in result

    def test_format_invalid_raises(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        with pytest.raises(ValueError, match="Unsupported format"):
            f"{sm:invalid}"

    def test_format_invalid_class_raises(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        with pytest.raises(ValueError, match="Unsupported format"):
            f"{TrafficLightMachine:invalid}"


class TestDocstringExpansion:
    """Tests for {statechart:FORMAT} placeholder expansion in docstrings."""

    def test_md_placeholder(self):
        from statemachine.state import State
        from statemachine.statemachine import StateChart

        class MyMachine(StateChart):
            """Machine.

            {statechart:md}
            """

            s1 = State(initial=True)
            s2 = State(final=True)

            go = s1.to(s2)

        assert "| State" in MyMachine.__doc__
        assert "{statechart:md}" not in MyMachine.__doc__

    def test_rst_placeholder(self):
        from statemachine.state import State
        from statemachine.statemachine import StateChart

        class MyMachine(StateChart):
            """Machine.

            {statechart:rst}
            """

            s1 = State(initial=True)
            s2 = State(final=True)

            go = s1.to(s2)

        assert "+---" in MyMachine.__doc__
        assert "{statechart:rst}" not in MyMachine.__doc__

    def test_mermaid_placeholder(self):
        from statemachine.state import State
        from statemachine.statemachine import StateChart

        class MyMachine(StateChart):
            """{statechart:mermaid}"""

            s1 = State(initial=True)
            s2 = State(final=True)

            go = s1.to(s2)

        assert "stateDiagram-v2" in MyMachine.__doc__

    def test_no_placeholder_unchanged(self):
        from statemachine.state import State
        from statemachine.statemachine import StateChart

        class MyMachine(StateChart):
            """Just a plain docstring."""

            s1 = State(initial=True)
            s2 = State(final=True)

            go = s1.to(s2)

        assert MyMachine.__doc__ == "Just a plain docstring."

    def test_no_docstring(self):
        from statemachine.state import State
        from statemachine.statemachine import StateChart

        class MyMachine(StateChart):
            s1 = State(initial=True)
            s2 = State(final=True)

            go = s1.to(s2)

        assert MyMachine.__doc__ is None

    def test_indentation_preserved(self):
        from statemachine.state import State
        from statemachine.statemachine import StateChart

        class MyMachine(StateChart):
            __doc__ = "Doc.\n\n    Table:\n\n    {statechart:md}\n\n    End.\n"

            s1 = State(initial=True)
            s2 = State(final=True)

            go = s1.to(s2)

        lines = MyMachine.__doc__.split("\n")
        table_lines = [line for line in lines if "|" in line]
        for line in table_lines:
            assert line.startswith("    |")
        assert "End." in MyMachine.__doc__

    def test_multiple_placeholders(self):
        from statemachine.state import State
        from statemachine.statemachine import StateChart

        class MyMachine(StateChart):
            """MD: {statechart:md}

            Mermaid: {statechart:mermaid}
            """

            s1 = State(initial=True)
            s2 = State(final=True)

            go = s1.to(s2)

        assert "| State" in MyMachine.__doc__
        assert "stateDiagram-v2" in MyMachine.__doc__


class TestFormatter:
    """Tests for the Formatter facade (render, register_format, supported_formats)."""

    def test_render_mermaid(self):
        from statemachine.contrib.diagram import formatter

        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = formatter.render(TrafficLightMachine, "mermaid")
        assert "stateDiagram-v2" in result

    def test_render_dot(self):
        from statemachine.contrib.diagram import formatter

        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = formatter.render(TrafficLightMachine, "dot")
        assert result.startswith("digraph TrafficLightMachine {")

    def test_render_svg(self):
        from statemachine.contrib.diagram import formatter

        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = formatter.render(TrafficLightMachine, "svg")
        assert isinstance(result, str)
        assert "<svg" in result
        assert "green" in result

    def test_render_svg_instance(self):
        from statemachine.contrib.diagram import formatter

        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        result = formatter.render(sm, "svg")
        assert "<svg" in result
        # Active state should be highlighted
        assert "turquoise" in result

    def test_format_svg(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = f"{TrafficLightMachine:svg}"
        assert "<svg" in result

    def test_render_md(self):
        from statemachine.contrib.diagram import formatter

        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = formatter.render(TrafficLightMachine, "md")
        assert "| State" in result

    def test_render_markdown_alias(self):
        from statemachine.contrib.diagram import formatter

        from tests.examples.traffic_light_machine import TrafficLightMachine

        assert formatter.render(TrafficLightMachine, "markdown") == formatter.render(
            TrafficLightMachine, "md"
        )

    def test_render_rst(self):
        from statemachine.contrib.diagram import formatter

        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = formatter.render(TrafficLightMachine, "rst")
        assert "+---" in result

    def test_render_empty_repr_instance(self):
        from statemachine.contrib.diagram import formatter

        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        assert formatter.render(sm, "") == repr(sm)

    def test_render_empty_repr_class(self):
        from statemachine.contrib.diagram import formatter

        from tests.examples.traffic_light_machine import TrafficLightMachine

        assert formatter.render(TrafficLightMachine, "") == repr(TrafficLightMachine)

    def test_render_invalid_raises(self):
        from statemachine.contrib.diagram import formatter

        with pytest.raises(ValueError, match="Unsupported format"):
            formatter.render(object(), "invalid")

    def test_supported_formats(self):
        from statemachine.contrib.diagram import formatter

        fmts = formatter.supported_formats()
        assert "dot" in fmts
        assert "svg" in fmts
        assert "mermaid" in fmts
        assert "md" in fmts
        assert "markdown" in fmts
        assert "rst" in fmts

    def test_register_custom_format(self):
        from statemachine.contrib.diagram import formatter

        @formatter.register_format("_test_custom")
        def _render_custom(machine_or_class):
            return "custom output"

        try:
            assert formatter.render(object(), "_test_custom") == "custom output"
        finally:
            formatter._formats.pop("_test_custom", None)

    def test_register_format_with_aliases(self):
        from statemachine.contrib.diagram import formatter

        @formatter.register_format("_test_alias", "_test_alias2")
        def _render_alias_test(machine_or_class):
            return "alias output"

        try:
            assert formatter.render(object(), "_test_alias") == "alias output"
            assert formatter.render(object(), "_test_alias2") == "alias output"
        finally:
            formatter._formats.pop("_test_alias", None)
            formatter._formats.pop("_test_alias2", None)

    def test_error_message_lists_primary_formats(self):
        from statemachine.contrib.diagram import formatter

        with pytest.raises(ValueError, match="'dot'") as exc_info:
            formatter.render(object(), "nonexistent")
        msg = str(exc_info.value)
        # Should list primary names, not aliases
        assert "'mermaid'" in msg
        assert "'md'" in msg
        assert "'rst'" in msg
        # "markdown" is an alias, should not appear in error message
        assert "'markdown'" not in msg


class TestDirectiveMermaidFormat:
    """Tests for the :format: mermaid Sphinx directive option."""

    _QUALNAME = "tests.examples.traffic_light_machine.TrafficLightMachine"

    def _make_directive(self, tmp_path, options=None):
        from statemachine.contrib.diagram.sphinx_ext import StateMachineDiagram

        directive = StateMachineDiagram.__new__(StateMachineDiagram)
        directive.options = options or {}
        directive.lineno = 1
        directive.state_machine = mock.MagicMock()
        directive.state = mock.MagicMock()
        directive.state.document.settings.env.app.outdir = str(tmp_path)
        directive.content_offset = 0
        return directive

    def _run(self, tmp_path, qualname=None, options=None):
        directive = self._make_directive(tmp_path, options=options)
        directive.arguments = [qualname or self._QUALNAME]
        return directive, directive.run()

    def test_mermaid_format_with_sphinxcontrib(self, tmp_path):
        """When sphinxcontrib-mermaid is available, emits a mermaid node."""
        from sphinxcontrib.mermaid import mermaid as MermaidNode  # type: ignore[import-untyped]

        _, result = self._run(tmp_path, options={"format": "mermaid"})
        assert len(result) == 1
        node = result[0]
        assert isinstance(node, MermaidNode)
        assert "stateDiagram-v2" in node["code"]

    def test_mermaid_format_with_caption(self, tmp_path):
        """Mermaid format with caption wraps in figure node."""
        from sphinxcontrib.mermaid import mermaid as MermaidNode  # type: ignore[import-untyped]

        _, result = self._run(tmp_path, options={"format": "mermaid", "caption": "My Diagram"})
        assert len(result) == 1
        node = result[0]
        assert isinstance(node, nodes.figure)
        # Figure should contain a mermaid node and a caption
        mermaid_children = [c for c in node.children if isinstance(c, MermaidNode)]
        assert len(mermaid_children) == 1
        caption_children = [c for c in node.children if isinstance(c, nodes.caption)]
        assert len(caption_children) == 1
        assert caption_children[0].astext() == "My Diagram"

    def test_mermaid_format_with_caption_and_name(self, tmp_path):
        """Mermaid format with caption and :name: calls add_name on the figure."""
        _, result = self._run(
            tmp_path, options={"format": "mermaid", "caption": "My Diagram", "name": "fig-sm"}
        )
        assert len(result) == 1
        assert isinstance(result[0], nodes.figure)

    def test_mermaid_format_with_name_no_caption(self, tmp_path):
        """Mermaid format with :name: but no caption calls add_name on the mermaid node."""
        from sphinxcontrib.mermaid import mermaid as MermaidNode  # type: ignore[import-untyped]

        _, result = self._run(tmp_path, options={"format": "mermaid", "name": "fig-sm"})
        assert len(result) == 1
        assert isinstance(result[0], MermaidNode)

    def test_mermaid_format_fallback_no_sphinxcontrib(self, tmp_path):
        """When sphinxcontrib-mermaid is not available, falls back to code block."""
        import sys

        saved = sys.modules.get("sphinxcontrib.mermaid")
        sys.modules["sphinxcontrib.mermaid"] = None  # type: ignore[assignment]
        try:
            _, result = self._run(tmp_path, options={"format": "mermaid"})
        finally:
            if saved is not None:
                sys.modules["sphinxcontrib.mermaid"] = saved
            else:
                sys.modules.pop("sphinxcontrib.mermaid", None)

        assert len(result) == 1
        node = result[0]
        assert isinstance(node, nodes.literal_block)
        assert "stateDiagram-v2" in node.astext()

    def test_mermaid_render_failure_returns_warning(self, tmp_path):
        """Mermaid generation failure returns a warning node."""
        with mock.patch(
            "statemachine.contrib.diagram.MermaidGraphMachine",
            side_effect=RuntimeError("render failed"),
        ):
            directive, result = self._run(tmp_path, options={"format": "mermaid"})

        assert len(result) == 1
        directive.state_machine.reporter.warning.assert_called_once()
        call_args = directive.state_machine.reporter.warning.call_args
        assert "failed to generate mermaid" in call_args[0][0]


class TestGraphvizErrors:
    """Issue #649: a failing ``dot`` must report what Graphviz wrote to stderr."""

    _QUALNAME = "tests.examples.traffic_light_machine.TrafficLightMachine"
    _MALFORMED_DOT = "digraph { a -> ; }"

    @pytest.fixture()
    def malformed_dot(self):
        with mock.patch("pydot.Dot.to_string", return_value=self._MALFORMED_DOT):
            yield

    def test_run_graphviz_reports_stderr_and_format(self):
        from statemachine.contrib.diagram import GraphvizError
        from statemachine.contrib.diagram.graphviz import run_graphviz

        with pytest.raises(GraphvizError) as excinfo:
            run_graphviz(self._MALFORMED_DOT, "svg")

        message = str(excinfo.value)
        assert "dot -Tsvg" in message
        assert "exit code 1" in message
        assert "syntax error" in message
        assert "near ';'" in message

    def test_run_graphviz_succeeds(self):
        from statemachine.contrib.diagram.graphviz import run_graphviz

        svg = run_graphviz("digraph { a -> b }", "svg")
        assert svg.startswith(b"<?xml")
        png = run_graphviz("digraph { a -> b }", "png")
        assert png.startswith(b"\x89PNG")

    @pytest.mark.usefixtures("malformed_dot")
    def test_format_svg_surfaces_stderr(self):
        from statemachine.contrib.diagram import GraphvizError

        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        with pytest.raises(GraphvizError, match="syntax error"):
            format(sm, "svg")

    @pytest.mark.usefixtures("malformed_dot")
    def test_repr_svg_surfaces_stderr(self):
        from statemachine.contrib.diagram import GraphvizError

        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        with pytest.raises(GraphvizError, match="syntax error"):
            sm._repr_svg_()

    @pytest.mark.usefixtures("malformed_dot")
    def test_write_image_to_file_surfaces_stderr(self, tmp_path):
        from statemachine.contrib.diagram import GraphvizError

        out = tmp_path / "sm.png"
        with pytest.raises(GraphvizError, match=r"(?s)dot -Tpng failed.*syntax error"):
            main([self._QUALNAME, str(out)])

        assert not out.exists()

    @pytest.mark.usefixtures("malformed_dot")
    def test_write_image_to_stdout_surfaces_stderr(self, capsysbinary):
        from statemachine.contrib.diagram import GraphvizError

        with pytest.raises(GraphvizError, match=r"(?s)dot -Tsvg failed.*syntax error"):
            main([self._QUALNAME, "-"])

        assert capsysbinary.readouterr().out == b""

    @pytest.mark.usefixtures("malformed_dot")
    def test_sphinx_warning_surfaces_stderr(self, tmp_path):
        from statemachine.contrib.diagram.sphinx_ext import StateMachineDiagram

        directive = StateMachineDiagram.__new__(StateMachineDiagram)
        directive.options = {}
        directive.lineno = 1
        directive.state_machine = mock.MagicMock()
        directive.state = mock.MagicMock()
        directive.state.document.settings.env.app.outdir = str(tmp_path)
        directive.content_offset = 0
        directive.arguments = [self._QUALNAME]

        result = directive.run()

        assert len(result) == 1
        directive.state_machine.reporter.warning.assert_called_once()
        message = directive.state_machine.reporter.warning.call_args[0][0]
        assert "failed to generate diagram" in message
        assert "dot -Tsvg failed" in message
        assert "syntax error" in message


def test_state_outside_a_region_is_not_drawn_inside_it():
    class SM(StateChart):
        off = State(initial=True)

        class p(State.Parallel):
            class a(State.Compound):
                a1 = State(initial=True)

            class b(State.Compound):
                b1 = State(initial=True)
                b2 = State()
                advance = b1.to(b2)

        enter = off.to(p)
        leave = p.b.b2.to(off)

    layout = DotGraphMachine(SM)().create(format="dot_json")
    objects = json.loads(layout)["objects"]
    names = {obj["_gvid"]: obj["name"] for obj in objects}
    members = {
        obj["name"]: {names[gvid] for gvid in obj.get("nodes", [])}
        for obj in objects
        if obj["name"].startswith("cluster_")
    }

    assert {"b1", "b2"} <= members["cluster_b"]
    assert "off" not in members["cluster_b"]
    assert "off" not in members["cluster_p"]


def test_compound_self_and_descendant_edges_emit_no_graphviz_warning():
    """Issue #753: compound-to-descendant and compound self-transitions produce no dot warnings."""
    import subprocess

    class Ticket(StateChart):
        class open(State.Compound):
            new = State(initial=True)
            escalated = State()
            work = new.to(escalated)

        closed = State(final=True)

        escalate = open.to(open.escalated)
        restart = open.to.itself()
        comment = open.to(None, on="add_comment")
        close = open.to(closed)

        def add_comment(self): ...

    dot_source = format(Ticket, "dot")
    proc = subprocess.run(
        ["dot", "-Tsvg"],
        input=dot_source.encode("utf-8"),
        capture_output=True,
        check=True,
    )
    assert proc.stderr == b""
    assert b"<svg" in proc.stdout
    assert "comment / add_comment" in dot_source
