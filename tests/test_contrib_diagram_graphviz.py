"""Issue #649: ``run_graphviz`` errors that need no Graphviz installed."""

import errno
import subprocess
import sys

import pytest
from statemachine.contrib.diagram import main


class TestGraphvizWithoutDot:
    _QUALNAME = "tests.examples.traffic_light_machine.TrafficLightMachine"

    def test_run_graphviz_without_stderr_output(self, monkeypatch):
        from statemachine.contrib.diagram import GraphvizError
        from statemachine.contrib.diagram.graphviz import run_graphviz

        monkeypatch.setattr(
            "subprocess.run",
            lambda *args, **kwargs: subprocess.CompletedProcess(args, 3, b"", b""),
        )

        with pytest.raises(GraphvizError, match=r"dot -Tpng failed with exit code 3\.$"):
            run_graphviz("digraph {}", "png")

    def test_run_graphviz_terminated_by_signal(self, monkeypatch):
        from statemachine.contrib.diagram import GraphvizError
        from statemachine.contrib.diagram.graphviz import run_graphviz

        monkeypatch.setattr(
            "subprocess.run",
            lambda *args, **kwargs: subprocess.CompletedProcess(args, -9, b"", b"killed"),
        )

        with pytest.raises(GraphvizError, match=r"dot -Tsvg was terminated by signal 9\.\nkilled"):
            run_graphviz("digraph {}", "svg")

    def test_run_graphviz_without_dot_in_path(self, monkeypatch, tmp_path):
        from statemachine.contrib.diagram import GraphvizError
        from statemachine.contrib.diagram.graphviz import run_graphviz

        monkeypatch.setenv("PATH", str(tmp_path))

        with pytest.raises(GraphvizError, match="'dot' not found in PATH") as excinfo:
            run_graphviz("digraph {}", "svg")

        assert "graphviz.org/download" in str(excinfo.value)
        assert isinstance(excinfo.value.__cause__, FileNotFoundError)

    def test_missing_dot_is_still_a_file_not_found_error(self, monkeypatch, tmp_path):
        from statemachine.contrib.diagram import GraphvizError
        from statemachine.contrib.diagram import GraphvizNotFoundError
        from statemachine.contrib.diagram.graphviz import run_graphviz

        monkeypatch.setenv("PATH", str(tmp_path))

        with pytest.raises(FileNotFoundError) as excinfo:
            run_graphviz("digraph {}", "svg")

        error = excinfo.value
        assert isinstance(error, GraphvizNotFoundError)
        assert isinstance(error, GraphvizError)
        assert error.errno == errno.ENOENT
        assert str(error) == (
            "'dot' not found in PATH. Install Graphviz from https://graphviz.org/download/ "
            "to generate diagrams."
        )

    def test_missing_dot_from_format_svg_is_a_file_not_found_error(self, monkeypatch, tmp_path):
        from statemachine.contrib.diagram import GraphvizNotFoundError

        from tests.examples.traffic_light_machine import TrafficLightMachine

        monkeypatch.setenv("PATH", str(tmp_path))

        with pytest.raises(FileNotFoundError) as excinfo:
            format(TrafficLightMachine(), "svg")

        assert isinstance(excinfo.value, GraphvizNotFoundError)

    @pytest.mark.skipif(sys.platform == "win32", reason="file mode bits are POSIX only")
    def test_run_graphviz_with_dot_that_cannot_run(self, monkeypatch, tmp_path):
        from statemachine.contrib.diagram import GraphvizError
        from statemachine.contrib.diagram.graphviz import run_graphviz

        (tmp_path / "dot").write_text("")
        monkeypatch.setenv("PATH", str(tmp_path))

        with pytest.raises(
            GraphvizError, match="'dot' could not be run: .*Permission denied"
        ) as excinfo:
            run_graphviz("digraph {}", "svg")

        assert not isinstance(excinfo.value, FileNotFoundError)

    def test_graphviz_error_is_a_statemachine_error(self):
        from statemachine.contrib.diagram import GraphvizError
        from statemachine.exceptions import StateMachineError

        assert issubclass(GraphvizError, StateMachineError)

    def test_graphviz_error_for_a_failing_dot_is_not_a_file_not_found_error(self, monkeypatch):
        from statemachine.contrib.diagram import GraphvizError
        from statemachine.contrib.diagram.graphviz import run_graphviz

        monkeypatch.setattr(
            "subprocess.run",
            lambda *args, **kwargs: subprocess.CompletedProcess(args, 1, b"", b"boom"),
        )

        with pytest.raises(GraphvizError) as excinfo:
            run_graphviz("digraph {}", "svg")

        assert not isinstance(excinfo.value, OSError)

    def test_write_image_raw_writes_dot_source_without_running_dot(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PATH", str(tmp_path))
        out = tmp_path / "sm.raw"

        main([self._QUALNAME, str(out)])

        assert out.read_text(encoding="utf-8").startswith("digraph TrafficLightMachine {")


class TestCompoundSelfAndDescendantDotEdges:
    """Issue #753: DOT output for compound self/descendant edges and targetless transitions."""

    def test_targetless_compound_transition_extracted_as_internal_action(self):
        from statemachine.contrib.diagram.extract import extract
        from statemachine.contrib.diagram.model import ActionType

        from statemachine import State
        from statemachine import StateChart

        class Ticket(StateChart):
            class open(State.Compound):
                new = State(initial=True)
                escalated = State()
                work = new.to(escalated)

            closed = State(final=True)

            escalate = open.to(open.escalated)
            restart = open.to.itself()
            comment = open.to(None, on="add_comment")
            noop = open.to(None)
            close = open.to(closed)

            def add_comment(self): ...

        graph = extract(Ticket)
        open_state = next(s for s in graph.states if s.id == "open")
        internal_actions = [a.body for a in open_state.actions if a.type == ActionType.INTERNAL]
        assert internal_actions == ["comment / add_comment"]

        by_event = {t.event.lower(): t for t in graph.transitions if t.event}
        assert by_event["comment"].is_internal is True
        assert by_event["noop"].is_internal is True
        assert by_event["restart"].is_internal is False
        assert by_event["escalate"].is_internal is False

    def test_dot_routes_compound_to_descendant_and_self_via_external_waypoints(self):
        from statemachine import State
        from statemachine import StateChart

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
        # Targetless transition appears as an action inside cluster_open, not as an edge
        assert "comment / add_comment" in dot_source
        assert ">Comment<" not in dot_source

        # Compound-to-descendant and compound-to-self edges route through external waypoints
        assert "__edge_open_0" in dot_source
        assert "__edge_open_1" in dot_source
        assert (
            'open_anchor_out -> __edge_open_0 [arrowhead=none, minlen=1, ltail="cluster_open"]'
            in dot_source
        )
        assert "__edge_open_0 -> escalated" in dot_source
        assert (
            'open_anchor_out -> __edge_open_1 [arrowhead=none, minlen=1, ltail="cluster_open"]'
            in dot_source
        )
        assert "__edge_open_1 -> open_anchor_in" in dot_source
        assert 'lhead="cluster_open"' in dot_source

        # No edge directly connects an open anchor to a node inside cluster_open with ltail
        assert "open_anchor_out -> escalated" not in dot_source
        assert "open_anchor_out -> open_anchor_in" not in dot_source

    def test_dot_nested_compound_waypoint_stays_in_parent_cluster(self):
        from statemachine import State
        from statemachine import StateChart

        class Nested(StateChart):
            class outer(State.Compound, initial=True):
                class inner(State.Compound, initial=True):
                    a = State(initial=True)
                    b = State()
                    step = a.to(b)

                jump = inner.to(inner.b)

        dot_source = format(Nested, "dot")
        assert "__edge_inner_0" in dot_source
        assert (
            'inner_anchor -> __edge_inner_0 [arrowhead=none, minlen=1, ltail="cluster_inner"]'
            in dot_source
        )
        assert "__edge_inner_0 -> b" in dot_source
        # Waypoint must be declared inside cluster_outer, before its closing brace
        outer_start = dot_source.index("subgraph cluster_outer")
        waypoint_pos = dot_source.index("__edge_inner_0 [")
        assert waypoint_pos > outer_start
