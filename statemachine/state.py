from collections.abc import Generator
from collections.abc import Mapping
from enum import Enum
from itertools import count
from typing import TYPE_CHECKING
from typing import Any
from typing import cast
from weakref import ref

from ._body_scope import current_body_scope
from ._body_scope import pop_body_scope
from ._body_scope import push_body_scope
from .callbacks import _GENERIC_ENTER_STATE
from .callbacks import _GENERIC_EXIT_STATE
from .callbacks import _GENERIC_INVOKE_STATE
from .callbacks import CallbackGroup
from .callbacks import CallbackPriority
from .callbacks import CallbackSpec
from .callbacks import CallbackSpecList
from .callbacks import SpecListGrouper
from .exceptions import InvalidDefinition
from .i18n import _
from .transition import Transition
from .transition_list import TransitionList
from .utils import humanize_id

if TYPE_CHECKING:
    from .blueprint import HistoryBlueprint
    from .blueprint import StateBlueprint
    from .statemachine import StateChart


_state_token_gen = count(1)
_next_state_token = _state_token_gen.__next__
_BLUEPRINT_HELPERS: Any = None


def _get_blueprint_helpers() -> Any:
    global _BLUEPRINT_HELPERS
    if _BLUEPRINT_HELPERS is None:
        from .blueprint import _DEFAULT_BODY_OPTIONS
        from .blueprint import _INITIAL_BODY_OPTIONS
        from .blueprint import _PARALLEL_BODY_OPTIONS
        from .blueprint import _PARALLEL_INITIAL_BODY_OPTIONS
        from .blueprint import StateBodyOptions
        from .blueprint import read_body_blueprint

        _BLUEPRINT_HELPERS = (
            read_body_blueprint,
            StateBodyOptions,
            _DEFAULT_BODY_OPTIONS,
            _INITIAL_BODY_OPTIONS,
            _PARALLEL_BODY_OPTIONS,
            _PARALLEL_INITIAL_BODY_OPTIONS,
        )
    return _BLUEPRINT_HELPERS


class _TransitionBuilder:
    __slots__ = ("_state",)

    def __init__(self, state: "State"):
        self._state = state

    def itself(self, **kwargs):
        return self.__call__(self._state, **kwargs)

    def __call__(self, *states: "State", **kwargs):
        raise NotImplementedError


class _ToState(_TransitionBuilder):
    __slots__ = ()

    def __call__(self, *states: "State | NestedStateFactory | None", **kwargs):
        source = self._state
        if not kwargs and len(states) == 1 and (states[0] is None or isinstance(states[0], State)):
            transitions = [Transition._dsl_single(source, states[0])]
        else:
            transitions = [
                Transition(source, cast("State | None", state), **kwargs) for state in states
            ]
        scope = current_body_scope()
        if scope is not None:
            scope.transitions.extend(transitions)
        elif not source._sealed:
            source.transitions.transitions.extend(transitions)
        return TransitionList._from_list(transitions)


class _FromState(_TransitionBuilder):
    __slots__ = ()

    def any(self, **kwargs):
        """Create transitions from all non-final states (reversed)."""
        return self.__call__(AnyState(), **kwargs)

    def __call__(self, *states: "State | NestedStateFactory", **kwargs):
        target = self._state
        scope = current_body_scope()
        transitions: list[Transition] = []
        for origin in states:
            state = cast(State, origin)
            transition = Transition(state, target, **kwargs)
            if scope is not None:
                scope.transitions.append(transition)
            elif not state._sealed:
                state.transitions.transitions.append(transition)
            transitions.append(transition)
        return TransitionList._from_list(transitions)


def _build_history_stub(bp: "HistoryBlueprint", parent: "State") -> "HistoryState":
    hist_stub = HistoryState(name=bp.name, value=bp.value, type=bp.type)
    hist_stub._set_id(bp.id)
    hist_stub.parent = parent
    hist_stub._token = bp.token if bp.token is not None else id(hist_stub)
    hist_stub._sealed = True
    hist_stub._specs._sealed = True
    hist_stub._specs._owner = hist_stub
    return hist_stub


