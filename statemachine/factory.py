import re
import threading
import warnings
from typing import Any
from typing import Generic

from . import registry
from ._body_scope import is_statechart_declaration
from .blueprint import StateBlueprint
from .blueprint import StateChartBlueprint
from .blueprint import has_statechart_declarations
from .blueprint import merge_mro_blueprints
from .blueprint import pop_body_scope
from .blueprint import push_body_scope
from .blueprint import read_body_blueprint
from .callback_names import check_callback_names
from .callback_names import is_convention_callable
from .callback_names import scoped_ambiguous_callback_names
from .callbacks import _GROUP_NAMES
from .callbacks import CallbackGroup
from .callbacks import CallbackPriority
from .callbacks import CallbackSpecList
from .compiler import CompiledStateChart
from .compiler import compile_blueprint
from .event import Event
from .exceptions import InvalidDefinition
from .exceptions import NameClashWarning
from .graph import iterate_root_states_and_transitions
from .i18n import _
from .state import State

_INTERNAL_METADATA_ATTRS: frozenset[str] = frozenset(
    {
        "__blueprint__",
        "__own_blueprint__",
        "_root_state",
        "states",
        "states_map",
        "_state_aliases",
        "_events",
        "_protected_attrs",
        "_specs",
        "_abstract",
        "initial_state",
        "final_states",
        "_class_listeners",
        "_scoped_specs",
        "_ambiguous_callback_names",
        "_cached_mro_attrs",
        "_non_convention_specs",
        "_specs_by_convention",
        "_all_conventional_names",
        "_has_class_callbacks",
        "_compiled",
    }
)

_CONVENTION_PREFIXES = ("on_", "before_", "after_", "prepare_")

_CALLBACK_SKIP_ATTRS: frozenset[str] = _INTERNAL_METADATA_ATTRS | {
    "model",
    "state_field",
    "start_value",
    "send",
    "_bound_events",
}

BEHAVIOR_OPTION_KEYS: frozenset[str] = frozenset(
    {
        "allow_empty_regions",
        "allow_event_without_transition",
        "atomic_configuration_update",
        "catch_errors_as_events",
        "complete_on_enclosing_target",
    }
)

_PROTECTED_API_ATTRS: frozenset[str] = (
    _CALLBACK_SKIP_ATTRS
    | BEHAVIOR_OPTION_KEYS
    | {
        "name",
        "id",
        "start_configuration_values",
        "history_values",
        "TransitionNotAllowed",
        "events",
        "allowed_events",
        "enabled_events",
        "configuration",
        "configuration_values",
        "current_state",
        "current_state_value",
        "is_terminated",
        "raise_",
        "cancel_event",
        "activate_initial_state",
        "add_listener",
        "active_listeners",
        "bind_events_to",
        "listeners",
        "listeners_inherit",
    }
)

_MISSING = object()
_CALLBACK_INDEX_LOCK = threading.Lock()

_REBUILT_INTERNAL_KEYS: frozenset[str] = _INTERNAL_METADATA_ATTRS


def _extract_rebuilt_attrs(
    attrs: dict[str, Any],
) -> tuple[dict[str, Any], StateChartBlueprint, "StateBlueprint | None"]:
    """Handle class decorators like ``@dataclass(slots=True)`` that rebuild a class from
    its ``__dict__``, stripping compiled metadata so it is recompiled cleanly."""
    rebuilt_bp: StateChartBlueprint = attrs["__blueprint__"]
    rebuilt_own: "StateBlueprint | None" = attrs.get("__own_blueprint__")
    cleaned = {
        k: v
        for k, v in attrs.items()
        if k not in _REBUILT_INTERNAL_KEYS and not getattr(v, "_is_root", False)
    }
    return cleaned, rebuilt_bp, rebuilt_own


