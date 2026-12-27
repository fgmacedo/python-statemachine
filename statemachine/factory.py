import re
import warnings
from typing import Any
from typing import Generic

from . import registry
from .blueprint import StateBlueprint
from .blueprint import StateChartBlueprint
from .blueprint import has_statechart_declarations
from .blueprint import merge_mro_blueprints
from .blueprint import pop_body_scope
from .blueprint import push_body_scope
from .blueprint import read_body_blueprint
from .callbacks import CallbackGroup
from .callbacks import CallbackPriority
from .callbacks import CallbackSpecList
from .callbacks import is_unbounded_reference
from .compiler import CompiledStateChart
from .compiler import can_store_apart
from .compiler import compile_blueprint
from .compiler import names_resolved_by_name
from .compiler import same_callable
from .event import Event
from .exceptions import InvalidDefinition
from .i18n import _
from .state import State
from .states import States
from .transition import Transition
from .transition_list import TransitionList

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
    }
)

_CALLBACK_SKIP_ATTRS: frozenset[str] = _INTERNAL_METADATA_ATTRS | {
    "model",
    "state_field",
    "start_value",
    "send",
}

_PROTECTED_API_ATTRS: frozenset[str] = _CALLBACK_SKIP_ATTRS | {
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
}

_REBUILT_INTERNAL_KEYS: frozenset[str] = _INTERNAL_METADATA_ATTRS


def root_state(cls: "StateMachineMetaclass") -> State:
    """Return the internal root compound state owning the top-level states of ``cls``."""
    return cls._root_state


