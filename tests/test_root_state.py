"""The statechart's class body is the body of a root compound state, which stays internal."""

import dataclasses
import pickle

import pytest
from statemachine.contrib.diagram.extract import extract
from statemachine.exceptions import InvalidDefinition
from statemachine.factory import root_state
from statemachine.io import load
from statemachine.states import States

from statemachine import Event
from statemachine import HistoryState
from statemachine import State
from statemachine import StateChart


class War(StateChart):
    class war(State.Compound):
        siege = State(initial=True)
        battle = State()

        charge = siege.to(battle)

    peace = State(final=True)
    treaty = war.to(peace)


class Beacons(StateChart):
    class north(State.Parallel):
        class amon_din(State.Compound):
            unlit = State(initial=True)
            lit = State(final=True)
            light = unlit.to(lit)

    class south(State.Parallel):
        class halifirien(State.Compound):
            dark = State(initial=True)
            bright = State(final=True)
            kindle = dark.to(bright)

    move = north.to(south)


class TestRootStructure:
    def test_owns_the_top_level_states(self):
        root = root_state(War)
        assert root.states is War.states
        assert root.is_compound
        assert [t.target for t in root.transitions if t.initial] == [War.initial_state]

    def test_is_compound_when_every_top_level_state_is_parallel(self):
        assert root_state(Beacons).is_compound

    def test_each_class_has_its_own(self):
        class LongWar(War):
            pass

        assert root_state(LongWar) is not root_state(War)
        assert root_state(LongWar).states is LongWar.states

    def test_differs_from_a_state_named_after_the_class(self):
        assert War.name == War.war.name
        assert War.id == War.war.id
        assert root_state(War) != War.war

    def test_nested_state_named_again_in_the_class_body_is_not_its_child(self):
        class Shire(StateChart):
            class shire(State.Compound):
                bag_end = State(initial=True)
                pub = State()
                walk = bag_end.to(pub)

            home = shire.bag_end

        assert [state.id for state in root_state(Shire).states] == ["shire"]


def rebuild(statechart):
    return type(statechart)(statechart.__name__, statechart.__bases__, dict(statechart.__dict__))


class TestRebuiltClass:
    """A decorator may create the class again from its ``__dict__``, which holds a root."""

    @pytest.mark.filterwarnings("error::statemachine.exceptions.NameClashWarning")
    @pytest.mark.parametrize(
        "decorator",
        [rebuild, dataclasses.dataclass(slots=True, init=False, eq=False, repr=False)],
    )
    async def test_without_states(self, sm_runner, decorator):
        class Base(StateChart):
            def log(self):
                return "log"

        rebuilt = decorator(Base)
        assert rebuilt is not Base
        assert root_state(rebuilt) is not root_state(Base)
        assert root_state(rebuilt).value is rebuilt
        assert list(rebuilt.states) == []

        class Siege(rebuilt):
            gate = State(initial=True)
            hall = State(final=True)
            storm = gate.to(hall, on="log")

        sm = await sm_runner.start(Siege)
        assert await sm_runner.send(sm, "storm") == "log"
        assert set(sm.configuration_values) == {"hall"}

    @pytest.mark.filterwarnings("ignore::statemachine.exceptions.NameClashWarning")
    @pytest.mark.parametrize("name", ["name", "id"])
    def test_keeps_an_event_named_like_what_the_library_sets(self, name):
        rebuilt = rebuild(type(StateChart)("Base", (StateChart,), {name: Event(name)}))
        assert isinstance(getattr(rebuilt, name), Event)
        assert [event.id for event in rebuilt.events] == [name]


class TestInitialStateMessage:
    def test_several_parallel_states_marked_as_initial(self):
        message = r"only one initial state. You currently have these: \['north', 'south'\]$"
        with pytest.raises(InvalidDefinition, match=message):

            class Signals(StateChart):
                class north(State.Parallel, initial=True):
                    lit = State()

                class south(State.Parallel, initial=True):
                    bright = State()

    def test_several_states_marked_as_initial(self):
        message = "only one initial state. Your currently have these: siege, truce$"
        with pytest.raises(InvalidDefinition, match=message):

            class Conflict(StateChart):
                class siege(State.Parallel, initial=True):
                    gate = State()

                truce = State(initial=True)