def _collect_mro_ancestors(cls: type) -> list[tuple[type, StateBlueprint]]:
    """Collect ``(ancestor_cls, own_blueprint)`` pairs along ``reversed(cls.__mro__[1:])``.

    Each ancestor appears at most once (diamond-safe). Plain Python mixins that declare
    ``State``/``Event``/``Transition`` objects are read via the same blueprint reader.
    """
    ancestors: list[tuple[type, StateBlueprint]] = []
    for base in reversed(cls.__mro__[1:]):
        if base in (object, Generic):
            continue
        own_bp = base.__dict__.get("__own_blueprint__")
        if isinstance(own_bp, StateBlueprint):
            if (
                own_bp.states
                or own_bp.history
                or own_bp.transitions
                or own_bp.events
                or own_bp.state_callbacks
                or own_bp.event_callbacks
            ):
                ancestors.append((base, own_bp))
        elif has_statechart_declarations(base.__dict__):
            mixin_bp, _ = read_body_blueprint(
                state_id="__root__",
                attrs=base.__dict__,
                scope=None,
                nested=False,
                name=base.__name__,
            )
            ancestors.append((base, mixin_bp))
    return ancestors


class StateMachineMetaclass(type):
    "Metaclass for constructing StateMachine classes"

    validate_disconnected_states: bool = True
    """If `True`, the state machine will validate that there are no unreachable states."""

    validate_trap_states: bool = True
    """If ``True``, non-final states without outgoing transitions raise ``InvalidDefinition``."""

    validate_final_reachability: bool = True
    """If ``True`` and final states exist, non-final states without a path to any final
    state raise ``InvalidDefinition``."""

    validate_callback_name_conflicts: bool = True
    """If ``True``, a method that the machine, its model or a listener defines under a name
    bound both to an event (``on_<event>``) and to a state (``on_enter_<state>``,
    ``on_exit_<state>``, ``on_invoke_<state>``, ``on_init_<state>``) is reported:
    ``on_init_<state>`` raises ``InvalidDefinition``, the others emit a
    ``DeprecationWarning``."""

    _compiled: CompiledStateChart
    _root_state: State
    _events: dict[str, Event]
    _state_aliases: dict[str, State]
    _protected_attrs: frozenset[str]
    _scoped_specs: dict[int, tuple[str, dict[str, Any]]]
    _ambiguous_callback_names: frozenset[str]
    _cached_mro_attrs: frozenset[str]
    _non_convention_specs: tuple[tuple[Any, Any, str], ...]
    _specs_by_convention: dict[str, tuple[tuple[int, Any, str], ...]]
    _all_conventional_names: frozenset[str]
    _has_class_callbacks: bool

    @classmethod
    def __prepare__(mcs, _name, _bases, /, **kwargs):  # type: ignore[override]
        return push_body_scope()

    def __new__(
        mcs,
        name: str,
        bases: tuple[type],
        attrs: dict[str, Any],
        *,
        register: bool = True,
    ):
        attrs_for_type = (
            _extract_rebuilt_attrs(attrs)[0]
            if "__blueprint__" in attrs and isinstance(attrs["__blueprint__"], StateChartBlueprint)
            else attrs
        )
        shadowed = _PROTECTED_API_ATTRS & attrs_for_type.keys()
        if shadowed:
            class_attrs = {
                k: v
                for k, v in attrs_for_type.items()
                if not (k in shadowed and is_statechart_declaration(v))
            }
            return super().__new__(mcs, name, bases, class_attrs)
        return super().__new__(mcs, name, bases, attrs_for_type)

    def __init__(
        cls,
        name: str,
        bases: tuple[type],
        attrs: dict[str, Any],
        *,
        register: bool = True,
    ) -> None:
        scope = pop_body_scope(attrs)
        if "__blueprint__" in attrs and isinstance(attrs["__blueprint__"], StateChartBlueprint):
            cleaned_attrs, rebuilt_bp, rebuilt_own = _extract_rebuilt_attrs(attrs)
        else:
            cleaned_attrs, rebuilt_bp, rebuilt_own = attrs, None, None
        super().__init__(name, bases, cleaned_attrs)
        if register:
            registry.register(cls)

        cls._specs = CallbackSpecList()
        cls._specs._add_convention(
            "prepare_event", CallbackGroup.PREPARE, CallbackPriority.GENERIC
        )
        cls._warn_deprecated_attributes(bases, cleaned_attrs)
        cls._collect_class_listeners(cleaned_attrs, bases)

        blueprint, own_root, history_default_attrs, clash_blueprints = cls._resolve_blueprint(
            cleaned_attrs, scope, rebuilt_bp, rebuilt_own
        )
        cls._apply_compiled_blueprint(
            blueprint,
            own_root,
            cleaned_attrs,
            history_default_attrs,
            check_names=rebuilt_bp is None,
        )
        if clash_blueprints:
            cls._warn_name_clashes(clash_blueprints)

    def _resolve_blueprint(
        cls,
        cleaned_attrs: dict[str, Any],
        scope: Any,
        rebuilt_bp: "StateChartBlueprint | None",
        rebuilt_own: "StateBlueprint | None",
    ) -> tuple[StateChartBlueprint, StateBlueprint, list[str], list[StateBlueprint]]:
        if rebuilt_bp is not None:
            return rebuilt_bp, rebuilt_own or rebuilt_bp.root, [], []

        pre_blueprint: "StateChartBlueprint | None" = cleaned_attrs.pop("_pre_blueprint", None)
        if pre_blueprint is not None:
            type.__delattr__(cls, "_pre_blueprint")
            return pre_blueprint, pre_blueprint.root, [], []

        own_root, history_default_attrs = read_body_blueprint(
            state_id="__root__",
            attrs=cleaned_attrs,
            scope=scope,
            nested=False,
            name=cls.__name__,
        )
        ancestors = _collect_mro_ancestors(cls)
        blueprint = merge_mro_blueprints(
            ancestors,
            cls,
            own_root,
            name=cls.__name__,
            start_configuration_values=tuple(getattr(cls, "start_configuration_values", ())),
            validate_disconnected_states=cls.validate_disconnected_states,
            validate_trap_states=cls.validate_trap_states,
            validate_final_reachability=cls.validate_final_reachability,
            validate_callback_name_conflicts=cls.validate_callback_name_conflicts,
            allow_empty_regions=bool(getattr(cls, "allow_empty_regions", False)),
        )
        clash_blueprints = [
            *_direct_plain_mixin_blueprints(cls, ancestors),
            own_root,
        ]
        return blueprint, own_root, history_default_attrs, clash_blueprints

    def _apply_compiled_blueprint(
        cls,
        blueprint: StateChartBlueprint,
        own_root: StateBlueprint,
        attrs: dict[str, Any],
        history_default_attrs: list[str],
        *,
        check_names: bool = True,
    ) -> None:
        compiled = compile_blueprint(blueprint, owner_cls=cls)

        if history_default_attrs:
            cls._strip_shadowed_body_attrs(history_default_attrs)

        set_attr = type.__setattr__
        set_attr(cls, "name", cls.__name__)
        set_attr(cls, "id", cls.__name__.lower())
        set_attr(cls, "__blueprint__", blueprint)
        set_attr(cls, "__own_blueprint__", own_root)
        set_attr(cls, "_root_state", compiled.root)
        set_attr(cls, "states", compiled.states)
        set_attr(cls, "states_map", compiled.states_map)
        set_attr(cls, "_state_aliases", compiled.state_aliases)
        set_attr(cls, "_events", compiled.events)
        set_attr(cls, "initial_state", compiled.initial_state)
        set_attr(cls, "final_states", compiled.final_states)
        set_attr(cls, "_abstract", compiled.abstract)
        set_attr(cls, "_scoped_specs", {})
        set_attr(cls, "_ambiguous_callback_names", compiled.ambiguous_callback_names)

        cls._publish_states(compiled)
        cls._publish_events(compiled, attrs)

        if compiled.abstract:
            set_attr(cls, "_protected_attrs", _CALLBACK_SKIP_ATTRS)
            set_attr(cls, "_compiled", compiled)
            return

        set_attr(cls, "_protected_attrs", _CALLBACK_SKIP_ATTRS | compiled.states._states.keys())

        if compiled.nested_methods:
            all_state_ids = {s.id for s in compiled.states_map.values()}
            scoped_by_state = cls._unpack_nested_methods(compiled.nested_methods, all_state_ids)
            if scoped_by_state:
                set_attr(
                    cls,
                    "_scoped_specs",
                    _build_scoped_specs(
                        compiled.root, compiled.transition_owners, scoped_by_state
                    ),
                )
        if check_names and compiled.ambiguous_callback_names:
            defined = {
                name
                for name in compiled.ambiguous_callback_names
                if is_convention_callable(getattr(cls, name, None))
            }
            if cls._scoped_specs:
                defined |= scoped_ambiguous_callback_names(compiled.root, cls._scoped_specs)
            check_callback_names(cls.__name__, defined, stacklevel=3)
        cls._expand_docstring()
        set_attr(cls, "_compiled", compiled)

    def _class_has_callbacks(cls) -> bool:
        has_cb: "bool | None" = cls.__dict__.get("_has_class_callbacks")
        if has_cb is not None:
            return has_cb
        if cls._may_have_class_callbacks():
            cls._build_callback_index()
            return cls._has_class_callbacks
        type.__setattr__(cls, "_has_class_callbacks", False)
        return False

    def _may_have_class_callbacks(cls) -> bool:
        if cls.__dir__ is not object.__dir__:
            return True
        if cls._scoped_specs or cls._compiled.has_inline_callbacks:
            return True
        protected = cls._protected_attrs
        for base in cls.__mro__:
            if base is object or base.__module__ in ("typing", "statemachine.statemachine"):
                continue
            for key in tuple(base.__dict__):
                if key not in protected and key.startswith(_CONVENTION_PREFIXES):
                    return True
        return False

    def _snapshot_mro_attrs(cls) -> frozenset[str]:
        return frozenset().union(*(tuple(c.__dict__) for c in cls.__mro__))

    def _get_mro_attrs(cls) -> frozenset[str]:
        cached: "frozenset[str] | None" = cls.__dict__.get("_cached_mro_attrs")
        if cached is not None:
            return cached
        mro_attrs = cls._snapshot_mro_attrs()
        type.__setattr__(cls, "_cached_mro_attrs", mro_attrs)
        return mro_attrs

    def _build_callback_index(cls) -> None:
        with _CALLBACK_INDEX_LOCK:
            if "_all_conventional_names" in cls.__dict__:
                return
            non_convention: list[tuple[Any, Any, str]] = []
            by_convention: dict[str, list[tuple[int, Any, str]]] = {}
            order_idx = 0
            nodes: list[tuple[Any, CallbackSpecList]] = [(cls, cls._specs)]
            for visited in iterate_root_states_and_transitions(cls._root_state):
                nodes.append((visited, visited._specs))

            group_names = _GROUP_NAMES
            for owner, specs in nodes:
                specs_suffix = f"@{specs._uid}"
                for spec in specs.items:
                    executor_key = f"{group_names[spec.group]}{specs_suffix}"
                    if spec.is_convention:
                        by_convention.setdefault(spec.func, []).append(
                            (order_idx, spec, executor_key)
                        )
                    else:
                        non_convention.append((owner, spec, executor_key))
                    order_idx += 1

            non_conv_tuple = tuple(non_convention)
            specs_by_conv = {k: tuple(v) for k, v in by_convention.items()}
            all_conv_names = frozenset(by_convention.keys())

            type.__setattr__(cls, "_non_convention_specs", non_conv_tuple)
            type.__setattr__(cls, "_specs_by_convention", specs_by_conv)
            cls._refresh_mro_attrs_cache(all_conv_names)
            type.__setattr__(cls, "_all_conventional_names", all_conv_names)

    def _refresh_mro_attrs_cache(cls, conventional_names: "frozenset[str] | None" = None) -> None:
        mro_attrs = cls._snapshot_mro_attrs()
        type.__setattr__(cls, "_cached_mro_attrs", mro_attrs)
        conv_names = (
            cls._all_conventional_names if conventional_names is None else conventional_names
        )
        has_cbs = bool(
            cls.__dir__ is not object.__dir__
            or cls._non_convention_specs
            or cls._scoped_specs
            or ((mro_attrs - cls._protected_attrs) & conv_names)
        )
        type.__setattr__(cls, "_has_class_callbacks", has_cbs)

    def _invalidate_mro_attrs_cache(cls) -> None:
        if "_cached_mro_attrs" in cls.__dict__:
            type.__delattr__(cls, "_cached_mro_attrs")
        type.__setattr__(cls, "_has_class_callbacks", True)
        sub: Any
        for sub in cls.__subclasses__():
            sub._invalidate_mro_attrs_cache()

    def __setattr__(cls, name: str, value: Any) -> None:
        super().__setattr__(name, value)
        if name not in _INTERNAL_METADATA_ATTRS and "_compiled" in cls.__dict__:
            cls._invalidate_mro_attrs_cache()

    def __delattr__(cls, name: str, /) -> None:
        super().__delattr__(name)
        cls._invalidate_mro_attrs_cache()

    def _strip_shadowed_body_attrs(cls, history_default_attrs: list[str]) -> None:
        for attr_name in history_default_attrs:
            if attr_name in cls.__dict__:
                type.__delattr__(cls, attr_name)

    def _publish_states(cls, compiled: CompiledStateChart) -> None:
        set_attr = type.__setattr__
        for state in compiled.states._states.values():
            if state._id not in _PROTECTED_API_ATTRS:
                set_attr(cls, state._id, state)
        if compiled.root.history:
            for hist in compiled.root.history:
                if hist._id not in _PROTECTED_API_ATTRS:
                    set_attr(cls, hist._id, hist)
        if compiled.state_aliases:
            for alias, state in compiled.state_aliases.items():
                if alias not in _PROTECTED_API_ATTRS:
                    set_attr(cls, alias, state)

    def _validate_nested_event_alias(
        cls, alias: str, top_state_ids: "set[str] | tuple[str, ...]", attrs: dict[str, Any]
    ) -> None:
        existing = cls.__dict__.get(alias)
        if alias in top_state_ids or (
            existing is not None and not isinstance(existing, Event) and alias in attrs
        ):
            raise InvalidDefinition(
                _(
                    "Event alias '{}' in a nested state clashes with '{}' in '{}'. "
                    "Rename one of them."
                ).format(alias, alias, cls.__name__)
            )

    def _publish_events(cls, compiled: CompiledStateChart, attrs: dict[str, Any]) -> None:
        set_attr = type.__setattr__
        for event_id, event in compiled.events.items():
            if event_id not in _PROTECTED_API_ATTRS:
                set_attr(cls, event_id, event)

        if not compiled.event_aliases:
            return

        top_state_ids: "set[str] | tuple[str, ...]" = (
            (compiled.states._states.keys() | {h.id for h in compiled.root.history})
            if compiled.nested_event_aliases
            else ()
        )

        for alias, event in compiled.event_aliases.items():
            if alias in _PROTECTED_API_ATTRS or alias in compiled.events:
                continue
            if alias in compiled.nested_event_aliases:
                cls._validate_nested_event_alias(alias, top_state_ids, attrs)
            set_attr(cls, alias, event)

    def _unpack_nested_methods(
        cls,
        nested_methods: list[tuple[State, str, Any]],
        all_state_ids: set[str],
    ) -> dict[int, dict[str, Any]]:
        grouped: dict[str, list[tuple[State, Any]]] = {}
        for state, attr_name, func in nested_methods:
            grouped.setdefault(attr_name, []).append((state, func))

        scoped_by_state: dict[int, dict[str, Any]] = {}
        for attr_name, entries in grouped.items():
            mro_winner, winner_val = _mro_owner(cls, attr_name)
            own_existing = cls.__dict__.get(attr_name, _MISSING)
            attr_blocked = attr_name in _PROTECTED_API_ATTRS or attr_name in all_state_ids

            unpacked_ancestors = False
            remaining: list[tuple[State, Any]] = []
            for state, func in entries:
                if own_existing is not _MISSING and same_callable(func, own_existing):
                    continue
                origin = _ancestor_unpack_owner(cls, attr_name, func)
                if (
                    origin is not None
                    and not attr_blocked
                    and mro_winner is not None
                    and issubclass(mro_winner, origin)
                    and not is_statechart_declaration(winner_val)
                ):
                    unpacked_ancestors = True
                    continue
                remaining.append((state, func))

            if not remaining:
                continue

            collides = (
                attr_blocked
                or own_existing is not _MISSING
                or unpacked_ancestors
                or _has_ancestor_statechart_attr(cls, attr_name)
                or not all(same_callable(f, remaining[0][1]) for _, f in remaining[1:])
            )
            if collides:
                for state, func in remaining:
                    scoped_by_state.setdefault(id(state), {})[attr_name] = func
            else:
                type.__setattr__(cls, attr_name, remaining[0][1])

        return scoped_by_state

    def _warn_name_clashes(cls, blueprints: list[StateBlueprint]) -> None:
        state_aliases = cls._state_aliases
        for kind, attr_name, target_id in _collect_protected_clashes(blueprints):
            if kind == "Event":
                hint = f"trigger it via `sm.send({target_id!r})`"
            elif kind == "State":
                hint = f"access it via `sm.states[{target_id!r}]`"
            elif kind == "State alias" and attr_name in state_aliases:
                resolved_id = state_aliases[attr_name].id
                kind = "State"
                hint = f"access it via `sm.states[{resolved_id!r}]`"
            else:
                hint = "rename it or reference it directly"
            warnings.warn(
                _(
                    "{kind} '{attr}' in '{cls_name}' shares a name with a protected "
                    "StateChart API attribute and will not overwrite it; {hint} (or rename it)."
                ).format(kind=kind, attr=attr_name, cls_name=cls.__name__, hint=hint),
                NameClashWarning,
                stacklevel=3,
            )

    @staticmethod
    def _warn_deprecated_attributes(bases: tuple[type], attrs: dict[str, Any]) -> None:
        if "enable_self_transition_entries" in attrs and any(
            isinstance(base, StateMachineMetaclass) for base in bases
        ):
            warnings.warn(
                "`enable_self_transition_entries` is deprecated and has no effect since 3.3.0. "
                "Use `internal=True` for a self-transition that skips exit and entry actions.",
                DeprecationWarning,
                stacklevel=3,
            )

    _STATECHART_RE = re.compile(r"\{statechart:(\w+)\}")

    def _expand_docstring(cls) -> None:
        """Replace ``{statechart:FORMAT}`` placeholders in the class docstring."""
        doc = cls.__doc__
        if not doc or "{statechart:" not in doc or not cls._STATECHART_RE.search(doc):
            return

        from .contrib.diagram.formatter import formatter

        def _replace(match: "re.Match[str]") -> str:
            fmt = match.group(1)
            rendered = formatter.render(cls, fmt)  # type: ignore[arg-type]

            line_start = doc.rfind("\n", 0, match.start())
            if line_start == -1:
                indent = ""
            else:
                indent_match = re.match(r"[ \t]*", doc[line_start + 1 : match.start()])
                indent = indent_match.group() if indent_match else ""

            if indent:
                lines = rendered.split("\n")
                rendered = lines[0] + "\n" + "\n".join(indent + line for line in lines[1:])

            return rendered

        cls.__doc__ = cls._STATECHART_RE.sub(_replace, doc)

    def __format__(cls, fmt: str) -> str:
        from .contrib.diagram.formatter import formatter

        return formatter.render(cls, fmt)  # type: ignore[arg-type]

    def _collect_class_listeners(cls, attrs: dict[str, Any], bases: tuple[type]):
        """Collect class-level listener declarations from attrs and MRO.

        Listeners declared on parent classes are prepended (MRO order),
        unless the child sets ``listeners_inherit = False``.
        """
        class_listeners: list[Any] = []
        raw_inherit = attrs.get("listeners_inherit", True)
        inherit = True if is_statechart_declaration(raw_inherit) else raw_inherit
        if inherit:
            for base in reversed(bases):
                base_listeners = getattr(base, "_class_listeners", None)
                if base_listeners:
                    class_listeners.extend(base_listeners)
        listeners = attrs.get("listeners")
        if listeners and not is_statechart_declaration(listeners):
            for entry in listeners:
                if entry is None or isinstance(entry, (str, int, float, bool)):
                    raise InvalidDefinition(
                        _(
                            "Invalid entry in 'listeners': {!r}. "
                            "Expected a class, callable, or listener instance."
                        ).format(entry)
                    )
                class_listeners.append(entry)
        cls._class_listeners: list[Any] = class_listeners

    @property
    def events(self):
        return list(self._events.values())


