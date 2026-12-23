from collections.abc import Generator
from collections.abc import Mapping
from enum import Enum
from typing import TYPE_CHECKING
from typing import Any
from typing import cast
from weakref import ref

from .callbacks import CallbackGroup
from .callbacks import CallbackPriority
from .callbacks import CallbackSpecList
from .event import Event
from .event import _expand_event_id
from .exceptions import InvalidDefinition
from .graph import iterate_states
from .i18n import _
from .invoke import normalize_invoke_callbacks
from .library_names import LIBRARY_NAMES
from .transition import Transition
from .transition_list import TransitionList
from .utils import humanize_id

if TYPE_CHECKING:
    from .statemachine import StateChart


class _TransitionBuilder:
    def __init__(self, state: "State"):
        self._state = state

    def itself(self, **kwargs):
        return self.__call__(self._state, **kwargs)

    def __call__(self, *states: "State", **kwargs):
        raise NotImplementedError


class _ToState(_TransitionBuilder):
    def __call__(self, *states: "State | NestedStateFactory | None", **kwargs):
        transitions = TransitionList(
            Transition(self._state, cast("State | None", state), **kwargs) for state in states
        )
        self._state.transitions.add_transitions(transitions)
        return transitions


class _FromState(_TransitionBuilder):
    def any(self, **kwargs):
        """Create transitions from all non-final states (reversed)."""
        return self.__call__(AnyState(), **kwargs)

    def __call__(self, *states: "State | NestedStateFactory", **kwargs):
        transitions = TransitionList()
        for origin in states:
            state = cast(State, origin)
            transition = Transition(state, self._state, **kwargs)
            state.transitions.add_transitions(transition)
            transitions.add_transitions(transition)
        return transitions


def declared_states(key: str, value: Any) -> "Generator[State, None, None]":
    """Yield the states a class body entry declares, setting each id as it is reached."""
    # Lazy import to avoid circular dependency (states.py imports state.py)
    from .states import States

    if isinstance(value, States):
        for state_id, state in value.items():
            yield state._set_id(state_id)
    elif isinstance(value, State):
        yield value._set_id(key)


def decorated_name(value: Any) -> "str | None":
    """Return the unique name of a function added as a callback by decoration."""
    attr_name = getattr(value, "attr_name", None)
    return attr_name if isinstance(attr_name, str) else None


def declared_events(
    key: str, value: Any
) -> "tuple[list[Event], Transition | TransitionList | None]":
    """Return the events a class body entry declares and the transitions they trigger."""
    if isinstance(value, Event):
        event_ids = [value.id] if value._has_real_id else _expand_event_id(key)
        events = [
            Event(id=event_id, name=value.name, delay=value.delay, internal=value.internal)
            for event_id in event_ids
        ]
        return events, value._transitions
    if decorated_name(value) and value.is_event:
        value = value._transitions
    if isinstance(value, (Transition, TransitionList)):
        return [Event(id=event_id) for event_id in _expand_event_id(key)], value
    return [], None


class ClassBody(dict):
    """Class namespace that remembers each value replaced by a second binding of its name."""

    def __init__(self, owner: str, nested: bool = False) -> None:
        super().__init__()
        self.owner = owner
        self.nested = nested
        self.replaced: list[tuple[str, Any, Any]] = []
        """``(name, old value, new value)`` in binding order."""

    def __setitem__(self, key: str, value: Any) -> None:
        if key in self and self[key] is not value:
            self.replaced.append((key, self[key], value))
        super().__setitem__(key, value)


def _states_in(value: Any) -> "list[State]":
    from .states import States

    if isinstance(value, States):
        return list(value)
    return [value] if isinstance(value, State) else []


def _kind_of(key: str, value: Any) -> str:
    if _states_in(value):
        return "a state"
    if declared_events(key, value)[0]:
        return "an event"
    if callable(value):
        return "a function"
    return "another value"


def _needs_event(transition: Transition) -> bool:
    return transition.is_eventless and not transition.initial and not transition.source.is_history