def _extract_rebuilt_attrs(
    attrs: dict[str, Any],
) -> tuple[dict[str, Any], "StateChartBlueprint | None", "StateBlueprint | None"]:
    """Handle class decorators like ``@dataclass(slots=True)`` that rebuild a class from
    its ``__dict__``, stripping compiled metadata so it is recompiled cleanly."""
    rebuilt_bp = attrs.get("__blueprint__")
    rebuilt_own = attrs.get("__own_blueprint__")
    if isinstance(rebuilt_bp, StateChartBlueprint):
        cleaned = {
            k: v
            for k, v in attrs.items()
            if k not in _REBUILT_INTERNAL_KEYS and not getattr(v, "_is_root", False)
        }
        return cleaned, rebuilt_bp, rebuilt_own
    return attrs, None, None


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

    @classmethod
    def __prepare__(mcs, _name, _bases, /, **kwargs):  # type: ignore[override]
        return push_body_scope()

    def __new__(mcs, name: str, bases: tuple[type], attrs: dict[str, Any]):
        shadowed = _PROTECTED_API_ATTRS & attrs.keys()
        if shadowed:
            class_attrs = {
                k: v
                for k, v in attrs.items()
                if not (
                    k in shadowed
                    and (
                        isinstance(v, (State, States, Event, Transition, TransitionList))
                        or getattr(v, "is_event", False)
                    )
                )
            }
            return super().__new__(mcs, name, bases, class_attrs)
        return super().__new__(mcs, name, bases, attrs)

    def __init__(
        cls,
        name: str,
        bases: tuple[type],
        attrs: dict[str, Any],
    ) -> None:
        scope = pop_body_scope(attrs)
        cleaned_attrs, rebuilt_bp, rebuilt_own = _extract_rebuilt_attrs(attrs)
        super().__init__(name, bases, attrs)
        registry.register(cls)

        cls._specs = CallbackSpecList()
        cls._specs._add_convention(
            "prepare_event", CallbackGroup.PREPARE, CallbackPriority.GENERIC
        )
        cls._warn_deprecated_attributes(bases, cleaned_attrs)
        cls._collect_class_listeners(cleaned_attrs, bases)

        blueprint, own_root, history_default_attrs, ancestors = cls._resolve_blueprint(
            cleaned_attrs, scope, rebuilt_bp, rebuilt_own
        )
        cls._apply_compiled_blueprint(
            blueprint, own_root, cleaned_attrs, history_default_attrs, ancestors
        )

    def _resolve_blueprint(
        cls,
        cleaned_attrs: dict[str, Any],
        scope: Any,
        rebuilt_bp: "StateChartBlueprint | None",
        rebuilt_own: "StateBlueprint | None",
    ) -> tuple[StateChartBlueprint, StateBlueprint, list[str], list[tuple[type, StateBlueprint]]]:
        if rebuilt_bp is not None:
            return rebuilt_bp, rebuilt_own or rebuilt_bp.root, [], []

        pre_blueprint: "StateChartBlueprint | None" = cleaned_attrs.pop("_pre_blueprint", None)
        if pre_blueprint is not None:
            delattr(cls, "_pre_blueprint")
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
        )
        return blueprint, own_root, history_default_attrs, ancestors

    def _apply_compiled_blueprint(
        cls,
        blueprint: StateChartBlueprint,
        own_root: StateBlueprint,
        attrs: dict[str, Any],
        history_default_attrs: list[str],
        ancestors: list[tuple[type, StateBlueprint]],
    ) -> None:
        compiled = compile_blueprint(blueprint, owner_cls=cls)

        # Strip user-declared shadows of protected library API names and history-default attrs
        # BEFORE binding compiled metadata onto `cls` (prevents deleting freshly set metadata).
        cls._strip_shadowed_body_attrs(history_default_attrs)

        cls.name = cls.__name__
        cls.id = cls.name.lower()
        cls.__blueprint__ = blueprint
        cls.__own_blueprint__ = own_root
        cls._root_state = compiled.root
        cls.states = compiled.states
        cls.states_map = compiled.states_map
        cls._state_aliases = compiled.state_aliases
        cls._events = compiled.events
        cls.initial_state = compiled.initial_state
        cls.final_states = compiled.final_states
        cls._abstract = compiled.abstract

        cls._publish_states(compiled)
        cls._publish_events(compiled, attrs)

        if compiled.abstract:
            cls._protected_attrs = _CALLBACK_SKIP_ATTRS
            return

        cls._protected_attrs = _CALLBACK_SKIP_ATTRS | cls.states._states.keys()

        if compiled.nested_methods:
            inherited_nested = _collect_inherited_nested_callables(ancestors)
            cls._unpack_nested_methods(compiled.nested_methods, attrs, inherited_nested)
        cls._expand_docstring()

    def _strip_shadowed_body_attrs(cls, history_default_attrs: list[str]) -> None:
        for attr_name in history_default_attrs:
            if attr_name in cls.__dict__:
                delattr(cls, attr_name)

    def _publish_states(cls, compiled: CompiledStateChart) -> None:
        for state in compiled.states:
            if state.id not in _PROTECTED_API_ATTRS:
                setattr(cls, state.id, state)
        if compiled.root.history:
            for hist in compiled.root.history:
                if hist.id not in _PROTECTED_API_ATTRS:
                    setattr(cls, hist.id, hist)
        if compiled.state_aliases:
            for alias, state in compiled.state_aliases.items():
                if alias not in _PROTECTED_API_ATTRS:
                    setattr(cls, alias, state)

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
        for event_id, event in compiled.events.items():
            if event_id not in _PROTECTED_API_ATTRS:
                setattr(cls, event_id, event)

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
            setattr(cls, alias, event)

    def _unpack_nested_methods(
        cls,
        nested_methods: list[tuple[State, str, Any]],
        attrs: dict[str, Any],
        inherited_nested: dict[str, list[tuple[str, Any]]],
    ) -> None:
        claims = _collect_own_nested_claims(nested_methods, inherited_nested)
        if not claims:
            return

        resolved_by_name = names_resolved_by_name(cls._specs, cls._root_state)
        for attr_name, owners in claims.items():
            existing = cls.__dict__.get(attr_name)
            owners = [(s, f) for s, f in owners if not same_callable(f, existing)]
            if not owners:
                continue
            cls._unpack_single_nested_claim(
                attr_name, existing, owners, attrs, inherited_nested, resolved_by_name
            )

    def _unpack_single_nested_claim(
        cls,
        attr_name: str,
        existing: Any,
        owners: list[tuple[State, Any]],
        attrs: dict[str, Any],
        inherited_nested: dict[str, list[tuple[str, Any]]],
        resolved_by_name: set[str],
    ) -> None:
        if existing is None and _handled_inherited_nested_clash(
            attr_name, owners, inherited_nested, resolved_by_name
        ):
            return
        all_decorated = all(is_unbounded_reference(f) for _, f in owners)
        if attr_name in _PROTECTED_API_ATTRS:
            if all_decorated and attr_name not in resolved_by_name:
                return
            cls._raise_callback_collision(attr_name, getattr(cls, attr_name, None), owners, attrs)
        if existing is None:
            if (
                all_decorated
                and attr_name in resolved_by_name
                and _lookup_inherited_attr(cls, attr_name) is not None
            ):
                return
            if len(owners) == 1:
                setattr(cls, attr_name, owners[0][1])
                return
        if attr_name in resolved_by_name or not can_store_apart(existing, owners):
            cls._raise_callback_collision(attr_name, existing, owners, attrs)

    def _raise_callback_collision(
        cls,
        attr_name: str,
        existing: Any,
        owners: list[tuple[State, Any]],
        attrs: dict[str, Any],
    ):
        class_body_names = set(attrs)
        class_body_names.update(
            value.attr_name for value in attrs.values() if getattr(value, "attr_name", None)
        )
        state, func = owners[0]
        if existing is None:
            conflict = _("is declared in both the '{}' and the '{}' state bodies").format(
                state.id, owners[1][0].id
            )
        elif isinstance(existing, Event):
            conflict = _("in the '{}' state body clashes with the event '{}'").format(
                state.id, existing.id
            )
        elif attr_name in class_body_names:
            conflict = _("is declared in both the '{}' state body and the '{}' class body").format(
                state.id, cls.__name__
            )
        else:
            conflict = _("in the '{}' state body clashes with the '{}' attribute of '{}'").format(
                state.id, attr_name, cls.__name__
            )
        name = func.__name__ if getattr(func, "is_event", False) else attr_name
        raise InvalidDefinition(
            _(
                "Callback '{}' {}. Nested state bodies share the class namespace. "
                "Rename one of them."
            ).format(name, conflict)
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
        if not doc or not cls._STATECHART_RE.search(doc):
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
        if attrs.get("listeners_inherit", True):
            for base in reversed(bases):
                base_listeners = getattr(base, "_class_listeners", None)
                if base_listeners:
                    class_listeners.extend(base_listeners)
        listeners = attrs.get("listeners")
        if listeners:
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


def _collect_own_nested_claims(
    nested_methods: list[tuple[State, str, Any]],
    inherited_nested: dict[str, list[tuple[str, Any]]],
) -> dict[str, list[tuple[State, Any]]]:
    inherited_pairs = {
        (attr_name, id(func))
        for attr_name, entries in inherited_nested.items()
        for _owner_id, func in entries
    }
    claims: dict[str, list[tuple[State, Any]]] = {}
    for state, attr_name, func in nested_methods:
        if (attr_name, id(func)) in inherited_pairs:
            continue
        owners = claims.setdefault(attr_name, [])
        if not any(same_callable(func, other) for _, other in owners):
            owners.append((state, func))
    return claims


def _lookup_inherited_attr(cls: type, attr_name: str) -> Any:
    for base in cls.__mro__[1:]:
        if attr_name in base.__dict__:
            return base.__dict__[attr_name]
    return None


def _collect_inherited_nested_callables(
    ancestors: list[tuple[type, StateBlueprint]],
) -> dict[str, list[tuple[str, Any]]]:
    """Collect ``attr_name -> [(owner_state_id, func)]`` already unpacked on ancestor classes."""
    seen: dict[str, list[tuple[str, Any]]] = {}

    def _walk(bp: StateBlueprint) -> None:
        for child in bp.states:
            for attr_name, func in child.methods:
                entries = seen.setdefault(attr_name, [])
                if not any(id(f) == id(func) for _, f in entries):
                    entries.append((child.id, func))
            _walk(child)

    for _base, own_bp in ancestors:
        _walk(own_bp)
    return seen


def _handled_inherited_nested_clash(
    attr_name: str,
    owners: list[tuple[State, Any]],
    inherited_nested: dict[str, list[tuple[str, Any]]],
    resolved_by_name: set[str],
) -> bool:
    prior_nested = inherited_nested.get(attr_name)
    if not prior_nested:
        return False
    prior_owner_id, prior_func = prior_nested[0]
    if attr_name in resolved_by_name or not can_store_apart(prior_func, owners):
        state, _func = owners[0]
        raise InvalidDefinition(
            _(
                "Callback '{}' is declared in both the '{}' and the '{}' state "
                "bodies. Nested state bodies share the class namespace. "
                "Rename one of them."
            ).format(attr_name, prior_owner_id, state.id)
        )
    return True
