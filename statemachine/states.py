from collections.abc import Mapping
from enum import Enum
from typing import TYPE_CHECKING
from typing import Any
from typing import overload

from .state import State
from .utils import ensure_iterable

EnumType = type[Enum]

_INTERNAL_STATES_ATTRS: frozenset[str] = frozenset(
    {"_states", "_lookup", "_instance_states", "_from_enum"}
)


class States:
    """
    A class representing a collection of :ref:`State` objects.

    Helps creating :ref:`StateChart`'s :ref:`state` definitions from other
    sources, like an ``Enum`` class, using :meth:`States.from_enum`.

    >>> states_def = [('open', {'initial': True}), ('closed', {'final': True})]

    >>> from statemachine import StateChart
    >>> class SM(StateChart):
    ...
    ...     states = States({
    ...         name: State(**params) for name, params in states_def
    ...     })
    ...
    ...     close = states.open.to(states.closed)

    And states can be used as usual.

    >>> sm = SM()
    >>> sm.send("close")
    >>> sm.closed.is_active
    True

    """

    def __init__(
        self,
        states: "dict[str, State] | None" = None,
        *,
        _lookup: "Mapping[str, State | None] | None" = None,
        _instance_states: "Mapping[Any, State] | None" = None,
        _from_enum: bool = False,
    ) -> None:
        """
        Initializes a new instance of the States class.

        Args:
            states: A dictionary mapping keys as ``State.id`` and values :ref:`state` instances.

        Returns:
            None.
        """
        self._states: dict[str, State] = states if states is not None else {}
        self._lookup: "Mapping[str, State | None] | None" = _lookup
        self._instance_states: "Mapping[Any, State] | None" = _instance_states
        self._from_enum: bool = _from_enum

    def _wrap(self, state: State) -> State:
        if self._instance_states is None:
            return state
        return self._instance_states.get(state.value, state)

    def __get__(self, instance: Any, owner: Any = None) -> "States":
        if instance is None or not hasattr(instance, "_config"):
            return self
        return States(
            self._states,
            _lookup=self._lookup,
            _instance_states=instance._config._instance_states,
            _from_enum=self._from_enum,
        )

    def __repr__(self):
        return f"{list(self)}"

    def __eq__(self, other):
        return list(self) == list(other)

    def __getattr__(self, name: str) -> "State":
        if name in _INTERNAL_STATES_ATTRS or (name.startswith("__") and name.endswith("__")):
            raise AttributeError(name)
        if name in self._states:
            return self._wrap(self._states[name])
        raise AttributeError(f"{name} not found in {self.__class__.__name__}")

    def __len__(self):
        return len(self._states)

    def _lookup_by_id(self, state_id: str) -> State:
        if state_id in self._states:
            return self._states[state_id]
        if self._lookup is not None and state_id in self._lookup:
            found = self._lookup[state_id]
            if found is None:
                raise KeyError(
                    f"Ambiguous state id {state_id!r}; "
                    f"use a qualified path like 'parent.{state_id}'."
                )
            return found
        raise KeyError(state_id)

    if TYPE_CHECKING:

        @overload
        def __getitem__(self, index: "int | str") -> State: ...

        @overload
        def __getitem__(self, index: slice) -> list[State]: ...

    def __getitem__(self, index: "int | str | slice") -> "State | list[State]":
        if isinstance(index, str):
            return self._wrap(self._lookup_by_id(index))
        return list(self)[index]

    def __iter__(self):
        if self._instance_states is None:
            return iter(self._states.values())
        return (self._wrap(state) for state in self._states.values())

    def append(self, state):
        self._states[state.id] = state

    def items(self):
        """
        Returns a view object of the states, with pairs of ``(State.id, State)``.

        Args:
            None.

        Returns:
            A view object of the items in the the instance.
        """
        if self._instance_states is None:
            return self._states.items()
        return {k: self._wrap(v) for k, v in self._states.items()}.items()

    @classmethod
    def from_enum(cls, enum_type: EnumType, initial, final=None, use_enum_instance: bool = True):
        """
        Creates a new instance of the ``States`` class from an enumeration.

        Consider an ``Enum`` type that declares our expected states:

        >>> class Status(Enum):
        ...     pending = 1
        ...     completed = 2

        A :ref:`StateChart` that uses this enum can be declared as follows:

        >>> from statemachine import StateChart
        >>> class ApprovalMachine(StateChart):
        ...
        ...     _ = States.from_enum(Status, initial=Status.pending, final=Status.completed)
        ...
        ...     finish = _.pending.to(_.completed)
        ...
        ...     def on_enter_completed(self):
        ...         print("Completed!")

        .. tip::
            When you assign the result of ``States.from_enum`` to a class-level variable in your
            :ref:`StateChart`, you're all set. You can use any name for this variable. In this
            example, we used ``_`` to show that the name doesn't matter. The metaclass will inspect
            the variable of type :ref:`States (class)` and automatically assign the inner
            :ref:`State` instances to the state machine.


        Everything else is similar, the ``Enum`` is only used to declare the :ref:`State`
        instances.

        >>> sm = ApprovalMachine()

        >>> sm.pending.is_active
        True

        >>> sm.send("finish")
        Completed!

        >>> sm.completed.is_active
        True

        >>> sm.current_state_value
        <Status.completed: 2>

        If you need to use the raw enum value instead of the enum instance, you can set
        ``use_enum_instance=False``:

        >>> states = States.from_enum(Status, initial=Status.pending, use_enum_instance=False)
        >>> states.completed.value
        2

        .. versionchanged:: 3.0.0

            The default changed from ``False`` to ``True``.

        Args:
            enum_type: An enumeration containing the states of the machine.
            initial: The initial state of the machine.
            final: A set of final states of the machine.
            use_enum_instance: If ``True``, the value of the state will be the enum item instance,
                otherwise the enum item value. Defaults to ``True``.

        Returns:
            A new instance of the :ref:`States (class)`.
        """
        final_set = set(ensure_iterable(final))
        return cls(
            {
                e.name: State(
                    value=(e if use_enum_instance else e.value),
                    initial=e is initial,
                    final=e in final_set,
                )
                for e in enum_type
            },
            _from_enum=True,
        )
