"""State ids and values as keys, and child states named like an attribute of ``State``."""

from inspect import getattr_static

import pytest
from statemachine.exceptions import InvalidDefinition
from statemachine.exceptions import NameClashWarning
from statemachine.io import create_machine_class_from_definition
from statemachine.states import States

from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart


class TestRepeatedKeys:
    def test_same_child_id_in_two_compounds(self):
        with pytest.raises(InvalidDefinition) as exc_info:

            class Trip(StateChart):
                class left(State.Compound):
                    idle = State(initial=True)

                class right(State.Compound):
                    idle = State(initial=True)

                swap = left.to(right)

        assert str(exc_info.value) == (
            "The value 'idle' identifies two states: 'idle' in 'left' and 'idle' in 'right'. "
            "Give each state its own id or its own value."
        )

    def test_child_named_like_a_top_level_state(self):
        with pytest.raises(InvalidDefinition, match="'left' in 'Trip' and 'left' in 'left'"):

            class Trip(StateChart):
                class left(State.Compound):
                    left = State(initial=True)

    def test_same_value(self):
        with pytest.raises(InvalidDefinition, match="The value 1 .* 'a' in 'Trip' and 'b' in"):

            class Trip(StateChart):
                a = State(initial=True, value=1)
                b = State(value=1, final=True)
                go = a.to(b)

    def test_collection_and_attribute_with_one_id(self):
        with pytest.raises(InvalidDefinition, match="'a' in 'Trip' and 'a' in 'Trip'"):

            class Trip(StateChart):
                _ = States({"a": State(initial=True), "z": State(final=True)})
                a = State()
                go = _.a.to(_.z) | a.to(_.z)

    def test_same_history_id(self):
        with pytest.raises(InvalidDefinition) as exc_info:

            class Trip(StateChart):
                class left(State.Compound):
                    a = State(initial=True)
                    last = HistoryState()

                class right(State.Compound):
                    b = State(initial=True)
                    last = HistoryState(value="other")

                swap = left.to(right)

        assert str(exc_info.value) == (
            "The history state 'last' is declared in both 'left' and 'right'. "
            "Give each one its own id."
        )

    @pytest.mark.timeout(5)
    async def test_same_id_with_distinct_values(self, sm_runner):
        class Trip(StateChart):
            class left(State.Compound):
                idle = State(initial=True, value="left.idle")

            class right(State.Compound):
                idle = State(initial=True, value="right.idle")

            swap = left.to(right)

        sm = await sm_runner.start(Trip)
        assert set(sm.configuration_values) == {"left", "left.idle"}
        await sm_runner.send(sm, "swap")
        assert set(sm.configuration_values) == {"right", "right.idle"}

    async def test_same_id_in_parallel_regions(self, sm_runner):
        class Trip(StateChart):
            class p(State.Parallel):
                class left(State.Compound):
                    idle = State(initial=True, value="left.idle")
                    busy = State(value="left.busy")
                    go = idle.to(busy)

                class right(State.Compound):
                    idle = State(initial=True, value="right.idle")
                    busy = State(value="right.busy")
                    extra = State()
                    work = idle.to(busy)
                    rest = busy.to(extra)

        sm = await sm_runner.start(Trip)
        assert set(sm.configuration_values) == {"p", "left", "left.idle", "right", "right.idle"}
        await sm_runner.send(sm, "work")
        assert set(sm.configuration_values) == {"p", "left", "left.idle", "right", "right.busy"}
        await sm_runner.send(sm, "rest")
        assert set(sm.configuration_values) == {"p", "left", "left.idle", "right", "extra"}

    def test_children_without_ids_and_values(self):
        children = [State("P", initial=True), State("Q")]
        with pytest.raises(InvalidDefinition, match="two states: 'P' in 'a' and 'Q' in 'a'"):

            class Trip(StateChart):
                a = State(initial=True, states=children)

    @pytest.mark.filterwarnings("error")
    def test_children_without_ids(self):
        class Trip(StateChart):
            a = State(
                initial=True,
                parallel=True,
                states=[State("P", value="p"), State("Q", value="q")],
            )
            z = State(final=True)
            go = a.to(z)

        assert set(Trip().configuration_values) == {"a", "p", "q"}

    def test_subclass_declares_inherited_states_again(self):
        class Base(StateChart):
            a = State(initial=True)
            z = State(final=True)
            go = a.to(z)

        class Child(Base):
            a = State(initial=True)
            z = State(final=True)
            go = a.to(z)

        sm = Child()
        sm.send("go")
        assert Child.z is not Base.z
        assert list(sm.configuration_values) == ["z"]

    def test_redeclared_state_with_a_transition_to_the_inherited_one(self):
        class Base(StateChart):
            a = State(initial=True)
            b = State()
            go = a.to(b)
            back = b.to(a)

        class Child(Base):
            b = State()
            a = State(initial=True)
            go = a.to(Base.b)
            back = b.to(Base.a)

        sm = Child()
        sm.send("go")
        assert list(sm.configuration_values) == ["b"]
        sm.send("back")
        assert list(sm.configuration_values) == ["a"]


