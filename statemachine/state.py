from collections.abc import Generator
from collections.abc import Mapping
from enum import Enum
from itertools import count
from typing import TYPE_CHECKING
from typing import Any
from typing import cast
from weakref import ref

from .callbacks import CallbackGroup
from .callbacks import CallbackPriority
from .callbacks import CallbackSpecList
from .exceptions import InvalidDefinition
from .i18n import _
from .invoke import normalize_invoke_callbacks
from .transition import Transition
from .transition_list import TransitionList
from .utils import humanize_id

if TYPE_CHECKING:
    from .blueprint import HistoryBlueprint
    from .blueprint import StateBlueprint
    from .statemachine import StateChart


_state_token_gen = count(1)


def _next_state_token() -> int:
    return next(_state_token_gen)


def _record_transition(origin: "State", transition: Transition) -> None:
    from .blueprint import current_body_scope

    scope = current_body_scope()
    if scope is not None:
        scope.record_transition(transition)
    if not origin._sealed:
        origin.transitions.add_transitions(transition)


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
        for transition in transitions:
            _record_transition(self._state, transition)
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
            _record_transition(state, transition)
            transitions.add_transitions(transition)
        return transitions


def _build_declaration_stub(bp: "StateBlueprint", parent: "State") -> "State":
    """Build a sealed declaration proxy for a child inside a nested state blueprint so
    outer bodies can reference ``shire.bag_end.to(road)`` without mutating shared state."""
    stub = State(
        name=bp.name,
        value=bp.value,
        initial=bp.initial,
        final=bp.final,
        parallel=bp.parallel,
    )
    stub._set_id(bp.id)
    stub.parent = parent
    stub._token = bp.token if bp.token is not None else id(stub)
    stub._blueprint = bp
    stub._sealed = True
    stub._specs._sealed = True
    stub._specs._owner = stub
    for child_bp in bp.states:
        child_stub = _build_declaration_stub(child_bp, parent=stub)
        stub.states.append(child_stub)
        setattr(stub, child_bp.id, child_stub)
    for hist_bp in bp.history:
        hist_stub = _build_history_stub(hist_bp, parent=stub)
        stub.history.append(hist_stub)
        setattr(stub, hist_bp.id, hist_stub)
    stub.is_atomic = not bool(stub.states)
    return stub


def _build_history_stub(bp: "HistoryBlueprint", parent: "State") -> "HistoryState":
    hist_stub = HistoryState(name=bp.name, value=bp.value, type=bp.type)
    hist_stub._set_id(bp.id)
    hist_stub.parent = parent
    hist_stub._token = bp.token if bp.token is not None else id(hist_stub)
    hist_stub._sealed = True
    hist_stub._specs._sealed = True
    hist_stub._specs._owner = hist_stub
    return hist_stub


class NestedStateFactory(type):
    @classmethod
    def __prepare__(mcs, _name, _bases, /, **kwargs):  # type: ignore[override]
        if not _bases:
            return {}
        from .blueprint import push_body_scope

        return push_body_scope()

    def __new__(  # type: ignore [misc]
        cls, classname, bases, attrs, name="", **kwargs
    ) -> "State":
        if not bases:
            new_cls = super().__new__(cls, classname, bases, attrs)  # type: ignore [return-value]
            new_cls._factory_kwargs = kwargs  # type: ignore [attr-defined]
            return new_cls  # type: ignore [return-value]

        from dataclasses import replace

        from .blueprint import pop_body_scope
        from .blueprint import read_body_blueprint

        scope = pop_body_scope(attrs)

        # Inherit factory kwargs from base classes (e.g., parallel=True from State.Parallel)
        inherited_kwargs: dict = {}
        for base in bases:
            inherited_kwargs.update(getattr(base, "_factory_kwargs", {}))
        inherited_kwargs.update(kwargs)

        blueprint, _ = read_body_blueprint(
            state_id=classname,
            attrs=attrs,
            scope=scope,
            nested=True,
            name=name,
            **inherited_kwargs,
        )

        shell = State(
            name=name,
            value=inherited_kwargs.get("value"),
            initial=inherited_kwargs.get("initial", False),
            final=inherited_kwargs.get("final", False),
            parallel=inherited_kwargs.get("parallel", False),
        )
        shell._blueprint = replace(blueprint, token=shell._token)
        shell._sealed = True
        shell._specs._sealed = True
        shell._specs._owner = shell

        for child_bp in blueprint.states:
            child_stub = _build_declaration_stub(child_bp, parent=shell)
            shell.states.append(child_stub)
            setattr(shell, child_bp.id, child_stub)
        for hist_bp in blueprint.history:
            hist_stub = _build_history_stub(hist_bp, parent=shell)
            shell.history.append(hist_stub)
            setattr(shell, hist_bp.id, hist_stub)
        shell.is_atomic = not bool(shell.states)
        return shell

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
        self._parent: "State | None" = None
        self._sealed: bool = False
        self._is_root: bool = False
        self._is_declared_initial: bool = initial
        self._blueprint: "StateBlueprint | None" = None
        self._blueprint_path: "tuple[str, ...] | None" = None
        self._token: int = _next_state_token()
        self.transitions = TransitionList()
        self._specs = CallbackSpecList()
        self.enter = self._specs.grouper(CallbackGroup.ENTER).add(
            enter, priority=CallbackPriority.INLINE
        )
        self.exit = self._specs.grouper(CallbackGroup.EXIT).add(
            exit, priority=CallbackPriority.INLINE
        )
        self.invoke = self._specs.grouper(CallbackGroup.INVOKE).add(
            normalize_invoke_callbacks(invoke) if invoke is not None else None,
            priority=CallbackPriority.INLINE,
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
            setattr(self, state.id, state)

        for history in self.history:
            history.parent = self
            setattr(self, history.id, history)

    def __eq__(self, other):
        if self._is_root or (isinstance(other, State) and other._is_root):
            return self is other
        return (
            isinstance(other, State)
            and self.name == other.name
            and self.id == other.id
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

    @property
    def parent(self) -> "State | None":
        """Enclosing compound or parallel state, or ``None`` for top-level states."""
        if self._parent is None or self._parent._is_root:
            return None
        return self._parent

    @parent.setter
    def parent(self, value: "State | None") -> None:
        self._parent = value

    def ancestors(self, parent: "State | None" = None) -> Generator["State", None, None]:  # noqa: UP043
        """Yield enclosing compound/parallel states from innermost to outermost.

        Stops before ``parent`` (if given) and before the internal machine root, so
        top-level states yield no ancestors.
        """
        selected = self._parent
        while selected is not None and not selected._is_root:
            if parent is not None and selected == parent:
                break
            yield selected
            selected = selected._parent

    def is_descendant(self, state: "State") -> bool:
        selected = self._parent
        while selected is not None:
            if selected == state:
                return True
            selected = selected._parent
        return False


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
            value = self._instance_states.get(value.value, value)
        self.__dict__[name] = value
        return value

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
    """A special state that works as an "ANY" placeholder.

    Used as the source of ``from_.any()`` transitions until the blueprint is compiled.
    """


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