def declared_transitions(body: "dict[str, Any]") -> "list[Transition]":
    """Return the transitions of a class body: from its states, or assigned to its names."""
    found = TransitionList()
    states = [state for value in body.values() for state in _states_in(value)]
    for state in iterate_states(states):
        found.add_transitions(state.transitions)
    for key, value in list(body.items()):
        found.add_transitions(declared_events(key, value)[1] or ())
    return found.transitions


def check_rebound_names(body: ClassBody) -> None:
    """Reject a state or event replaced in its class body while its transitions still need it.

    Must run when the whole chart is read: a replaced value may have another name in this body
    or in an outer one.
    """
    used_as_target = {
        id(target) for transition in declared_transitions(body) for target in transition.targets
    }
    for key, old, new in body.replaced:
        # A nested body never gives an event to a single transition taken out of its list.
        if body.nested and isinstance(old, Transition):
            continue
        transitions = TransitionList().add_transitions(declared_events(key, old)[1] or ())
        # A state that some class body kept has an id.
        lost_state = any(
            state.transitions or id(state) in used_as_target
            for state in iterate_states(s for s in _states_in(old) if not s.id)
        )
        if not lost_state and not any(_needs_event(transition) for transition in transitions):
            continue

        old_kind, new_kind = _kind_of(key, old), _kind_of(key, new)
        if (old_kind, new_kind) == ("an event", "a function"):
            hint = _(
                "To run the function when the event fires, decorate it with the transition "
                "(@source.to(target)) or name it on_{}."
            ).format(key)
        elif old_kind == new_kind == "an event":
            hint = _(
                "To trigger all the transitions with one event, combine them with '|'. "
                "To leave them without an event, do not assign them to a name."
            )
        else:
            hint = _("Give each one its own name.")
        raise InvalidDefinition(
            _("'{}' is bound twice in the body of {}: first to {}, then to {}. {}").format(
                key, body.owner, old_kind, new_kind, hint
            )
        )


class NestedStateFactory(type):
    @classmethod
    def __prepare__(  # type: ignore[override]
        mcs, classname: str, bases: "tuple[type, ...]", /, **kwargs: Any
    ) -> ClassBody:
        return ClassBody(classname, nested=True)

    def __new__(  # type: ignore [misc]
        cls, classname, bases, attrs, name="", **kwargs
    ) -> "State":
        if not bases:
            new_cls = super().__new__(cls, classname, bases, attrs)  # type: ignore [return-value]
            new_cls._factory_kwargs = kwargs  # type: ignore [attr-defined]
            return new_cls  # type: ignore [return-value]

        # Inherit factory kwargs from base classes (e.g., parallel=True from State.Parallel)
        inherited_kwargs: dict = {}
        for base in bases:
            inherited_kwargs.update(getattr(base, "_factory_kwargs", {}))
        inherited_kwargs.update(kwargs)

        states: list[State] = []
        history: list[HistoryState] = []
        callbacks = {}
        for key, value in attrs.items():
            for state in declared_states(key, value):
                if isinstance(state, HistoryState):
                    history.append(state)
                else:
                    states.append(state)

            events, transitions = declared_events(key, value)
            # A single transition, taken out of its list, stays eventless in a nested body.
            if transitions is not None and not isinstance(value, Transition):
                for event in events:
                    transitions.add_event(event)

            attr_name = decorated_name(value)
            if attr_name:
                callbacks[attr_name] = value
            elif callable(value) and not events:
                callbacks[key] = value

        return State(
            name=name,
            states=states,
            history=history,
            _callbacks=callbacks,
            _body=attrs,
            **inherited_kwargs,
        )

    @classmethod
    def to(cls, *args: "State | NestedStateFactory", **kwargs) -> "_ToState":  # pragma: no cover
        """Create transitions to the given target states.
        .. note: This method is only a type hint for mypy.
            The actual implementation belongs to the :ref:`State` class.
        """
        return _ToState(State())

    @classmethod
    def from_(  # pragma: no cover
        cls, *args: "State | NestedStateFactory", **kwargs
    ) -> "_FromState":
        """Create transitions from the given target states (reversed).
        .. note: This method is only a type hint for mypy.
            The actual implementation belongs to the :ref:`State` class.
        """
        return _FromState(State())