class TestReservedName:
    """Nothing the user declares can take the id of the root, which is also its attribute."""

    reserved = pytest.raises(InvalidDefinition, match="'__statechart__' is reserved.*'Siege'")

    def test_event_id(self):
        with self.reserved:

            class Siege(StateChart):
                gate = State(initial=True)
                hall = State(final=True)
                storm = Event(gate.to(hall), id="__statechart__")

    def test_event_id_in_a_nested_body(self):
        with self.reserved:

            class Siege(StateChart):
                class gate(State.Compound):
                    shut = State(initial=True)
                    broken = State()
                    storm = Event(shut.to(broken), id="__statechart__")

    def test_attribute(self):
        with self.reserved:

            class Siege(StateChart):
                __statechart__ = State(initial=True)
                hall = State(final=True)
                storm = __statechart__.to(hall)

    @pytest.mark.filterwarnings("error")
    @pytest.mark.parametrize("name", ["storm", "__statechart__"])
    def test_no_warning_comes_first(self, name):
        gate, hall = State(initial=True), State(final=True)
        body = {
            "gate": gate,
            "hall": hall,
            "model": gate.to(hall),
            name: Event(gate.to(hall), id="__statechart__"),
        }
        with self.reserved:
            type(StateChart)("Siege", (StateChart,), body)

    @pytest.mark.parametrize(
        ("event", "state"), [("__statechart__", "hall"), ("storm", "__statechart__")]
    )
    def test_document(self, event, state):
        with pytest.raises(InvalidDefinition, match="'__statechart__' is reserved"):
            load(
                f"""<scxml xmlns="http://www.w3.org/2005/07/scxml" version="1.0">
                  <state id="gate"><transition event="{event}" target="{state}"/></state>
                  <final id="{state}"/>
                </scxml>""",
                format="scxml",
            )

    def test_state_in_a_states_collection(self):
        with self.reserved:

            class Siege(StateChart):
                _ = States({"__statechart__": State(initial=True), "hall": State(final=True)})
                storm = _.__statechart__.to(_.hall)

    @pytest.mark.parametrize("kind", [State, HistoryState])
    def test_nested_state(self, kind):
        with self.reserved:

            class Siege(StateChart):
                class city(State.Compound):
                    class gate(State.Compound):
                        shut = State(initial=True)
                        __statechart__ = kind()

    def test_is_not_offered_to_callbacks(self):
        class Siege(StateChart):
            gate = State(initial=True)
            hall = State(final=True)
            storm = gate.to(hall, cond="__statechart__")

        with pytest.raises(InvalidDefinition, match="Did not found name '__statechart__'"):
            Siege()


class TestRootEquality:
    @pytest.fixture()
    def blank(self):
        class Blank(StateChart):
            _ = States({"": State(initial=True), "b": State()})
            go = _[0].to(_.b)
            back = _.b.to(_[0])

        return Blank

    def test_differs_from_everything_but_itself(self, blank):
        root = root_state(blank)
        others = [
            None,
            "",
            "__statechart__",
            State(),
            HistoryState(),
            State(root.name, value=root.id),
            State(value=root.id),
            *blank.states,
        ]
        for other in others:
            assert root != other
            assert other != root
        assert root == root_state(blank)

    async def test_state_with_an_empty_id_is_entered(self, sm_runner, blank):
        sm = await sm_runner.start(blank)
        assert list(sm.configuration_values) == [""]
        await sm_runner.send(sm, "go")
        assert list(sm.configuration_values) == ["b"]
        await sm_runner.send(sm, "back")
        assert list(sm.configuration_values) == [""]

    async def test_state_with_an_empty_id_in_a_document(self, sm_runner):
        statechart = load(
            """
            name: Blank
            states:
              "":
                transitions: [{event: go, target: b}]
              b: {}
            """,
            format="yaml",
        )
        sm = await sm_runner.start(statechart)
        assert list(sm.configuration_values) == [""]
        await sm_runner.send(sm, "go")
        assert list(sm.configuration_values) == ["b"]


class TestRootIsInternal:
    def test_not_reachable_from_the_public_attributes(self):
        root = root_state(War)
        assert list(War.states_map) == ["war", "siege", "battle", "peace"]
        assert not [
            name for name, value in vars(War).items() if value is root and name[:2] != "__"
        ]

    def test_not_in_the_diagram(self):
        assert [state.id for state in extract(War).states] == ["war", "peace"]
        assert "statechart__" not in f"{War:mermaid}{War:md}".lower()
        assert "statechart__" not in str(extract(War))

    def test_not_pickled(self):
        sm = War()
        assert root_state(War) not in sm.__getstate__().values()
        assert b"__statechart__" not in pickle.dumps(sm)
        assert pickle.loads(pickle.dumps(sm)).configuration_values == sm.configuration_values

    @pytest.mark.parametrize(
        ("statechart", "steps"),
        [
            (
                War,
                [(None, {"war", "siege"}), ("charge", {"war", "battle"}), ("treaty", {"peace"})],
            ),
            (
                Beacons,
                [
                    (None, {"north", "amon_din", "unlit"}),
                    ("move", {"south", "halifirien", "dark"}),
                ],
            ),
        ],
    )
    async def test_not_in_the_configuration(self, sm_runner, statechart, steps):
        sm = await sm_runner.start(statechart)
        for event, expected in steps:
            if event:
                await sm_runner.send(sm, event)
            assert set(sm.configuration_values) == expected
            assert root_state(statechart) not in sm.configuration
            assert "__statechart__" not in {event.id for event in sm.allowed_events}
