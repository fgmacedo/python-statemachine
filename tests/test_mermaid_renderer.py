from statemachine.contrib.diagram import MermaidGraphMachine
from statemachine.contrib.diagram.model import ActionType
from statemachine.contrib.diagram.model import DiagramAction
from statemachine.contrib.diagram.model import DiagramGraph
from statemachine.contrib.diagram.model import DiagramState
from statemachine.contrib.diagram.model import DiagramTransition
from statemachine.contrib.diagram.model import StateType
from statemachine.contrib.diagram.renderers.mermaid import MermaidRenderer
from statemachine.contrib.diagram.renderers.mermaid import MermaidRendererConfig

from statemachine import State
from statemachine import StateChart


class TestMermaidRendererSimple:
    """Basic MermaidRenderer tests with simple states."""

    def test_simple_states(self):
        graph = DiagramGraph(
            name="Simple",
            states=[
                DiagramState(id="s1", name="S1", type=StateType.REGULAR, is_initial=True),
                DiagramState(id="s2", name="S2", type=StateType.REGULAR),
            ],
            transitions=[
                DiagramTransition(source="s1", targets=["s2"], event="go"),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "stateDiagram-v2" in result
        assert "direction LR" in result
        assert "[*] --> s1" in result
        assert "s1 --> s2 : go" in result

    def test_initial_and_final(self):
        graph = DiagramGraph(
            name="InitFinal",
            states=[
                DiagramState(id="s1", name="S1", type=StateType.REGULAR, is_initial=True),
                DiagramState(id="s2", name="S2", type=StateType.FINAL),
            ],
            transitions=[
                DiagramTransition(source="s1", targets=["s2"], event="finish"),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "[*] --> s1" in result
        assert "s2 --> [*]" in result

    def test_custom_direction(self):
        config = MermaidRendererConfig(direction="TB")
        graph = DiagramGraph(
            name="TB",
            states=[DiagramState(id="a", name="A", type=StateType.REGULAR, is_initial=True)],
        )
        result = MermaidRenderer(config=config).render(graph)
        assert "direction TB" in result

    def test_state_name_differs_from_id(self):
        graph = DiagramGraph(
            name="Named",
            states=[
                DiagramState(
                    id="my_state", name="My State", type=StateType.REGULAR, is_initial=True
                ),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert 'state "My State" as my_state' in result

    def test_state_name_equals_id_no_declaration(self):
        """When name == id, no explicit state declaration is emitted."""
        graph = DiagramGraph(
            name="NoDecl",
            states=[
                DiagramState(id="s1", name="s1", type=StateType.REGULAR, is_initial=True),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert 'state "s1"' not in result


class TestMermaidRendererTransitions:
    """Transition rendering tests."""

    def test_transition_with_guards(self):
        graph = DiagramGraph(
            name="Guards",
            states=[
                DiagramState(id="s1", name="S1", type=StateType.REGULAR, is_initial=True),
                DiagramState(id="s2", name="S2", type=StateType.REGULAR),
            ],
            transitions=[
                DiagramTransition(source="s1", targets=["s2"], event="go", guards=["is_ready"]),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "s1 --> s2 : go [is_ready]" in result

    def test_eventless_transition(self):
        graph = DiagramGraph(
            name="Eventless",
            states=[
                DiagramState(id="s1", name="S1", type=StateType.REGULAR, is_initial=True),
                DiagramState(id="s2", name="S2", type=StateType.REGULAR),
            ],
            transitions=[
                DiagramTransition(source="s1", targets=["s2"], event=""),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "s1 --> s2\n" in result

    def test_self_transition(self):
        graph = DiagramGraph(
            name="SelfLoop",
            states=[
                DiagramState(id="s1", name="S1", type=StateType.REGULAR, is_initial=True),
            ],
            transitions=[
                DiagramTransition(source="s1", targets=["s1"], event="tick"),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "s1 --> s1 : tick" in result

    def test_targetless_transition(self):
        graph = DiagramGraph(
            name="Targetless",
            states=[
                DiagramState(id="s1", name="S1", type=StateType.REGULAR, is_initial=True),
            ],
            transitions=[
                DiagramTransition(source="s1", targets=[], event="tick"),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "s1 --> s1 : tick" in result

    def test_multi_target_transition(self):
        graph = DiagramGraph(
            name="Multi",
            states=[
                DiagramState(id="s1", name="S1", type=StateType.REGULAR, is_initial=True),
                DiagramState(id="s2", name="S2", type=StateType.REGULAR),
                DiagramState(id="s3", name="S3", type=StateType.REGULAR),
            ],
            transitions=[
                DiagramTransition(source="s1", targets=["s2", "s3"], event="split"),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "s1 --> s2 : split" in result
        assert "s1 --> s3 : split" in result

    def test_internal_transitions_skipped(self):
        graph = DiagramGraph(
            name="Internal",
            states=[
                DiagramState(id="s1", name="S1", type=StateType.REGULAR, is_initial=True),
            ],
            transitions=[
                DiagramTransition(source="s1", targets=["s1"], event="check", is_internal=True),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "s1 --> s1" not in result

    def test_initial_transitions_skipped(self):
        graph = DiagramGraph(
            name="InitTrans",
            states=[
                DiagramState(id="s1", name="S1", type=StateType.REGULAR, is_initial=True),
                DiagramState(id="s2", name="S2", type=StateType.REGULAR),
            ],
            transitions=[
                DiagramTransition(source="s1", targets=["s2"], event="", is_initial=True),
            ],
        )
        result = MermaidRenderer().render(graph)
        # Implicit initial transitions are NOT rendered as edges
        assert "s1 --> s2" not in result


class TestMermaidRendererActiveState:
    """Active state highlighting tests."""

    def test_active_state_class(self):
        graph = DiagramGraph(
            name="Active",
            states=[
                DiagramState(
                    id="s1", name="S1", type=StateType.REGULAR, is_initial=True, is_active=True
                ),
                DiagramState(id="s2", name="S2", type=StateType.REGULAR),
            ],
            transitions=[
                DiagramTransition(source="s1", targets=["s2"], event="go"),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "classDef active" in result
        assert "s1:::active" in result
        assert "s2:::active" not in result

    def test_no_active_state_no_classdef(self):
        graph = DiagramGraph(
            name="NoActive",
            states=[
                DiagramState(id="s1", name="S1", type=StateType.REGULAR, is_initial=True),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "classDef" not in result

    def test_active_fill_config(self):
        config = MermaidRendererConfig(active_fill="#FF0000", active_stroke="#000")
        graph = DiagramGraph(
            name="CustomActive",
            states=[
                DiagramState(
                    id="s1", name="S1", type=StateType.REGULAR, is_initial=True, is_active=True
                ),
            ],
        )
        result = MermaidRenderer(config=config).render(graph)
        assert "fill:#FF0000" in result
        assert "stroke:#000" in result


class TestMermaidRendererCompound:
    """Compound and parallel state tests."""

    def test_compound_state(self):
        class SM(StateChart):
            class parent(State.Compound, name="Parent"):
                child1 = State(initial=True)
                child2 = State(final=True)
                go = child1.to(child2)

            start = State(initial=True)
            end = State(final=True)

            enter = start.to(parent)
            finish = parent.to(end)

        result = MermaidGraphMachine(SM).get_mermaid()
        assert 'state "Parent" as parent {' in result
        assert "[*] --> child1" in result
        assert "child1 --> child2 : Go" in result
        assert "child2 --> [*]" in result
        assert "start --> parent : Enter" in result
        assert "parent --> end : Finish" in result

    def test_compound_no_duplicate_transitions(self):
        """Transitions inside compound states must not also appear at top level."""

        class SM(StateChart):
            class parent(State.Compound, name="Parent"):
                child1 = State(initial=True)
                child2 = State(final=True)
                go = child1.to(child2)

            start = State(initial=True)
            enter = start.to(parent)

        result = MermaidGraphMachine(SM).get_mermaid()
        # "child1 --> child2 : Go" should appear exactly once (inside compound)
        assert result.count("child1 --> child2 : Go") == 1

    def test_parallel_state(self):
        class SM(StateChart):
            class p(State.Parallel, name="Parallel"):
                class r1(State.Compound, name="Region1"):
                    a = State(initial=True)
                    a_done = State(final=True)
                    finish_a = a.to(a_done)

                class r2(State.Compound, name="Region2"):
                    b = State(initial=True)
                    b_done = State(final=True)
                    finish_b = b.to(b_done)

            start = State(initial=True)
            begin = start.to(p)

        result = MermaidGraphMachine(SM).get_mermaid()
        assert 'state "Parallel" as p {' in result
        assert "--" in result  # parallel separator

    def test_parallel_redirects_compound_endpoints(self):
        """Transitions to/from compound states inside parallel regions are redirected
        to the initial child (Mermaid workaround for mermaid-js/mermaid#4052)."""

        class SM(StateChart):
            class p(State.Parallel, name="Parallel"):
                class region1(State.Compound, name="Region1"):
                    idle = State(initial=True)

                    class inner(State.Compound, name="Inner"):
                        working = State(initial=True)

                    start = idle.to(inner)

                class region2(State.Compound, name="Region2"):
                    x = State(initial=True)

            begin = State(initial=True)
            enter = begin.to(p)

        result = MermaidGraphMachine(SM).get_mermaid()
        # Inside parallel: compound endpoint redirected to initial child
        assert "idle --> working : Start" in result
        assert "idle --> inner" not in result

    def test_parallel_region_transitions_to_self_and_children(self):
        """Transitions from a parallel region to itself or its own states are rendered
        inside the region with the region endpoint redirected to its initial child (#752)."""

        class SC(StateChart):
            class p(State.Parallel):
                class r1(State.Compound):
                    a = State(initial=True)
                    b = State()
                    go = a.to(b)

                class r2(State.Compound):
                    x = State(initial=True)

            to_child = p.r1.to(p.r1.b)
            local = p.r1.to(p.r1.b, internal=True)
            again = p.r1.to.itself()
            back = p.r1.b.to(p.r1)

        result = format(SC, "mermaid")
        assert "            a --> b : Go" in result
        assert "            a --> b : To child" in result
        assert "            a --> b : Local" in result
        assert "            a --> a : Again" in result
        assert "            b --> a : Back" in result
        assert "r1 -->" not in result
        assert "--> r1" not in result

    def test_parallel_cross_region_transitions_rendered_at_parent_scope(self):
        """Transitions crossing parallel regions render at the parallel state's
        enclosing scope instead of being dropped or placed inside a ``--`` divider."""

        class SC(StateChart):
            class p(State.Parallel):
                class r1(State.Compound):
                    a = State(initial=True)
                    b = State()
                    go = a.to(b)

                class r2(State.Compound):
                    x = State(initial=True)
                    y = State()
                    step = x.to(y)

            cross_child = p.r1.a.to(p.r2.x)
            cross_region = p.r1.to(p.r2)

        result = format(SC, "mermaid")
        assert "\n    a --> x : Cross child\n" in result
        assert "\n    a --> x : Cross region\n" in result
        assert "r1 -->" not in result
        assert "--> r2" not in result

    def test_parallel_region_with_nested_compound_initial_resolves_transitively(self):
        """A parallel region whose initial child is itself a compound state resolves
        all the way to an atomic descendant to avoid mermaid-js/mermaid#4052."""

        class SC(StateChart):
            class p(State.Parallel):
                class r1(State.Compound):
                    class inner(State.Compound, initial=True):
                        deep1 = State(initial=True)
                        deep2 = State()
                        step = deep1.to(deep2)

                    b = State()

                class r2(State.Compound):
                    x = State(initial=True)

            to_b = p.r1.to(p.r1.b)
            again = p.r1.to.itself()

        result = format(SC, "mermaid")
        assert "            deep1 --> b : To b" in result
        assert "            deep1 --> deep1 : Again" in result
        assert "inner -->" not in result
        assert "r1 -->" not in result

    def test_nested_parallel_endpoint_resolves_to_atomic_descendant(self):
        """A parallel state nested inside a parallel region resolves through its
        first region to an atomic descendant."""

        class SC(StateChart):
            class p1(State.Parallel):
                class r1(State.Compound):
                    class p2(State.Parallel, initial=True):
                        class ra(State.Compound):
                            a1 = State(initial=True)
                            a2 = State()
                            advance = a1.to(a2)

                        class rb(State.Compound):
                            b1 = State(initial=True)

                    done = State(final=True)
                    leave = p2.to(done)

                class r2(State.Compound):
                    x = State(initial=True)

        result = format(SC, "mermaid")
        assert "            a1 --> done : Leave" in result
        assert "p2 -->" not in result
        assert "ra -->" not in result

    def test_parallel_inside_compound_scopes_region_and_cross_region(self):
        """A parallel state inside a compound renders region-local transitions inside
        the region and cross-region transitions in the enclosing compound."""

        class SC(StateChart):
            class outer(State.Compound, initial=True):
                class p(State.Parallel, initial=True):
                    class r1(State.Compound):
                        a = State(initial=True)
                        b = State()
                        go = a.to(b)

                    class r2(State.Compound):
                        x = State(initial=True)

                done = State(final=True)
                finish = p.to(done)

            to_child = outer.p.r1.to(outer.p.r1.b)
            cross = outer.p.r1.a.to(outer.p.r2.x)

        result = format(SC, "mermaid")
        assert "\n                a --> b : To child\n" in result
        assert "\n        a --> x : Cross\n" in result
        assert "\n        p --> done : Finish\n" in result

    def test_parallel_region_guarded_transitions_not_collapsed_after_redirect(self):
        """Distinct guards on the same event survive deduplication when a region
        endpoint redirects to its initial child."""

        class SC(StateChart):
            class p(State.Parallel):
                class r1(State.Compound):
                    a = State(initial=True)
                    b = State()
                    go = a.to(b, cond="is_ready")

                class r2(State.Compound):
                    x = State(initial=True)

            go = p.r1.to(p.r1.b, cond="is_forced")

            def is_ready(self):
                return True

            def is_forced(self):
                return False

        result = format(SC, "mermaid")
        assert "            a --> b : Go [is_ready]" in result
        assert "            a --> b : Go [is_forced]" in result

    def test_compound_outside_parallel_not_redirected(self):
        """Compound states outside parallel regions keep direct transitions."""

        class SM(StateChart):
            class parent(State.Compound, name="Parent"):
                child = State(initial=True)

            start = State(initial=True)
            end = State(final=True)
            enter = start.to(parent)
            leave = parent.to(end)

        result = MermaidGraphMachine(SM).get_mermaid()
        assert "start --> parent : Enter" in result
        assert "parent --> end : Leave" in result

    def test_nested_compound(self):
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

        result = MermaidGraphMachine(SM).get_mermaid()
        assert 'state "Outer" as outer {' in result
        assert 'state "Inner" as inner {' in result


class TestMermaidRendererPseudoStates:
    """Pseudo-state rendering tests."""

    def test_history_shallow(self):
        graph = DiagramGraph(
            name="History",
            states=[
                DiagramState(
                    id="comp",
                    name="Comp",
                    type=StateType.REGULAR,
                    is_initial=True,
                    children=[
                        DiagramState(id="h", name="H", type=StateType.HISTORY_SHALLOW),
                        DiagramState(id="c1", name="C1", type=StateType.REGULAR, is_initial=True),
                    ],
                ),
            ],
            compound_state_ids={"comp"},
        )
        result = MermaidRenderer().render(graph)
        assert 'state "H" as h' in result

    def test_history_deep(self):
        graph = DiagramGraph(
            name="DeepHistory",
            states=[
                DiagramState(
                    id="comp",
                    name="Comp",
                    type=StateType.REGULAR,
                    is_initial=True,
                    children=[
                        DiagramState(id="h", name="H*", type=StateType.HISTORY_DEEP),
                        DiagramState(id="c1", name="C1", type=StateType.REGULAR, is_initial=True),
                    ],
                ),
            ],
            compound_state_ids={"comp"},
        )
        result = MermaidRenderer().render(graph)
        assert 'state "H*" as h' in result

    def test_choice_state(self):
        graph = DiagramGraph(
            name="Choice",
            states=[
                DiagramState(id="ch", name="ch", type=StateType.CHOICE, is_initial=True),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "state ch <<choice>>" in result

    def test_fork_state(self):
        graph = DiagramGraph(
            name="Fork",
            states=[
                DiagramState(id="fk", name="fk", type=StateType.FORK, is_initial=True),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "state fk <<fork>>" in result

    def test_join_state(self):
        graph = DiagramGraph(
            name="Join",
            states=[
                DiagramState(id="jn", name="jn", type=StateType.JOIN, is_initial=True),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "state jn <<join>>" in result


class TestMermaidRendererActions:
    """State action rendering tests."""

    def test_entry_exit_actions(self):
        graph = DiagramGraph(
            name="Actions",
            states=[
                DiagramState(
                    id="s1",
                    name="S1",
                    type=StateType.REGULAR,
                    is_initial=True,
                    actions=[
                        DiagramAction(type=ActionType.ENTRY, body="setup"),
                        DiagramAction(type=ActionType.EXIT, body="cleanup"),
                    ],
                ),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "s1 : entry / setup" in result
        assert "s1 : exit / cleanup" in result

    def test_internal_action(self):
        graph = DiagramGraph(
            name="InternalAction",
            states=[
                DiagramState(
                    id="s1",
                    name="S1",
                    type=StateType.REGULAR,
                    is_initial=True,
                    actions=[
                        DiagramAction(type=ActionType.INTERNAL, body="tick / handle"),
                    ],
                ),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "s1 : tick / handle" in result

    def test_empty_internal_action_skipped(self):
        graph = DiagramGraph(
            name="EmptyInternal",
            states=[
                DiagramState(
                    id="s1",
                    name="S1",
                    type=StateType.REGULAR,
                    is_initial=True,
                    actions=[
                        DiagramAction(type=ActionType.INTERNAL, body=""),
                    ],
                ),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "s1 : " not in result


class TestMermaidGraphMachine:
    """Tests for the MermaidGraphMachine facade."""

    def test_facade_returns_string(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = MermaidGraphMachine(TrafficLightMachine).get_mermaid()
        assert isinstance(result, str)
        assert "stateDiagram-v2" in result

    def test_facade_callable(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        facade = MermaidGraphMachine(TrafficLightMachine)
        assert facade() == facade.get_mermaid()

    def test_facade_with_instance(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        result = MermaidGraphMachine(sm).get_mermaid()
        assert "green:::active" in result

    def test_facade_custom_config(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        class Custom(MermaidGraphMachine):
            direction = "TB"
            active_fill = "#FF0000"

        sm = TrafficLightMachine()
        result = Custom(sm).get_mermaid()
        assert "direction TB" in result
        assert "fill:#FF0000" in result


class TestMermaidRendererEdgeCases:
    """Edge case tests for coverage."""

    def test_compound_state_name_equals_id(self):
        """Compound state where name == id uses unquoted declaration."""
        graph = DiagramGraph(
            name="NameId",
            states=[
                DiagramState(
                    id="comp",
                    name="comp",
                    type=StateType.REGULAR,
                    is_initial=True,
                    children=[
                        DiagramState(id="c1", name="C1", type=StateType.REGULAR, is_initial=True),
                    ],
                ),
            ],
            compound_state_ids={"comp"},
        )
        result = MermaidRenderer().render(graph)
        assert "state comp {" in result
        assert '"comp"' not in result

    def test_active_compound_state(self):
        """Compound state that is active gets classDef."""
        graph = DiagramGraph(
            name="ActiveComp",
            states=[
                DiagramState(
                    id="comp",
                    name="Comp",
                    type=StateType.REGULAR,
                    is_initial=True,
                    is_active=True,
                    children=[
                        DiagramState(id="c1", name="C1", type=StateType.REGULAR, is_initial=True),
                    ],
                ),
            ],
            compound_state_ids={"comp"},
        )
        result = MermaidRenderer().render(graph)
        assert "comp:::active" in result

    def test_cross_scope_transition_rendered_at_parent(self):
        """Transition crossing compound boundaries is rendered at the parent scope."""
        graph = DiagramGraph(
            name="CrossScope",
            states=[
                DiagramState(
                    id="comp",
                    name="Comp",
                    type=StateType.REGULAR,
                    is_initial=True,
                    children=[
                        DiagramState(id="c1", name="C1", type=StateType.REGULAR, is_initial=True),
                    ],
                ),
                DiagramState(id="outside", name="Outside", type=StateType.REGULAR),
            ],
            transitions=[
                DiagramTransition(source="c1", targets=["outside"], event="leave"),
            ],
            compound_state_ids={"comp"},
        )
        result = MermaidRenderer().render(graph)
        # c1 is inside comp, outside is at top level — the transition
        # crosses the compound boundary and is rendered at the top scope.
        assert "c1 --> outside : leave" in result
        # It should NOT appear inside the compound block
        lines = result.split("\n")
        for line in lines:
            if "c1 --> outside" in line:
                # Should be at indent level 1 (top scope), not deeper
                assert line.startswith("    c1"), f"Expected top-level indent, got: {line!r}"

    def test_cross_scope_to_history_state(self):
        """Transition from outside a compound to a history state inside it is rendered."""
        graph = DiagramGraph(
            name="HistoryCross",
            states=[
                DiagramState(
                    id="process",
                    name="Process",
                    type=StateType.REGULAR,
                    children=[
                        DiagramState(
                            id="step1", name="Step1", type=StateType.REGULAR, is_initial=True
                        ),
                        DiagramState(id="step2", name="Step2", type=StateType.REGULAR),
                        DiagramState(id="h", name="H", type=StateType.HISTORY_SHALLOW),
                    ],
                ),
                DiagramState(id="paused", name="Paused", type=StateType.REGULAR, is_initial=True),
            ],
            transitions=[
                DiagramTransition(source="step1", targets=["step2"], event="advance"),
                DiagramTransition(source="process", targets=["paused"], event="pause"),
                DiagramTransition(source="paused", targets=["h"], event="resume"),
                DiagramTransition(source="paused", targets=["process"], event="begin"),
            ],
            compound_state_ids={"process"},
        )
        result = MermaidRenderer().render(graph)
        # The resume transition crosses the compound boundary
        assert "paused --> h : resume" in result
        # advance stays inside the compound
        assert "step1 --> step2 : advance" in result
        # pause and begin are at top level (both endpoints are top-level)
        assert "process --> paused : pause" in result
        assert "paused --> process : begin" in result

    def test_no_initial_state(self):
        """Graph with no initial state omits [*] arrow."""
        graph = DiagramGraph(
            name="NoInitial",
            states=[
                DiagramState(id="s1", name="S1", type=StateType.REGULAR),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert "[*]" not in result

    def test_duplicate_transition_rendered_once(self):
        """Duplicate transitions in the IR are rendered only once."""
        graph = DiagramGraph(
            name="Dedup",
            states=[
                DiagramState(id="s1", name="S1", type=StateType.REGULAR, is_initial=True),
                DiagramState(id="s2", name="S2", type=StateType.REGULAR),
            ],
            transitions=[
                DiagramTransition(source="s1", targets=["s2"], event="go"),
                DiagramTransition(source="s1", targets=["s2"], event="go"),
            ],
        )
        result = MermaidRenderer().render(graph)
        assert result.count("s1 --> s2 : go") == 1

    def test_compound_no_initial_child(self):
        """Compound state with no initial child omits internal [*] arrow."""
        graph = DiagramGraph(
            name="NoInitChild",
            states=[
                DiagramState(
                    id="comp",
                    name="Comp",
                    type=StateType.REGULAR,
                    is_initial=True,
                    children=[
                        DiagramState(id="c1", name="C1", type=StateType.REGULAR),
                    ],
                ),
            ],
            compound_state_ids={"comp"},
        )
        result = MermaidRenderer().render(graph)
        # No [*] --> c1 inside the compound
        lines = result.strip().split("\n")
        inner_initial = [ln for ln in lines if "[*] --> c1" in ln]
        assert len(inner_initial) == 0


class TestMermaidRendererIntegration:
    """Integration tests with real state machines."""

    def test_traffic_light(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        result = MermaidGraphMachine(TrafficLightMachine).get_mermaid()
        assert "green --> yellow : Cycle" in result
        assert "yellow --> red : Cycle" in result
        assert "red --> green : Cycle" in result

    def test_traffic_light_with_events(self):
        from tests.examples.traffic_light_machine import TrafficLightMachine

        sm = TrafficLightMachine()
        sm.send("cycle")
        result = MermaidGraphMachine(sm).get_mermaid()
        assert "yellow:::active" in result