class State:
    """
    A State in a :ref:`StateMachine` describes a particular behavior of the machine.
    When we say that a machine is “in” a state, it means that the machine behaves
    in the way that state describes.

    Args:
        name: A human-readable representation of the state. Default is derived
            from the name of the variable assigned to the state machine class,
            by replacing ``_`` and ``.`` with spaces and capitalizing the first word.

        value: A specific value to the storage and retrieval of states.
            If specified, you can use It to map a more friendly representation to a low-level
            value.
        initial: Set ``True`` if the ``State`` is the initial one. There must be one and only
            one initial state in a statemachine. Defaults to ``False``.
            If not specified, the default initial state is the first child state in document order.
        final: Set ``True`` if represents a final state. A machine can have
            optionally many final states. Final states have no :ref:`transition` starting from It.
            Defaults to ``False``.
        enter: One or more callbacks assigned to be executed when the state is entered.
            See :ref:`actions`.
        exit: One or more callbacks assigned to be executed when the state is exited.
            See :ref:`actions`.

    State is a core component on how this library implements an expressive API to declare
    StateMachines.

    >>> from statemachine import State

    Given a few states...

    >>> draft = State(name="Draft", initial=True)

    >>> producing = State("Producing")

    >>> closed = State('Closed', final=True)

    Transitions are declared using the :func:`State.to` or :func:`State.from_` (reversed) methods.

    >>> draft.to(producing)
    TransitionList([Transition('Draft', 'Producing', event=[], internal=False, initial=False)])

    The result is a :ref:`TransitionList`.
    Don't worry about this internal class.
    But the good thing is that it implements the ``OR`` operator to combine transitions,
    so you can use the ``|`` syntax to compound a list of transitions and assign
    to the same event.

    You can declare all transitions for a state in one single line ...

    >>> transitions = draft.to(draft) | producing.to(closed)

    ... and you can append additional transitions for a state to previous definitions.

    >>> transitions |= closed.to(draft)

    >>> [(t.source.name, t.target.name) for t in transitions]
    [('Draft', 'Draft'), ('Producing', 'Closed'), ('Closed', 'Draft')]

    There are handy shortcuts that you can use to express this same set of transitions.

    The first one, ``draft.to(draft)``, is also called a :ref:`self-transition`, and can be
    expressed using an alternative syntax:

    >>> draft.to.itself()
    TransitionList([Transition('Draft', 'Draft', event=[], internal=False, initial=False)])

    You can even pass a list of target states to declare at once all transitions starting
    from the same state.

    >>> transitions = draft.to(draft, producing, closed)

    >>> [(t.source.name, t.target.name) for t in transitions]
    [('Draft', 'Draft'), ('Draft', 'Producing'), ('Draft', 'Closed')]

    Sometimes it's easier to use the :func:`State.from_` method:

    >>> transitions = closed.from_(draft, producing, closed)

    >>> [(t.source.name, t.target.name) for t in transitions]
    [('Draft', 'Closed'), ('Producing', 'Closed'), ('Closed', 'Closed')]

    """

    class Compound(metaclass=NestedStateFactory):
        "Uses the class namespace to build a :ref:`State` instance of a compound state"

    class Parallel(metaclass=NestedStateFactory, parallel=True):
        "Uses the class namespace to build a :ref:`State` instance of a parallel state"

    _may_replace_library = True
    """False when the id came as data, or names a library attribute that a state cannot replace."""

    def __init__(
        self,
        name: str = "",
        value: Any = None,
        initial: bool = False,
        final: bool = False,
        parallel: bool = False,
        states: "list[State] | None" = None,
        history: "list[HistoryState] | None" = None,
        enter: Any = None,
        exit: Any = None,
        invoke: Any = None,
        donedata: Any = None,
        _callbacks: Any = None,
        _body: "dict[str, Any] | None" = None,
    ):
        self.name = name
        self.value = value
        self._parallel = parallel
        self.states = states or []
        self.history = history or []
        self.is_atomic = bool(not self.states)
        self._initial = initial
        self._final = final
        self.is_active = False
        self._id: str = ""
        self._callbacks: dict[str, Any] = _callbacks or {}
        """Callables declared in the state's body, until the chart class takes them."""
        self._scoped_callbacks: dict[str, Any] = {}
        """Callables of the state's body that only the states inside it find by name."""
        self._unchecked_body = _body if isinstance(_body, ClassBody) and _body.replaced else None
        """Class body with rebound names, until the chart that has the state checks them."""
        self.parent: "State | None" = None
        self.transitions = TransitionList()
        self._specs = CallbackSpecList()
        self.enter = self._specs.grouper(CallbackGroup.ENTER).add(
            enter, priority=CallbackPriority.INLINE
        )
        self.exit = self._specs.grouper(CallbackGroup.EXIT).add(
            exit, priority=CallbackPriority.INLINE
        )
        self.invoke = self._specs.grouper(CallbackGroup.INVOKE).add(
            normalize_invoke_callbacks(invoke), priority=CallbackPriority.INLINE
        )
        if donedata is not None:
            if not final:
                raise InvalidDefinition(_("'donedata' can only be specified on final states."))
            self.enter.add(donedata, priority=CallbackPriority.INLINE)
        self.document_order = 0
        self._hash = id(self)
        self._init_states()

    def _init_states(self):
        for state in self.states:
            state.parent = self
            state._initial = state.initial or self.parallel

        for history in self.history:
            history.parent = self

        for child in (*self.states, *self.history):
            if child.id and not hasattr(self, child.id):
                setattr(self, child.id, child)

    def __eq__(self, other):
        return (
            isinstance(other, State)
            and self.name == other.name
            and self.id == other.id
            and self.value == other.value
            or (self.value == other)
        )

    def __hash__(self):
        return self._hash

    def _setup(self):
        self.enter.add("on_enter_state", priority=CallbackPriority.GENERIC, is_convention=True)
        self.enter.add(f"on_enter_{self.id}", priority=CallbackPriority.NAMING, is_convention=True)
        self.exit.add("on_exit_state", priority=CallbackPriority.GENERIC, is_convention=True)
        self.exit.add(f"on_exit_{self.id}", priority=CallbackPriority.NAMING, is_convention=True)
        self.invoke.add("on_invoke_state", priority=CallbackPriority.GENERIC, is_convention=True)
        self.invoke.add(
            f"on_invoke_{self.id}", priority=CallbackPriority.NAMING, is_convention=True
        )

    def _on_event_defined(self, event: str, transition: Transition, states: list["State"]):
        """Called by statemachine factory when an event is defined having a transition
        starting from this state.
        """
        pass

    def __repr__(self):
        return (
            f"{type(self).__name__}({self.name!r}, id={self.id!r}, value={self.value!r}, "
            f"initial={self.initial!r}, final={self.final!r}, parallel={self.parallel!r})"
        )

    def __str__(self):
        return str(self.name)

    @property
    def id(self) -> str:
        return self._id

    def _set_id(self, id: str) -> "State":
        self._id = id
        if self.value is None:
            self.value = id
        if not self.name:
            self.name = humanize_id(self._id)
        self._hash = hash((str(self.name), self._id))

        return self

    @property
    def _has_shortcut(self) -> bool:
        """Whether the machine exposes the state as the attribute named by its id."""
        return self._may_replace_library or self._id not in LIBRARY_NAMES

    @property
    def to(self) -> _ToState:
        """Create transitions to the given target states."""
        return _ToState(self)

    @property
    def from_(self) -> _FromState:
        """Create transitions from the given target states (reversed)."""
        return _FromState(self)

    @property
    def initial(self):
        return self._initial

    @property
    def final(self):
        return self._final

    @property
    def parallel(self):
        return self._parallel

    @property
    def is_compound(self):
        return bool(self.states) and not self.parallel

    @property
    def is_history(self):
        return isinstance(self, HistoryState)

    def ancestors(self, parent: "State | None" = None) -> Generator["State", None, None]:  # noqa: UP043
        selected = self.parent
        while selected:
            if parent and selected == parent:
                break
            yield selected
            selected = selected.parent

    def is_descendant(self, state: "State") -> bool:
        return state in self.ancestors()

    def _keeps_callback(self, name: str) -> bool:
        """Whether the state's body, or one around it, has ``name`` out of the chart's reach."""
        return any(name in state._scoped_callbacks for state in (self, *self.ancestors()))

    def _on_same_chart(self, state: "State") -> "State":
        """Return ``state`` as seen from where this one lives: a chart class or a machine."""
        return state


