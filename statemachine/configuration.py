from collections.abc import Mapping
from collections.abc import MutableSet
from collections.abc import Sequence
from typing import TYPE_CHECKING
from typing import Any

from .exceptions import InvalidStateValue
from .i18n import _
from .orderedset import OrderedSet

if TYPE_CHECKING:
    from .state import State


class Configuration:
    """Encapsulates the dual representation of the active state configuration.

    Internally, ``current_state_value`` is either a scalar (single active state)
    or an ``OrderedSet`` (parallel regions).  This class hides that detail behind
    a uniform interface for reading, mutating, and caching the resolved
    ``OrderedSet[State]``.
    """

    __slots__ = (
        "_instance_states",
        "_model",
        "_state_field",
        "_states_map",
        "_cache_pair",
        "_single_state_sets",
    )

    def __init__(
        self,
        instance_states: "Mapping[Any, State]",
        model: Any,
        state_field: str,
        states_map: "dict[Any, State]",
    ):
        self._instance_states = instance_states
        self._model = model
        self._state_field = state_field
        self._states_map = states_map
        self._cache_pair: "tuple[Any, OrderedSet[State]] | None" = None
        self._single_state_sets: "dict[Any, OrderedSet[State]]" = {}

    def _single_set_for(self, raw_val: Any) -> "OrderedSet[State]":
        single = self._single_state_sets.get(raw_val)
        if single is None:
            single = OrderedSet((self._instance_states[raw_val],))
            self._single_state_sets[raw_val] = single
        return single

    # -- Raw value (persisted on the model) ------------------------------------

    @property
    def value(self) -> Any:
        """The raw state value stored on the model (scalar or ``OrderedSet``)."""
        return getattr(self._model, self._state_field, None)

    @value.setter
    def value(self, val: Any):
        if val is None:
            self._write_to_model(OrderedSet())
        elif isinstance(val, MutableSet):
            self._write_to_model(OrderedSet(val) if not isinstance(val, OrderedSet) else val)
        else:
            self._write_to_model(OrderedSet([val]))

    @property
    def values(self) -> OrderedSet[Any]:
        """The set of raw state values currently active."""
        return self._read_from_model()

    # -- Resolved states -------------------------------------------------------

    @property
    def states(self) -> "OrderedSet[State]":
        """The set of currently active :class:`State` instances (cached)."""
        raw = getattr(self._model, self._state_field, None)
        pair = self._cache_pair
        if pair is not None and pair[0] is raw:
            return pair[1]
        if raw is None:
            return OrderedSet()

        if isinstance(raw, MutableSet):
            result = OrderedSet(self._instance_states[v] for v in raw)
        else:
            result = self._single_set_for(raw)
        self._cache_pair = (raw, result)
        return result

    @states.setter
    def states(self, new_configuration: "OrderedSet[State]"):
        n = len(new_configuration)
        if n == 1:
            raw = next(iter(new_configuration)).value
            resolved = self._single_set_for(raw)
            setattr(self._model, self._state_field, raw)
            self._cache_pair = (raw, resolved)
            return
        if n == 0:
            self._cache_pair = None
            setattr(self._model, self._state_field, None)
            return
        values = OrderedSet(s.value for s in new_configuration)
        resolved = OrderedSet(self._instance_states[v] for v in values)
        setattr(self._model, self._state_field, values)
        self._cache_pair = (values, resolved)

    # -- Incremental mutation (used by the engine) -----------------------------

    def set_single_value(self, raw: Any) -> None:
        """Fast-path update for a known single active state value."""
        setattr(self._model, self._state_field, raw)
        self._cache_pair = None

    def set_many_states(self, states: "Sequence[State]") -> None:
        """Fast-path update for a known multi-state configuration (len >= 2)."""
        values: OrderedSet[Any] = OrderedSet.__new__(OrderedSet)
        values._d = {s.value: None for s in states}
        setattr(self._model, self._state_field, values)
        self._cache_pair = None

    def replace_ordered_values(
        self,
        raw: OrderedSet[Any],
        exit_values: "frozenset[Any]",
        entry_states: "Sequence[State]",
    ) -> None:
        """Fast-path copy-on-write update on an ``OrderedSet`` configuration."""
        d = raw._d.copy()
        for v in exit_values:
            d.pop(v, None)
        for s in entry_states:
            d[s.value] = None
        if len(d) == 1:
            setattr(self._model, self._state_field, next(iter(d)))
        else:
            values: OrderedSet[Any] = OrderedSet.__new__(OrderedSet)
            values._d = d
            setattr(self._model, self._state_field, values)
        self._cache_pair = None

    def restore_raw_value(self, raw: Any) -> None:
        """Restore a previously captured raw state value on rollback."""
        setattr(self._model, self._state_field, raw)
        self._cache_pair = None

    def add(self, state: "State"):
        """Add *state* to the configuration (copy-on-write for thread safety)."""
        values = OrderedSet(self._read_from_model())
        values.add(state.value)
        self._write_to_model(values)

    def discard(self, state: "State"):
        """Remove *state* from the configuration (copy-on-write for thread safety)."""
        values = OrderedSet(self._read_from_model())
        values.discard(state.value)
        self._write_to_model(values)

    # -- Deprecated v2 compat --------------------------------------------------

    @property
    def current_state(self) -> "State | OrderedSet[State]":
        """Resolve the current state with validation.

        Unlike ``states`` (which returns an empty set for ``None``), this
        raises ``InvalidStateValue`` when the value is ``None`` or not
        found in ``states_map`` — matching the v2 ``current_state`` contract.
        """
        csv = self.value
        if csv is None:
            raise InvalidStateValue(
                csv,
                _(
                    "There's no current state set. In async code, "
                    "did you activate the initial state? "
                    "(e.g., `await sm.activate_initial_state()`)"
                ),
            )
        try:
            config = self.states
            if len(config) == 1:
                return next(iter(config))
            return config
        except KeyError as err:
            raise InvalidStateValue(csv) from err

    # -- Internal: model boundary ----------------------------------------------

    def _read_from_model(self) -> OrderedSet:
        """Normalize: model value → always ``OrderedSet``."""
        raw = self.value
        if raw is None:
            return OrderedSet()
        if isinstance(raw, OrderedSet):
            return raw
        if isinstance(raw, MutableSet):
            return OrderedSet(raw)
        return OrderedSet([raw])

    def _write_to_model(self, values: OrderedSet):
        """Denormalize: ``OrderedSet`` → ``None | scalar | OrderedSet`` for model."""
        n = len(values)
        if n == 0:
            self._cache_pair = None
            setattr(self._model, self._state_field, None)
            return
        if n == 1:
            raw = next(iter(values))
            if not isinstance(raw, MutableSet) and raw not in self._states_map:
                self._cache_pair = None
                raise InvalidStateValue(raw)
            resolved = self._single_set_for(raw) if not isinstance(raw, MutableSet) else None
            setattr(self._model, self._state_field, raw)
            self._cache_pair = (raw, resolved) if resolved is not None else None
            return
        resolved = OrderedSet(self._instance_states[v] for v in values)
        setattr(self._model, self._state_field, values)
        self._cache_pair = (values, resolved)