def _merge_scope_methods(
    state: State, scoped_by_state: dict[int, dict[str, Any]]
) -> dict[str, Any]:
    merged: dict[str, Any] = {}
    cur: "State | None" = state
    while cur is not None and not cur._is_root:
        own = scoped_by_state.get(id(cur))
        if own:
            for name, func in own.items():
                merged.setdefault(name, func)
        cur = cur._parent
    return merged


def _resolve_state_scope(
    state: "State | None",
    scoped_by_state: dict[int, dict[str, Any]],
    merged_cache: dict[int, tuple[str, dict[str, Any]]],
) -> "tuple[str, dict[str, Any]] | None":
    while state is not None and not state._is_root:
        if id(state) in scoped_by_state:
            break
        state = state._parent
    if state is None or state._is_root:
        return None

    sid = id(state)
    if sid not in merged_cache:
        merged_cache[sid] = (str(sid), _merge_scope_methods(state, scoped_by_state))
    return merged_cache[sid]


def _build_scoped_specs(
    root: State,
    transition_owners: dict[int, State],
    scoped_by_state: dict[int, dict[str, Any]],
) -> dict[int, tuple[str, dict[str, Any]]]:
    merged_cache: dict[int, tuple[str, dict[str, Any]]] = {}
    result: dict[int, tuple[str, dict[str, Any]]] = {}
    for visited in iterate_root_states_and_transitions(root):
        spec_id = visited._specs._uid
        owner = visited if isinstance(visited, State) else transition_owners.get(spec_id)
        scope = _resolve_state_scope(owner, scoped_by_state, merged_cache)
        if scope is not None:
            result[spec_id] = scope
    return result


