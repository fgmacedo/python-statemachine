import warnings
from collections.abc import Iterable
from collections.abc import Mapping
from typing import TYPE_CHECKING
from typing import Any

from .callbacks import CallbackPriority
from .event import Event
from .exceptions import InvalidDefinition
from .graph import iterate_root_states_and_transitions
from .i18n import _
from .transition import Transition

if TYPE_CHECKING:
    from .state import State

_INIT_PREFIX = "on_init_"
_AMBIGUOUS_EVENT_PREFIXES = ("enter_", "exit_", "invoke_", "init_")


def is_convention_callable(value: Any) -> bool:
    """Whether ``value`` can bind to a naming-convention callback."""
    return callable(value) and not isinstance(value, Event)


def _collect_convention_names(visited: Any, event_names: set[str], state_names: set[str]) -> None:
    if isinstance(visited, Transition):
        target_set = state_names if visited.initial else event_names
    elif visited.is_history:
        return
    else:
        target_set = state_names
    for spec in visited._specs:
        if spec.is_convention and spec.priority == CallbackPriority.NAMING:
            target_set.add(spec.func)


def ambiguous_callback_names(
    root: "State", events: "Iterable[str] | None" = None
) -> frozenset[str]:
    """Names bound by both an event convention (``on_<event>``) and a state convention
    (``on_enter_<state>``, ``on_init_<state>``, ...), such as ``on_init_x`` for an
    event ``init_x`` and a compound state ``x``."""
    if events is not None and not any(eid.startswith(_AMBIGUOUS_EVENT_PREFIXES) for eid in events):
        return frozenset()
    event_names: set[str] = set()
    state_names: set[str] = set()
    for visited in iterate_root_states_and_transitions(root):
        _collect_convention_names(visited, event_names, state_names)
    return frozenset(event_names & state_names)


def scoped_ambiguous_callback_names(
    root: "State", scoped_specs: Mapping[int, tuple[str, dict[str, Any]]]
) -> set[str]:
    """Scoped nested methods bound by both an event and a state convention."""
    event_funcs: set[tuple[str, int]] = set()
    state_funcs: set[tuple[str, int]] = set()
    for visited in iterate_root_states_and_transitions(root):
        entry = scoped_specs.get(visited._specs._uid)
        if entry is None:
            continue
        methods = entry[1]
        ev_names: set[str] = set()
        st_names: set[str] = set()
        _collect_convention_names(visited, ev_names, st_names)
        for name in ev_names & methods.keys():
            event_funcs.add((name, id(methods[name])))
        for name in st_names & methods.keys():
            state_funcs.add((name, id(methods[name])))
    return {name for name, _func_id in event_funcs & state_funcs}


def check_callback_names(owner: str, names: Iterable[str], stacklevel: int) -> None:
    """Reject or deprecate the ambiguous callback names that ``owner`` defines.

    ``stacklevel`` counts from the caller, as in :func:`warnings.warn`."""
    names = sorted(names)
    if not names:
        return

    rejected = [name for name in names if name.startswith(_INIT_PREFIX)]
    if rejected:
        raise InvalidDefinition(
            _(
                "{owner} defines {names}, bound both to an event and to the initial "
                "transition of a compound state. Rename the event or the method."
            ).format(owner=owner, names=", ".join(rejected))
        )

    warnings.warn(
        _(
            "{owner} defines {names}, bound both to an event and to a state callback, so "
            "it runs for both. This will raise InvalidDefinition in 4.0. "
            "Rename the event or the method."
        ).format(owner=owner, names=", ".join(names)),
        DeprecationWarning,
        stacklevel=stacklevel + 1,
    )