def _resolve_nested_body_options(bases: tuple[type, ...], kwargs: dict[str, Any]) -> Any:
    (
        _read_body_blueprint,
        body_options_cls,
        opt_default,
        opt_initial,
        opt_parallel,
        opt_parallel_initial,
    ) = _get_blueprint_helpers()
    if len(bases) == 1 and bases[0] is State.Compound:
        if not kwargs:
            return opt_default
        if len(kwargs) == 1 and kwargs.get("initial") is True:
            return opt_initial
        return body_options_cls(**kwargs)
    if len(bases) == 1 and bases[0] is State.Parallel:
        if not kwargs:
            return opt_parallel
        if len(kwargs) == 1 and kwargs.get("initial") is True:
            return opt_parallel_initial
        return body_options_cls(**{"parallel": True, **kwargs})
    inherited_kwargs: dict[str, Any] = {}
    for base in bases:
        inherited_kwargs.update(getattr(base, "_factory_kwargs", {}))
    inherited_kwargs.update(kwargs)
    return body_options_cls(**inherited_kwargs)


class NestedStateFactory(type):
    @classmethod
    def __prepare__(mcs, _name, _bases, /, **kwargs):  # type: ignore[override]
        if not _bases:
            return {}
        return push_body_scope()

    def __new__(  # type: ignore [misc]
        cls, classname, bases, attrs, name="", **kwargs
    ) -> "State":
        if not bases:
            new_cls = super().__new__(cls, classname, bases, attrs)  # type: ignore [return-value]
            new_cls._factory_kwargs = kwargs  # type: ignore [attr-defined]
            return new_cls  # type: ignore [return-value]

        read_body_blueprint = _get_blueprint_helpers()[0]
        scope = pop_body_scope(attrs)
        options = _resolve_nested_body_options(bases, kwargs)

        shell_token = _next_state_token()
        blueprint, _ = read_body_blueprint(
            state_id=classname,
            attrs=attrs,
            scope=scope,
            nested=True,
            name=name,
            token=shell_token,
            options=options,
        )

        return _NestedStateShell(blueprint, token=shell_token)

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


_STATE_GROUPERS: dict[str, CallbackGroup] = {
    "enter": CallbackGroup.ENTER,
    "exit": CallbackGroup.EXIT,
    "invoke": CallbackGroup.INVOKE,
}

_STATE_RESERVED_ATTRS: frozenset[str] = frozenset(
    {
        "name",
        "value",
        "id",
        "initial",
        "final",
        "parallel",
        "parent",
        "states",
        "history",
        "transitions",
        "enter",
        "exit",
        "invoke",
        "to",
        "from_",
        "ancestors",
        "is_descendant",
        "is_compound",
        "is_history",
        "is_atomic",
        "is_active",
        "document_order",
    }
)


def validate_donedata_final(final: bool) -> None:
    """Reject ``donedata`` on any state that is not marked ``final=True``."""
    if not final:
        raise InvalidDefinition(_("'donedata' can only be specified on final states."))


def _subclass_extra_slot_names(cls: type) -> tuple[str, ...]:
    """Return custom ``__slots__`` declared on ``State`` subclasses (excluding ``State``'s own)."""
    slots: list[str] = []
    mro = cls.__mro__
    for base in mro[: mro.index(State)]:
        raw = base.__dict__.get("__slots__", ())
        if isinstance(raw, str):
            raw = (raw,)
        for name in raw:
            if name not in slots:
                slots.append(name)
    return tuple(slots)