def same_callable(func: Any, other: Any) -> bool:
    return type(func) is type(other) and func == other


def _mro_owner(cls: type, attr_name: str) -> tuple["type | None", Any]:
    for base in cls.__mro__:
        if attr_name in base.__dict__:
            return base, base.__dict__[attr_name]
    return None, _MISSING


def _ancestor_unpack_owner(cls: type, attr_name: str, func: Any) -> "type | None":
    for base in cls.__mro__[1:]:
        if isinstance(base, StateMachineMetaclass) and same_callable(
            func, base.__dict__.get(attr_name)
        ):
            return base
    return None


def _has_ancestor_statechart_attr(cls: type, attr_name: str) -> bool:
    return any(
        attr_name in base.__dict__
        for base in cls.__mro__[1:]
        if isinstance(base, StateMachineMetaclass)
    )


def _direct_plain_mixin_blueprints(
    cls: type, ancestors: list[tuple[type, StateBlueprint]]
) -> list[StateBlueprint]:
    sc_bases = [b for b in cls.__mro__[1:] if isinstance(b, StateMachineMetaclass)]
    return [
        bp
        for base, bp in ancestors
        if not isinstance(base, StateMachineMetaclass)
        and not any(issubclass(sc_base, base) for sc_base in sc_bases)
    ]