class TestUnregisteredTarget:
    def test_transition_from_an_inherited_state(self):
        class Base(StateChart):
            validate_trap_states = False
            a = State(initial=True)

        with pytest.raises(InvalidDefinition, match="not a state of 'Child'"):

            class Child(Base):
                kill = Base.a.to(State("X"))

    def test_target_that_is_not_a_state(self):
        with pytest.raises(InvalidDefinition, match="not a state of 'Trip'"):

            class Trip(StateChart):
                home = State("Home", initial=True)
                go = home.to(home.name)

    def test_state_without_a_name(self):
        with pytest.raises(InvalidDefinition) as exc_info:

            class Trip(StateChart):
                home = State(initial=True)
                leave = home.to(State("Road"))

        assert str(exc_info.value) == (
            "The target of the transition leave from Home to Road is not a state of 'Trip'. "
            "Assign it to a name in the class body."
        )

    def test_from_a_nested_state(self):
        with pytest.raises(InvalidDefinition, match="transition leave from Home to Road"):

            class Trip(StateChart):
                class shire(State.Compound):
                    home = State(initial=True)
                    leave = home.to(State("Road"))

    def test_history_state_is_a_target(self):
        class Trip(StateChart):
            class shire(State.Compound):
                home = State(initial=True)
                last = HistoryState()

            road = State()
            leave = shire.to(road)
            back = road.to(shire.last)

        assert "back" in [event.id for event in Trip.events]

    async def test_compound_shared_by_two_statecharts(self, sm_runner):
        class P(State.Compound):
            idle = State(initial=True)

        class D(StateChart):
            p = P
            q = State(final=True)
            leave = P.to(q)

        class C(StateChart):
            p = P
            r = State(final=True)
            finish = P.to(r)

        sm = await sm_runner.start(C)
        await sm_runner.send(sm, "finish")
        assert sm.configuration_values == {"r"}

        sm = await sm_runner.start(D)
        await sm_runner.send(sm, "leave")
        assert sm.configuration_values == {"q"}

    async def test_target_with_the_value_of_a_state_of_the_statechart(self, sm_runner):
        class C(StateChart):
            a = State(initial=True)
            z = State(final=True)
            go = a.to(z)
            again = a.to(State("Other", value="z", final=True))

        sm = await sm_runner.start(C)
        await sm_runner.send(sm, "again")
        assert set(sm.configuration_values) == {"z"}

    def test_history_state_of_another_statechart(self):
        class P(State.Compound):
            idle = State(initial=True)

        class D(StateChart):
            p = P

            class other(State.Compound):
                home = State(initial=True)
                last = HistoryState()

            leave = P.to(other.last)
            back = other.to(P)

        class C(StateChart):
            p = P
            r = State(final=True)
            finish = P.to(r)

        assert [state.id for state in C.states] == ["p", "r"]

    def test_shared_compound_does_not_hide_a_target_that_no_statechart_has(self):
        class P(State.Compound):
            idle = State(initial=True)

        P.to(State("Nowhere"), event="lost")
        with pytest.raises(InvalidDefinition, match="to Nowhere is not a state of 'C'"):

            class C(StateChart):
                p = P

    def test_sibling_subclass_adds_transitions_to_a_shared_state(self):
        class Base(StateChart):
            a = State(initial=True)
            z = State(final=True)
            go = a.to(z)

        class First(Base):
            b = State()
            detour = Base.a.to(b)
            back = b.to(Base.z)

        class Second(Base):
            pass

        assert [state.id for state in Second.states] == ["a", "z"]
        assert [state.id for state in First.states] == ["a", "z", "b"]


STATE_ATTRIBUTES = [
    "name",
    "states",
    "value",
    "transitions",
    "parent",
    "enter",
    "exit",
    "to",
    "from_",
    "initial",
    "final",
    "parallel",
    "id",
    "history",
    "invoke",
    "is_active",
    "is_atomic",
    "document_order",
]


@pytest.mark.timeout(5)
@pytest.mark.filterwarnings("error::statemachine.exceptions.NameClashWarning")
class TestChildWithoutShortcutForAnotherReason:
    def test_children_named_before_their_compound_takes_them(self):
        class Trip(StateChart):
            x = State(initial=True)
            y = State(final=True)
            go = x.to(y)
            p = State(states=[x, y], initial=True)

        assert Trip.states["x"].parent is Trip.p

    def test_child_with_a_second_name(self):
        class Trip(StateChart):
            class shire(State.Compound):
                bag_end = State(initial=True)

            home = shire.bag_end

        assert Trip.shire.bag_end is Trip.home