def extra_state_attrs(state: "State") -> tuple[tuple[str, Any], ...]:
    """Collect custom attributes from both ``__dict__`` and custom subclass ``__slots__``."""
    items: list[tuple[str, Any]] = []
    if state.__dict__:
        items.extend((k, v) for k, v in state.__dict__.items() if not isinstance(v, State))
    if type(state) is not State:
        for slot in _subclass_extra_slot_names(type(state)):
            try:
                val = getattr(state, slot)
            except AttributeError:
                continue
            if not isinstance(val, State):
                items.append((slot, val))
    return tuple(items)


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
            value. Defaults to the ``id`` of the state.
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

    __slots__ = (
        "__dict__",
        "__weakref__",
        "name",
        "value",
        "_parallel",
        "states",
        "history",
        "is_atomic",
        "_initial",
        "_final",
        "_id",
        "_parent",
        "_sealed",
        "_is_root",
        "_is_declared_initial",
        "_blueprint",
        "_blueprint_path",
        "_token",
        "transitions",
        "_specs",
        "document_order",
        "enter",
        "exit",
        "invoke",
    )

    enter: SpecListGrouper
    exit: SpecListGrouper
    invoke: SpecListGrouper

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
        self._id: str = ""
        self._parent: "State | None" = None
        self._sealed: bool = False
        self._is_root: bool = False
        self._is_declared_initial: bool = initial
        self._blueprint: "StateBlueprint | None" = None
        self._blueprint_path: "tuple[str, ...] | None" = None
        self._token: int = _next_state_token()
        self.transitions = TransitionList._from_list([])
        self._specs = CallbackSpecList._empty()
        if enter is not None:
            self._specs.add(enter, group=CallbackGroup.ENTER, priority=CallbackPriority.INLINE)
        if exit is not None:
            self._specs.add(exit, group=CallbackGroup.EXIT, priority=CallbackPriority.INLINE)
        if invoke is not None:
            self._specs.add(invoke, group=CallbackGroup.INVOKE, priority=CallbackPriority.INLINE)
        if donedata is not None:
            validate_donedata_final(final)
            self._specs.add(donedata, group=CallbackGroup.ENTER, priority=CallbackPriority.INLINE)
        self.document_order = 0
        if self.states or self.history:
            self._init_states()

    @classmethod
    def _make_root(cls, name: str, value: Any) -> "State":
        self = object.__new__(cls)
        self.name = name
        self.value = value
        self._parallel = False
        self.states = []
        self.history = []
        self.is_atomic = True
        self._initial = False
        self._final = False
        self._id = "__root__"
        self._parent = None
        self._sealed = False
        self._is_root = True
        self._is_declared_initial = False
        self._blueprint = None
        self._blueprint_path = None
        self._token = 0
        self.transitions = TransitionList._from_list([])
        self._specs = CallbackSpecList._empty()
        self.document_order = 0
        return self

    @classmethod
    def _compiled(cls, bp: "StateBlueprint", parent: "State", path: "tuple[str, ...]") -> "State":
        state_cls = bp.state_cls
        self: State = object.__new__(cls if state_cls is cls else state_cls)
        sid = bp.id
        name = bp.name or humanize_id(sid)
        self.name = name
        self.value = sid if bp.value is None else bp.value
        self._parallel = bp.parallel
        self.states = []
        self.history = []
        self.is_atomic = not bp.states
        self._initial = bp.initial
        self._final = bp.final
        self._id = sid
        self._parent = parent
        self._sealed = False
        self._is_root = False
        self._is_declared_initial = bp.initial
        self._blueprint = None
        self._blueprint_path = path
        self._token = id(self)
        self.transitions = TransitionList._from_list([])
        self._specs = CallbackSpecList._empty()
        self.document_order = 0
        if bp.extra_attrs:
            for attr_name, attr_val in bp.extra_attrs:
                setattr(self, attr_name, attr_val)
        return self

    def __copy__(self) -> "State":
        cls = type(self)
        copied = object.__new__(cls)
        State.__init__(
            copied,
            name=self.name,
            value=self.value,
            initial=self._initial,
            final=self._final,
            parallel=self._parallel,
        )
        for spec in self._specs.items:
            copied._specs._add(spec, group=spec.group)
        if self.__dict__:
            copied.__dict__.update(self.__dict__)
        if cls is not State:
            for slot in _subclass_extra_slot_names(cls):
                try:
                    setattr(copied, slot, getattr(self, slot))
                except AttributeError:
                    pass
        return copied

    def __getattr__(self, name: str) -> Any:
        group = _STATE_GROUPERS.get(name)
        if group is not None:
            grouper = self._specs.grouper(group)
            setattr(self, name, grouper)
            return grouper
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    def _init_states(self):
        for state in self.states:
            state.parent = self
            state._initial = state.initial or self.parallel
            setattr(self, state.id, state)

        for history in self.history:
            history.parent = self
            setattr(self, history.id, history)

    def __eq__(self, other):
        if self is other:
            return True
        value = self.value
        if isinstance(other, State):
            return (
                value is not None
                and bool(value == other.value)
                and not self._is_root
                and not other._is_root
                and self.is_history == other.is_history
            )
        if value is None or self._is_root:
            return NotImplemented
        return bool(value == other)

    def __hash__(self):
        value = self.value
        return id(self) if value is None else hash(value)

    def _setup(self):
        specs = self._specs
        sid = self._id
        enter_name = f"on_enter_{sid}"
        exit_name = f"on_exit_{sid}"
        invoke_name = f"on_invoke_{sid}"
        if not specs._items and sid != "state":
            conv = CallbackSpec._convention
            specs._add_conventions_unchecked(
                (
                    _GENERIC_ENTER_STATE,
                    conv(enter_name, CallbackGroup.ENTER, CallbackPriority.NAMING),
                    _GENERIC_EXIT_STATE,
                    conv(exit_name, CallbackGroup.EXIT, CallbackPriority.NAMING),
                    _GENERIC_INVOKE_STATE,
                    conv(invoke_name, CallbackGroup.INVOKE, CallbackPriority.NAMING),
                ),
                (
                    "on_enter_state",
                    enter_name,
                    "on_exit_state",
                    exit_name,
                    "on_invoke_state",
                    invoke_name,
                ),
            )
            return
        add_spec = specs._add_convention_spec
        add = specs._add_convention
        add_spec(_GENERIC_ENTER_STATE)
        add(enter_name, CallbackGroup.ENTER, CallbackPriority.NAMING)
        add_spec(_GENERIC_EXIT_STATE)
        add(exit_name, CallbackGroup.EXIT, CallbackPriority.NAMING)
        add_spec(_GENERIC_INVOKE_STATE)
        add(invoke_name, CallbackGroup.INVOKE, CallbackPriority.NAMING)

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

    is_history: bool = False
    is_active: bool = False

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
        target = state._state if type(state) is InstanceState else state
        selected = self._parent
        while selected is not None:
            if selected is target or selected == target:
                return True
            selected = selected._parent
        return False