def _record_clash(
    kind: str,
    attr_name: str,
    target_id: "str | None",
    seen: set[tuple[str, str]],
    clashes: list[tuple[str, str, "str | None"]],
) -> None:
    key = (kind, attr_name)
    if key not in seen:
        seen.add(key)
        clashes.append((kind, attr_name, target_id))


def _has_nested_declarations(st: StateBlueprint) -> bool:
    return bool(st.states or st.state_aliases or st.events or st.event_aliases or st.transitions)


def _walk_protected_event_clashes(
    node: StateBlueprint,
    seen: set[tuple[str, str]],
    clashes: list[tuple[str, str, "str | None"]],
) -> None:
    protected = _PROTECTED_API_ATTRS
    for ev in node.events:
        if ev.id in protected:
            _record_clash("Event", ev.id, ev.id, seen, clashes)
    for alias, eid in node.event_aliases:
        if alias in protected:
            _record_clash("Event", alias, eid, seen, clashes)
    for t in node.transitions:
        for eid in t.events:
            if eid in protected:
                _record_clash("Event", eid, eid, seen, clashes)


def _walk_protected_clashes(
    node: StateBlueprint,
    *,
    is_root: bool,
    seen: set[tuple[str, str]],
    clashes: list[tuple[str, str, "str | None"]],
) -> None:
    protected = _PROTECTED_API_ATTRS
    for st in node.states:
        sid = st.id
        if not st.from_enum and sid in protected:
            _record_clash("State", sid, sid, seen, clashes)
        if _has_nested_declarations(st):
            _walk_protected_clashes(st, is_root=False, seen=seen, clashes=clashes)
    if is_root:
        for hist in node.history:
            if hist.id in protected:
                _record_clash("History state", hist.id, None, seen, clashes)
    for alias, _ref in node.state_aliases:
        if alias in protected:
            _record_clash("State alias", alias, None, seen, clashes)
    _walk_protected_event_clashes(node, seen, clashes)


def _collect_protected_clashes(
    blueprints: list[StateBlueprint],
) -> list[tuple[str, str, "str | None"]]:
    clashes: list[tuple[str, str, str | None]] = []
    seen: set[tuple[str, str]] = set()
    for bp in blueprints:
        _walk_protected_clashes(bp, is_root=True, seen=seen, clashes=clashes)
    return clashes