class InstanceState(State):
    """Per-instance proxy for a State, delegating attribute access to the underlying State.

    Uses ``__getattr__`` for automatic delegation of instance attributes (name, value,
    transitions, etc.) and explicit property overrides for attributes that access private
    fields or have custom logic (id, initial, final, parallel, is_active).
    """

    def __init__(
        self,
        state: State,
        machine: "StateChart",
        instance_states: "Mapping[Any, State]",
    ):
        self._state = state
        self._machine = ref(machine)
        self._instance_states = instance_states
        self._hash = hash(state)
        # No _init_states(): it would rebind the shared children's ``parent`` to this proxy.

    def __getattr__(self, name: str):
        value = getattr(self._state, name)
        if isinstance(value, State):
            value = self._on_same_chart(value)
        self.__dict__[name] = value
        return value

    def _on_same_chart(self, state: State) -> State:
        return self._instance_states.get(state.value, state)

    def __eq__(self, other):
        return self._state == other

    def __hash__(self):
        return self._hash

    def __repr__(self):
        return repr(self._state)

    @property
    def id(self) -> str:
        return self._state._id

    @property
    def initial(self):
        return self._state._initial

    @property
    def final(self):
        return self._state._final

    @property
    def parallel(self):
        return self._state._parallel

    @property
    def is_active(self):
        machine = self._machine()
        assert machine is not None
        return self.value in machine.configuration_values