class _NestedStateShell(State):
    """Sealed declaration proxy for a ``State.Compound`` / ``State.Parallel`` body.

    Child stubs are materialized lazily on attribute access (e.g. ``process.h``,
    ``shire.bag_end``) or when ``states`` / ``history`` are inspected directly,
    avoiding eager O(depth * N) ``State`` allocations during nested class bodies.
    """

    __slots__ = ()

    def __init__(
        self,
        bp: "StateBlueprint",
        *,
        parent: "State | None" = None,
        token: "int | None" = None,
    ) -> None:
        self.name = bp.name
        self.value = bp.value
        self._parallel = bp.parallel
        self.is_atomic = not bool(bp.states)
        self._initial = bp.initial
        self._final = bp.final
        self._id = ""
        self._parent = parent
        self._sealed = True
        self._is_root = False
        self._is_declared_initial = bp.initial
        self._blueprint: "StateBlueprint | None" = bp
        self._blueprint_path = None
        if token is None:
            token = bp.token if bp.token is not None else id(self)
        self._token = token
        self.transitions = TransitionList._from_list([])
        self.document_order = 0
        if parent is not None:
            self._set_id(bp.id)

    def __copy__(self) -> "_NestedStateShell":
        assert self._blueprint is not None
        return _NestedStateShell(
            self._blueprint,
            parent=self._parent,
            token=_next_state_token(),
        )

    def _get_child_stub(self, child_bp: "StateBlueprint") -> "State":
        existing = self.__dict__.get(child_bp.id)
        if existing is not None:
            return cast(State, existing)
        stub = _NestedStateShell(child_bp, parent=self)
        self.__dict__[child_bp.id] = stub
        return stub

    def _get_history_stub(self, hist_bp: "HistoryBlueprint") -> "HistoryState":
        existing = self.__dict__.get(hist_bp.id)
        if existing is not None:
            return cast(HistoryState, existing)
        stub = _build_history_stub(hist_bp, parent=self)
        self.__dict__[hist_bp.id] = stub
        return stub

    def __getattr__(self, name: str) -> Any:
        if name == "_specs":
            specs = CallbackSpecList()
            specs._sealed = True
            specs._owner = self
            self._specs = specs
            return specs
        if name == "_blueprint" or (name.startswith("__") and name.endswith("__")):
            raise AttributeError(name)
        bp = self._blueprint
        assert bp is not None
        if name == "states":
            result = [self._get_child_stub(child_bp) for child_bp in bp.states]
            self.states = result
            return result
        if name == "history":
            h_result = [self._get_history_stub(hist_bp) for hist_bp in bp.history]
            self.history = h_result
            return h_result
        if name in _STATE_GROUPERS:
            return super().__getattr__(name)
        for child_bp in bp.states:
            if child_bp.id == name:
                return self._get_child_stub(child_bp)
        for hist_bp in bp.history:
            if hist_bp.id == name:
                return self._get_history_stub(hist_bp)
        return super().__getattr__(name)


