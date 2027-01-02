import pytest
from statemachine.contrib.diagram import MermaidGraphMachine
from statemachine.contrib.diagram.model import ActionType
from statemachine.contrib.diagram.model import DiagramAction
from statemachine.contrib.diagram.model import DiagramGraph
from statemachine.contrib.diagram.model import DiagramState
from statemachine.contrib.diagram.model import DiagramTransition
from statemachine.contrib.diagram.model import StateType
from statemachine.contrib.diagram.renderers.mermaid import MermaidRenderer
from statemachine.contrib.diagram.renderers.mermaid import MermaidRendererConfig
from statemachine.io import create_machine_class_from_definition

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
        assert "class s1 active" in result
        assert "class s2 active" not in result

    def test_ids_are_limited_to_what_the_class_statement_accepts(self):
        graph = DiagramGraph(
            name="Dotted",
            states=[
                DiagramState(
                    id="p.a",
                    name="P.a",
                    type=StateType.REGULAR,
                    is_initial=True,
                    is_active=True,
                    children=[
                        DiagramState(
                            id="p.a.idle",
                            name="Idle",
                            type=StateType.REGULAR,
                            is_initial=True,
                            is_active=True,
                        ),
                        DiagramState(id="fim_é", name="fim_é", type=StateType.REGULAR),
                    ],
                ),
            ],
            transitions=[DiagramTransition(source="p.a.idle", targets=["fim_é"], event="go")],
            compound_state_ids={"p.a"},
        )

        assert MermaidRenderer().render(graph).splitlines() == [
            "stateDiagram-v2",
            "    direction LR",
            '    state "P.a" as p_a {',
            '        state "Idle" as p_a_idle',
            '        state "fim_é" as fim_ue9',
            "        [*] --> p_a_idle",
            "        p_a_idle --> fim_ue9 : go",
            "    }",
            "    [*] --> p_a",
            "",
            "    classDef active fill:#40E0D0,stroke:#333",
            "    class p_a_idle active",
            "    class p_a active",
        ]
        assert graph.states[0].id == "p.a"

    @pytest.mark.parametrize("separator", [".", "_"])
    def test_ids_stay_distinct_from_the_start_and_end_nodes_of_mermaid(self, separator):
        start, end = f"job{separator}start", f"job{separator}end"
        machine = create_machine_class_from_definition(
            "Jobs",
            states={
                "job": {
                    "initial": True,
                    "states": {
                        start: {"initial": True, "on": {"run": [{"target": end}]}},
                        end: {"final": True},
                    },
                    "on": {"stop": [{"target": "root_end"}]},
                },
                "root_end": {"final": True},
            },
        )

        lines = [line.strip() for line in format(machine, "mermaid").splitlines()]

        assert "[*] --> job_start_" in lines
        assert "job_start_ --> job_end_ : Run" in lines
        assert "job_end_ --> [*]" in lines
        assert "job --> root_end_ : Stop" in lines

    def test_ids_that_only_look_like_start_and_end_nodes_are_kept(self):
        graph = DiagramGraph(
            name="FrontEnd",
            states=[DiagramState(id="front_end", name="Front end", type=StateType.REGULAR)],
        )

        assert 'state "Front end" as front_end\n' in MermaidRenderer().render(graph)

    def test_compound_with_a_limited_id_inside_a_region_is_redirected(self):
        class Regions(StateChart):
            class p(State.Parallel, initial=True):
                class a(State.Compound):
                    idle = State(value=1, initial=True)

                    class work(State.Compound, value=2):
                        x = State(value=3, initial=True)

                    begin = idle.to(work)

                class b(State.Compound):
                    class work(State.Compound, value=4, initial=True):
                        x = State(value=5, initial=True)

        lines = [line.strip() for line in format(Regions, "mermaid").splitlines()]

        assert "idle --> p_a_work_x : Begin" in lines

    def test_references_to_unknown_states_are_kept(self):
        graph = DiagramGraph(
            name="Unknown",
            states=[DiagramState(id="a", name="A", type=StateType.REGULAR)],
            transitions=[
                DiagramTransition(source="a", targets=["ghost"], event="go"),
                DiagramTransition(source="ghost", targets=["a"], event="back"),
            ],
        )

        assert MermaidRenderer().render(graph) == (
            'stateDiagram-v2\n    direction LR\n    state "A" as a\n'
        )

    def test_limited_ids_stay_distinct(self):
        graph = DiagramGraph(
            name="Clash",
            states=[
                DiagramState(id="a.b", name="1", type=StateType.REGULAR, is_active=True),
                DiagramState(id="a-b", name="2", type=StateType.REGULAR),
                DiagramState(id="a_b", name="3", type=StateType.REGULAR),
            ],
        )

        result = MermaidRenderer().render(graph)

        assert 'state "1" as a_b_\n' in result
        assert 'state "2" as a_b__\n' in result
        assert 'state "3" as a_b\n' in result
        assert "class a_b_ active" in result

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
        assert "class green active" in result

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

    def test_double_quotes_in_an_atomic_state_name_are_escaped(self):
        class Doc(StateChart):
            waiting = State('Waiting for "ok"', initial=True)
            done = State(final=True)
            approve = waiting.to(done)

        assert MermaidGraphMachine(Doc).get_mermaid().splitlines() == [
            "stateDiagram-v2",
            "    direction LR",
            '    state "Waiting for #quot;ok#quot;" as waiting',
            '    state "Done" as done',
            "    [*] --> waiting",
            "    done --> [*]",
            "    waiting --> done : Approve",
        ]

    def test_double_quotes_in_a_compound_state_name_are_escaped(self):
        class Doc(StateChart):
            class review(State.Compound, name='In "review"', initial=True):
                reading = State(initial=True)

        result = MermaidGraphMachine(Doc).get_mermaid()
        assert '    state "In #quot;review#quot;" as review {' in result.splitlines()
        assert '"review"' not in result

    def test_double_quotes_in_a_parallel_state_name_are_escaped(self):
        class Doc(StateChart):
            class both(State.Parallel, name='Both "sides"', initial=True):
                class left(State.Compound, name='The "left" side'):
                    a = State(initial=True)

                class right(State.Compound):
                    b = State(initial=True)

        lines = MermaidGraphMachine(Doc).get_mermaid().splitlines()
        assert '    state "Both #quot;sides#quot;" as both {' in lines
        assert '        state "The #quot;left#quot; side" as left {' in lines

    def test_double_quotes_in_an_id_equal_to_the_name_are_escaped(self):
        graph = DiagramGraph(
            name="QuotedId",
            states=[
                DiagramState(id='say "hi"', name='say "hi"', type=StateType.REGULAR),
            ],
        )

        assert MermaidRenderer().render(graph).splitlines() == [
            "stateDiagram-v2",
            "    direction LR",
            '    state "say #quot;hi#quot;" as say__hi_',
        ]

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
        assert "class comp active" in result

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
        assert "class yellow active" in result

    def test_compound_targetless_action_and_self_transitions(self):
        """Issue #753: targetless compound transition is shown as an action, not a self-edge."""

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

        result = format(Ticket, "mermaid")
        assert "note right of open\n        comment / add_comment\n    end note" in result
        assert "open --> open : Restart" in result
        assert "open --> open : Comment" not in result
        assert "open --> escalated : Escalate" in result
        assert "open --> closed : Close" in result

    def test_multiple_compound_self_transitions_merged(self):
        """Issue #753: multiple self-transitions on a compound state are merged onto one edge."""

        class MultiSelf(StateChart):
            class open(State.Compound, initial=True):
                new = State(initial=True)

            closed = State(final=True)

            restart = open.to.itself()
            retry = open.to.itself()
            close = open.to(closed)

        result = format(MultiSelf, "mermaid")
        assert "open --> open : Restart, Retry" in result
        assert result.count("open --> open") == 1

    def test_eventless_compound_self_transition(self):
        """An unlabeled compound self-transition emits an arrow without a trailing colon."""
        graph = DiagramGraph(
            name="UnlabeledCompoundSelf",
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
            ],
            transitions=[
                DiagramTransition(source="comp", targets=["comp"], event=""),
            ],
            compound_state_ids={"comp"},
        )
        result = MermaidRenderer().render(graph)
        assert "    comp --> comp\n" in result
