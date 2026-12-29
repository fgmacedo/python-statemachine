from itertools import count
from typing import TYPE_CHECKING
from typing import Any

from .callbacks import CallbackGroup
from .callbacks import CallbackPriority
from .callbacks import CallbackSpec
from .callbacks import CallbackSpecList
from .callbacks import SpecListGrouper
from .events import Events
from .exceptions import InvalidDefinition
from .i18n import _

if TYPE_CHECKING:
    from .statemachine import State


_transition_order_gen = count(1)
_next_transition_order = _transition_order_gen.__next__

_TRANSITION_GROUPERS: dict[str, CallbackGroup] = {
    "validators": CallbackGroup.VALIDATOR,
    "before": CallbackGroup.BEFORE,
    "on": CallbackGroup.ON,
    "after": CallbackGroup.AFTER,
    "cond": CallbackGroup.COND,
}


class Transition:
    """A transition holds reference to the source and target state.

    Args:
        source (State): The origin state of the transition.
        target: The target state(s) of the transition. Can be a single ``State``, a list of
            states (for multi-target transitions, e.g. SCXML parallel region entry), or ``None``
            (targetless transition).
        event (Optional[Union[str, List[str]]]): List of designators of events that trigger this
            transition. Can be either a list of strings, or a space-separated string list of event
            descriptors.
        internal (bool): Is the transition internal or external? An atomic source targeting
            itself is neither exited nor entered, and a compound source targeting a
            descendant stays active. A compound or parallel source targeting itself, or a
            parallel source targeting a descendant, is exited and re-entered, as in SCXML.
            Default ``False``.
        validators (Optional[Union[str, Callable, List[Callable]]]): The validation callbacks to
            be invoked before the transition is executed.
        cond (Optional[Union[str, Callable, List[Callable]]]): The condition callbacks to be
            invoked before the transition is executed that should evaluate to `True`.
        unless (Optional[Union[str, Callable, List[Callable]]]): The condition callbacks to be
            invoked if the `cond` is False before the transition is executed.
        on (Optional[Union[str, Callable, List[Callable]]]): The callbacks to be invoked
            when the transition is executed.
        before (Optional[Union[str, Callable, List[Callable]]]): The callbacks to be invoked
            before the transition is executed.
        after (Optional[Union[str, Callable, List[Callable]]]): The callbacks to be invoked
            after the transition is executed.
    """

    __slots__ = (
        "__weakref__",
        "source",
        "_targets",
        "internal",
        "initial",
        "is_self",
        "_events",
        "_specs",
        "_order",
        "validators",
        "before",
        "on",
        "after",
        "cond",
    )

    validators: SpecListGrouper
    before: SpecListGrouper
    on: SpecListGrouper
    after: SpecListGrouper
    cond: SpecListGrouper

    def __init__(
        self,
        source: "State",
        target: "State | list[State] | None" = None,
        event=None,
        internal=False,
        initial=False,
        validators=None,
        cond=None,
        unless=None,
        on=None,
        before=None,
        after=None,
    ):
        self.source = source
        if isinstance(target, list):
            self._targets: "list[State]" = target
        elif target is not None:
            self._targets = [target]
        else:
            self._targets = []
        self.internal = internal
        self.initial = initial
        first_target = self._targets[0] if self._targets else None
        self.is_self = first_target is source
        """Is the target state the same as the source state?"""

        if internal and not (
            self.is_self or (first_target and first_target.is_descendant(source))
        ):
            raise InvalidDefinition(
                _(
                    "Not a valid internal transition from source {source!r}, "
                    "target {target!r} should be self or a descendant."
                ).format(source=source, target=first_target)
            )

        if initial:
            if cond or unless or event or validators:
                raise InvalidDefinition(
                    _("Initial transitions should not have conditions or events.")
                )
            if before or after:
                raise InvalidDefinition(
                    _(
                        "Initial transitions do not support 'before' or 'after' callbacks; "
                        "use 'on'."
                    )
                )
            if internal:
                raise InvalidDefinition(_("Initial transitions cannot be marked internal."))

        self._events = Events() if event is None else Events().add(event)
        self._specs = CallbackSpecList()
        self._order: int = _next_transition_order()
        if (
            validators is not None
            or before is not None
            or on is not None
            or after is not None
            or cond is not None
            or unless is not None
        ):
            self._add_inline_callbacks(validators, before, on, after, cond, unless)

    def _add_inline_callbacks(self, validators, before, on, after, cond, unless) -> None:
        if validators is not None:
            self._specs.add(
                validators, group=CallbackGroup.VALIDATOR, priority=CallbackPriority.INLINE
            )
        if before is not None:
            self._specs.add(before, group=CallbackGroup.BEFORE, priority=CallbackPriority.INLINE)
        if on is not None:
            self._specs.add(on, group=CallbackGroup.ON, priority=CallbackPriority.INLINE)
        if after is not None:
            self._specs.add(after, group=CallbackGroup.AFTER, priority=CallbackPriority.INLINE)
        if cond is not None:
            self._specs.add(
                cond,
                group=CallbackGroup.COND,
                priority=CallbackPriority.INLINE,
                expected_value=True,
            )
        if unless is not None:
            self._specs.add(
                unless,
                group=CallbackGroup.COND,
                priority=CallbackPriority.INLINE,
                expected_value=False,
            )

    def __getattr__(self, name: str) -> Any:
        group = _TRANSITION_GROUPERS.get(name)
        if group is not None:
            grouper = self._specs.grouper(group)
            setattr(self, name, grouper)
            return grouper
        raise AttributeError(f"'{type(self).__name__}' object has no attribute '{name}'")

    @property
    def target(self) -> "State | None":
        """Primary target state (first target for multi-target transitions)."""
        return self._targets[0] if self._targets else None

    @property
    def targets(self) -> "list[State]":
        """All target states. For single-target transitions, returns a one-element list."""
        return self._targets

    @property
    def is_atomic_internal_self(self) -> bool:
        """Whether this is an ``internal=True`` self-transition on an atomic state, the only
        internal transition that exits and enters no state."""
        return self.internal and self.is_self and len(self._targets) == 1 and self.source.is_atomic

    def __repr__(self):
        return (
            f"{type(self).__name__}({self.source.name!r}, {self.target and self.target.name!r}, "
            f"event={self._events!r}, internal={self.internal!r}, initial={self.initial!r})"
        )

    def __str__(self):
        return f"transition {self.event!s} from {self.source!s} to {self.target!s}"

    def _setup(self):
        specs = self._specs
        if self.initial:
            specs._add_convention(
                f"on_init_{self.source.id}", CallbackGroup.ON, CallbackPriority.NAMING
            )
            return

        events = self._events._items
        if not specs.items and len(events) == 1 and events[0] != "transition":
            event = events[0]
            same_event_cond = event.is_same_event
            before_ev = f"before_{event}"
            on_ev = f"on_{event}"
            after_ev = f"after_{event}"
            specs._add_conventions_unchecked(
                (
                    CallbackSpec(
                        "before_transition",
                        CallbackGroup.BEFORE,
                        is_convention=True,
                        priority=CallbackPriority.GENERIC,
                    ),
                    CallbackSpec(
                        "on_transition",
                        CallbackGroup.ON,
                        is_convention=True,
                        priority=CallbackPriority.GENERIC,
                    ),
                    CallbackSpec(
                        before_ev,
                        CallbackGroup.BEFORE,
                        is_convention=True,
                        cond=same_event_cond,
                        priority=CallbackPriority.NAMING,
                    ),
                    CallbackSpec(
                        on_ev,
                        CallbackGroup.ON,
                        is_convention=True,
                        cond=same_event_cond,
                        priority=CallbackPriority.NAMING,
                    ),
                    CallbackSpec(
                        after_ev,
                        CallbackGroup.AFTER,
                        is_convention=True,
                        cond=same_event_cond,
                        priority=CallbackPriority.NAMING,
                    ),
                    CallbackSpec(
                        "after_transition",
                        CallbackGroup.AFTER,
                        is_convention=True,
                        priority=CallbackPriority.AFTER,
                    ),
                ),
                (
                    "before_transition",
                    "on_transition",
                    before_ev,
                    on_ev,
                    after_ev,
                    "after_transition",
                ),
            )
            return

        add = specs._add_convention
        add("before_transition", CallbackGroup.BEFORE, CallbackPriority.GENERIC)
        add("on_transition", CallbackGroup.ON, CallbackPriority.GENERIC)

        for event in events:
            same_event_cond = event.is_same_event
            add(f"before_{event}", CallbackGroup.BEFORE, CallbackPriority.NAMING, same_event_cond)
            add(f"on_{event}", CallbackGroup.ON, CallbackPriority.NAMING, same_event_cond)
            add(f"after_{event}", CallbackGroup.AFTER, CallbackPriority.NAMING, same_event_cond)

        add("after_transition", CallbackGroup.AFTER, CallbackPriority.AFTER)

    def match(self, event: str):
        return self._events.match(event)

    @property
    def event(self):
        return str(self._events)

    @property
    def events(self):
        return self._events

    def add_event(self, value):
        self._events.add(value)

    @property
    def is_eventless(self):
        return self._events.is_empty
