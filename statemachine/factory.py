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
from .compiler import CompiledStateChart
from .compiler import compile_blueprint
from .compiler import same_callable
from .event import Event
from .exceptions import InvalidDefinition
from .exceptions import NameClashWarning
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
        "_has_scoped_methods",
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

        blueprint, own_root, history_default_attrs, is_python_class_body = cls._resolve_blueprint(
            cleaned_attrs, scope, rebuilt_bp, rebuilt_own
        )
        cls._apply_compiled_blueprint(blueprint, own_root, cleaned_attrs, history_default_attrs)
        if is_python_class_body:
            cls._warn_name_clashes(own_root)

    def _resolve_blueprint(
        cls,
        cleaned_attrs: dict[str, Any],
        scope: Any,
        rebuilt_bp: "StateChartBlueprint | None",
        rebuilt_own: "StateBlueprint | None",
    ) -> tuple[StateChartBlueprint, StateBlueprint, list[str], bool]:
        if rebuilt_bp is not None:
            return rebuilt_bp, rebuilt_own or rebuilt_bp.root, [], False

        pre_blueprint: "StateChartBlueprint | None" = cleaned_attrs.pop("_pre_blueprint", None)
        if pre_blueprint is not None:
            delattr(cls, "_pre_blueprint")
            return pre_blueprint, pre_blueprint.root, [], False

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
        return blueprint, own_root, history_default_attrs, True

    def _apply_compiled_blueprint(
        cls,
        blueprint: StateChartBlueprint,
        own_root: StateBlueprint,
        attrs: dict[str, Any],
        history_default_attrs: list[str],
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
        cls._has_scoped_methods = False

        cls._publish_states(compiled)
        cls._publish_events(compiled, attrs)

        if compiled.abstract:
            cls._protected_attrs = _CALLBACK_SKIP_ATTRS
            return

        cls._protected_attrs = _CALLBACK_SKIP_ATTRS | cls.states._states.keys()

        if compiled.nested_methods:
            all_state_ids = {s.id for s in compiled.states_map.values()}
            cls._has_scoped_methods = cls._unpack_nested_methods(
                compiled.nested_methods, all_state_ids
            )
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
        all_state_ids: set[str],
    ) -> bool:
        grouped: dict[str, list[tuple[State, Any]]] = {}
        for state, attr_name, func in nested_methods:
            grouped.setdefault(attr_name, []).append((state, func))

        has_scoped = False
        for attr_name, entries in grouped.items():
            unpacked_ancestors = [
                (s, f) for s, f in entries if _was_unpacked_on_ancestor(cls, attr_name, f)
            ]
            remaining = [
                (s, f) for s, f in entries if not _was_unpacked_on_ancestor(cls, attr_name, f)
            ]
            if not remaining:
                continue

            own_existing = cls.__dict__.get(attr_name)
            if own_existing is not None:
                remaining = [(s, f) for s, f in remaining if not same_callable(f, own_existing)]
                if not remaining:
                    continue

            collides = (
                attr_name in _PROTECTED_API_ATTRS
                or attr_name in all_state_ids
                or own_existing is not None
                or bool(unpacked_ancestors)
                or _has_ancestor_statechart_attr(cls, attr_name)
                or not all(same_callable(f, remaining[0][1]) for _, f in remaining[1:])
            )
            if collides:
                for state, func in remaining:
                    if state._scoped_methods is None:
                        state._scoped_methods = {}
                    state._scoped_methods[attr_name] = func
                has_scoped = True
            else:
                setattr(cls, attr_name, remaining[0][1])

        return has_scoped

    def _warn_name_clashes(cls, own_root: StateBlueprint) -> None:
        for kind, attr_name in _collect_protected_clashes(own_root):
            if kind == "Event":
                hint = f"trigger it via `sm.send({attr_name!r})`"
            elif kind == "State":
                hint = f"access it via `sm.states[{attr_name!r}]`"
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


def _was_unpacked_on_ancestor(cls: type, attr_name: str, func: Any) -> bool:
    return any(
        same_callable(func, base.__dict__.get(attr_name))
        for base in cls.__mro__[1:]
        if isinstance(base, StateMachineMetaclass)
    )


def _has_ancestor_statechart_attr(cls: type, attr_name: str) -> bool:
    return any(
        attr_name in base.__dict__
        for base in cls.__mro__[1:]
        if isinstance(base, StateMachineMetaclass)
    )


def _iter_blueprint_declarations(node: StateBlueprint):
    for st in node.states:
        if not st.from_enum:
            yield ("State", st.id)
        yield from _iter_blueprint_declarations(st)
    for hist in node.history:
        yield ("History state", hist.id)
    for alias, _ref in node.state_aliases:
        yield ("State", alias)
    for ev in node.events:
        yield ("Event", ev.id)
    for alias, _eid in node.event_aliases:
        yield ("Event", alias)
    for t in node.transitions:
        for eid in t.events:
            yield ("Event", eid)


def _collect_protected_clashes(bp: StateBlueprint) -> list[tuple[str, str]]:
    clashes: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for entry in _iter_blueprint_declarations(bp):
        if entry[1] in _PROTECTED_API_ATTRS and entry not in seen:
            seen.add(entry)
            clashes.append(entry)
    return clashes