class InstanceState(State):
    """Per-instance proxy for a State, delegating attribute access to the underlying State.

    Uses ``__getattr__`` for automatic delegation of instance attributes (name, value,
    transitions, etc.) and explicit property overrides for attributes that access private
    fields or have custom logic (id, initial, final, parallel, is_active).
    """

    __slots__ = ("_state", "_hash", "_machine", "_instance_states")

    def __init__(
        self,
        state: State,
        machine: "StateChart",
        instance_states: "Mapping[Any, State]",
    ):
        self._state = state
        self._hash = hash(state.value)
        self._machine = ref(machine)
        self._instance_states = instance_states
        # No _init_states(): it would rebind the shared children's ``parent`` to this proxy.

    @classmethod
    def _from_ref(
        cls,
        state: State,
        machine_ref: "ref[Any]",
        instance_states: "Mapping[Any, State]",
    ) -> "InstanceState":
        self = object.__new__(cls)
        self._state = state
        self._hash = hash(state.value)
        self._machine = machine_ref
        self._instance_states = instance_states
        return self

    def __getattr__(self, name: str):
        if name == "_state" or (name.startswith("__") and name.endswith("__")):
            raise AttributeError(name)
        value = getattr(self._state, name)
        if isinstance(value, State) and not value.is_history:
            value = self._instance_states.get(value.value, value)
        setattr(self, name, value)
        return value

    def __eq__(self, other):
        return self._state == other

    def __hash__(self):
        return self._hash

    def __repr__(self):
        return repr(self._state)

    def __copy__(self) -> "InstanceState":
        copied = object.__new__(type(self))
        copied._state = self._state
        copied._hash = self._hash
        copied._machine = self._machine
        copied._instance_states = self._instance_states
        return copied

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
    def is_history(self) -> bool:  # type: ignore[override]
        return self._state.is_history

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
    __slots__ = ("type",)

    is_history: bool = True

    def __init__(
        self, name: str = "", value: Any = None, type: "str | HistoryType" = HistoryType.SHALLOW
    ):
        super().__init__(name=name, value=value)
        self.type = HistoryType(type)