class TestChildNamedLikeAStateAttribute:
    @pytest.mark.filterwarnings("ignore::statemachine.exceptions.NameClashWarning")
    @pytest.mark.parametrize("child_id", STATE_ATTRIBUTES)
    async def test_works_by_id_without_a_shortcut(self, sm_runner, child_id):
        with pytest.warns(
            NameClashWarning, match=f"'shire' gets no '{child_id}' shortcut"
        ) as record:

            class Trip(StateChart):
                class shire(State.Compound):
                    locals()[child_id] = State(initial=True)
                    other = State()
                    step = locals()[child_id].to(other)

        assert record[0].filename == __file__
        assert not isinstance(getattr_static(Trip.shire, child_id, None), State)
        sm = await sm_runner.start(Trip)
        assert set(sm.configuration_values) == {"shire", child_id}
        await sm_runner.send(sm, "step")
        assert set(sm.configuration_values) == {"shire", "other"}

    def test_message(self):
        with pytest.warns(NameClashWarning) as record:

            class Trip(StateChart):
                class shire(State.Compound):
                    home = State(initial=True)
                    exit = HistoryState()

        assert [str(w.message) for w in record] == [
            "State 'exit' of Trip has the name of an attribute of every state, so 'shire' gets "
            "no 'exit' shortcut. Use sm.states['exit']."
        ]
        assert Trip.states["exit"].is_history

    def test_child_named_states_is_found_on_the_machine(self):
        with pytest.warns(NameClashWarning):

            class Trip(StateChart):
                class shire(State.Compound):
                    states = State(initial=True)

        sm = Trip()
        assert sm.states["states"].is_active
        assert [state.id for state in sm.states] == ["shire"]
        assert [state.id for state in Trip.shire.states] == ["states"]

    @pytest.mark.filterwarnings("error")
    def test_subclass_does_not_repeat_the_warning(self):
        with pytest.warns(NameClashWarning):

            class Base(StateChart):
                class shire(State.Compound):
                    exit = State(initial=True)

        class Trip(Base): ...

        assert Trip().states["exit"].is_active

    @pytest.mark.filterwarnings("error")
    def test_no_warning_for_ids_from_data(self):
        statechart = create_machine_class_from_definition(
            "Trip",
            states={"shire": {"initial": True, "states": {"exit": {"initial": True}}}},
        )
        assert statechart().states["exit"].is_active

    @pytest.mark.filterwarnings("error")
    def test_no_warning_outside_a_class_body(self):
        compound = State(states=[State()._set_id("name")])
        assert compound.name == ""


class TestDefinitionAsData:
    @pytest.mark.parametrize("nested_first", [True, False])
    def test_child_with_the_id_of_a_top_level_state(self, nested_first):
        states = {
            "a": {"initial": True, "on": {"go": [{"target": "b"}]}},
            "b": {"states": {"a": {"initial": True}}},
        }
        if nested_first:
            states = dict(reversed(states.items()))
        with pytest.raises(InvalidDefinition, match="The value 'a' identifies two states"):
            create_machine_class_from_definition("Trip", states=states)

    async def test_same_id_with_distinct_values_keeps_each_source(self, sm_runner):
        statechart = create_machine_class_from_definition(
            "Trip",
            states={
                "left": {
                    "initial": True,
                    "states": {
                        "idle": {
                            "initial": True,
                            "value": "left.idle",
                            "on": {"go": [{"target": "right"}]},
                        }
                    },
                },
                "right": {
                    "states": {
                        "idle": {
                            "initial": True,
                            "value": "right.idle",
                            "on": {"back": [{"target": "left"}]},
                        }
                    }
                },
            },
        )
        sm = await sm_runner.start(statechart)
        await sm_runner.send(sm, "go")
        assert set(sm.configuration_values) == {"right", "right.idle"}
        await sm_runner.send(sm, "back")
        assert set(sm.configuration_values) == {"left", "left.idle"}

    async def test_child_with_the_id_of_a_top_level_state_and_its_own_value(self, sm_runner):
        statechart = create_machine_class_from_definition(
            "Trip",
            states={
                "a": {"initial": True, "value": 1, "on": {"go": [{"target": "b"}]}},
                "b": {
                    "states": {
                        "a": {"initial": True, "value": 2, "on": {"next": [{"target": "c"}]}},
                        "c": {},
                    }
                },
            },
        )
        sm = await sm_runner.start(statechart)
        assert set(sm.configuration_values) == {1}
        await sm_runner.send(sm, "go")
        assert set(sm.configuration_values) == {"b", 2}
        await sm_runner.send(sm, "next")
        assert set(sm.configuration_values) == {"b", "c"}

    async def test_state_and_event_with_one_id(self, sm_runner):
        statechart = create_machine_class_from_definition(
            "Trip",
            states={
                "a": {"initial": True, "on": {"b": [{"target": "b"}]}},
                "b": {"final": True},
            },
        )
        sm = await sm_runner.start(statechart)
        await sm_runner.send(sm, "b")
        assert set(sm.configuration_values) == {"b"}
        assert sm.states["b"].is_active