class AnyState(State):
    """A special state that works as a "ANY" placeholder.

    It is used as the "From" state of a transtion,
    until the state machine class is evaluated.
    """

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._copies: dict[tuple[int, int], Transition] = {}
        """Transition copied onto each state, keyed by ``(id(transition), id(state))``, so an
        attribute that declares several ids adds them all to one copy."""

    def _on_event_defined(self, event: str, transition: Transition, states: list[State]):
        for state in states:
            if state.final:
                continue
            key = (id(transition), id(state))
            copy = self._copies.get(key)
            if copy is None:
                copy = transition._copy_with_args(source=state, event=event)
                self._copies[key] = copy
                state.transitions.add_transitions(copy)
            else:
                copy.add_event(event)


class HistoryType(str, Enum):
    """Type of history recorded by a :class:`HistoryState`."""

    SHALLOW = "shallow"
    """Remembers only the direct children of the compound state.
    If the remembered child is itself a compound, it re-enters from its initial state."""

    DEEP = "deep"
    """Remembers the exact leaf (atomic) state across the entire nested hierarchy.
    Re-entering restores the full ancestor chain down to that leaf."""

    @property
    def is_deep(self) -> bool:
        return self == HistoryType.DEEP


class HistoryState(State):
    def __init__(
        self, name: str = "", value: Any = None, type: "str | HistoryType" = HistoryType.SHALLOW
    ):
        super().__init__(name=name, value=value)
        self.type = HistoryType(type)
        self.is_active = False
