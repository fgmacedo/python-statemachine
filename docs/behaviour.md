(behaviour)=
(statecharts)=

# Behaviour

```{seealso}
New to statecharts? See [](concepts.md) for an overview of how states,
transitions, events, and actions fit together.
```

`python-statemachine` runs a single engine whose execution semantics are
controlled by class-level attributes. Rather than locking you into one
specification, the library ships base classes as curated presets for the most
common models, and lets you override any flag independently to fit your use
case.

## Choosing a base class

The base classes share the same runtime engine and differ only in their default
class-level flags:

- {class}`~statemachine.statemachine.StateChart`: follows the
  [W3C SCXML specification](https://www.w3.org/TR/scxml/). Best default for
  general event-driven statecharts and workflows.
- {class}`~statemachine.statemachine.UMLStateMachine`: subclass of `StateChart`
  configured for [OMG UML 2.5](https://www.omg.org/spec/UML/2.5.1) /
  [PSSM 1.0](https://www.omg.org/spec/PSSM/1.0) execution semantics (empty
  regions without an initial state, region completion when targeting an
  enclosing composite, and direct exception propagation with no
  `error.execution` event).
- {class}`~statemachine.statemachine.StateMachine`: subclass of `StateChart`
  preserving pre-3.0 defaults (raising `TransitionNotAllowed` on unmatched
  events, atomic configuration updates, and direct exception propagation).

| Attribute | `StateChart` | `UMLStateMachine` | `StateMachine` | Behaviour |
|---|---|---|---|---|
| `allow_event_without_transition` | `True` | `True` | `False` | `True`: ignore unmatched events (SCXML & UML). `False`: raise `TransitionNotAllowed`. |
| `catch_errors_as_events` | `True` | `False` | `False` | `True`: dispatch callback exceptions as internal `error.execution` events (SCXML). `False`: propagate exceptions directly (UML & pre-3.0). |
| `atomic_configuration_update` | `False` | `False` | `True` | `False`: update {ref}`configuration <querying-configuration>` incrementally during exit/entry. `True`: update atomically after `on` callbacks. |
| `allow_empty_regions` | `False` | `True` | `False` | `False`: compound without an explicit initial defaults to its first child in document order (SCXML). `True`: leave region active and empty, emitting `done.state.<id>` (UML/PSSM). |
| `complete_on_enclosing_target` | `False` | `True` | `False` | `False`: transition from descendant to enclosing composite exits and re-enters the target (SCXML). `True`: exit only the source's region and emit `done.state.<region>` without re-entering (UML/PSSM). |


## Customizing behaviour

The base classes are starting points, not rigid boundaries. Start from the
preset closest to your domain and flip individual flags on your subclass
whenever your use case calls for it:

```py
>>> from statemachine import State, StateChart, UMLStateMachine

>>> class StrictChart(StateChart):
...     allow_event_without_transition = False
...     a = State(initial=True)
...     b = State(final=True)
...     go = a.to(b)

>>> StrictChart.allow_event_without_transition
False
>>> StrictChart.catch_errors_as_events
True

>>> class ResilientUMLWorkflow(UMLStateMachine):
...     catch_errors_as_events = True
...     a = State(initial=True)
...     b = State(final=True)
...     go = a.to(b)

>>> ResilientUMLWorkflow.allow_empty_regions
True
>>> ResilientUMLWorkflow.catch_errors_as_events
True

```

The same flags work in declarative YAML/JSON documents under top-level
`options:`, or via `base_class` and `options` on {func}`~statemachine.io.load`
(precedence: `base_class` < document `options` < loader `options`). This lets a
single service run machines with different behavioral profiles side by side
without code changes (see [](io/formats.md#options)).

```{note}
Declarative loading is safe by default: {func}`~statemachine.io.load` evaluates
expressions under a restricted AST allowlist and rejects `<script>` / arbitrary
Python unless you pass `trusted=True`. See [](io/security.md).
```


## Behavior flags

Each attribute below is demonstrated on the same base machine to show the
effect of changing it.

### `allow_event_without_transition`

Controls what happens when an event does not enable any transition in the
current configuration (including unknown event names).

- `True` (`StateChart`, `UMLStateMachine`): silently ignore unmatched events,
  as required by both W3C SCXML and UML 2.5 run-to-completion semantics.
- `False` (`StateMachine`): raise `TransitionNotAllowed`.

```py
>>> from statemachine.exceptions import TransitionNotAllowed

>>> class UnmatchedEventBase(StateChart):
...     idle = State(initial=True)
...     done = State(final=True)
...     finish = idle.to(done)

>>> sm_tolerant = UnmatchedEventBase()
>>> sm_tolerant.send("unknown_event")  # ignored when True
>>> sorted(sm_tolerant.configuration_values)
['idle']

>>> class StrictUnmatchedEvent(UnmatchedEventBase):
...     allow_event_without_transition = False

>>> sm_strict = StrictUnmatchedEvent()
>>> sm_strict.send("unknown_event")
Traceback (most recent call last):
    ...
statemachine.exceptions.TransitionNotAllowed: Can't unknown_event when in Idle.

```

```{seealso}
See {ref}`conditions` for how the engine selects transitions, and
{ref}`checking enabled events` to query which events are currently valid.
```


### `catch_errors_as_events`

Controls how runtime exceptions raised inside action callbacks (`enter`,
`exit`, transition `on`) and guards are handled.

- `True` (`StateChart`): catch exceptions at the block level and queue an
  internal `error.execution` event (W3C SCXML).
- `False` (`UMLStateMachine`, `StateMachine`): propagate exceptions directly
  to the caller. UML 2.5 / PSSM 1.0 define no `error.execution` event.

This flag only governs exceptions raised inside callbacks. Unmatched events
are controlled separately by `allow_event_without_transition`.

```py
>>> class ErrorHandlingBase(StateChart):
...     idle = State(initial=True)
...     running = State()
...     failed = State(final=True)
...     run = idle.to(running, on="explode")
...     error_execution = running.to(failed)
...
...     def explode(self):
...         raise ValueError("boom")

>>> sm_catch = ErrorHandlingBase()
>>> _ = sm_catch.send("run")
>>> sorted(sm_catch.configuration_values)  # caught and routed to error.execution
['failed']

>>> class PropagatingErrors(ErrorHandlingBase):
...     catch_errors_as_events = False

>>> sm_raise = PropagatingErrors()
>>> sm_raise.send("run")
Traceback (most recent call last):
    ...
ValueError: boom

```

```{note}
{ref}`Validators <validators>` are **not** affected by this flag: they always
propagate exceptions to the caller, regardless of `catch_errors_as_events`.
See {ref}`validators` for details.
```

```{seealso}
See {ref}`error-handling` for the full `error.execution` lifecycle,
block-level error catching, and the cleanup/finalize pattern.
```


### `atomic_configuration_update`

Controls **when** the {ref}`configuration <querying-configuration>` is updated
during a microstep (`before` -> `exit` -> `on` -> `enter` -> `after`).

- `False` (`StateChart`, `UMLStateMachine`): states are removed during `exit`
  and added during `enter`. Inside a transition's `on` callback, exited states
  are already inactive and target states are not yet active; inspect
  `previous_configuration` and `new_configuration` via dependency injection
  when needed.
- `True` (`StateMachine`): the configuration is replaced atomically **after**
  `on` callbacks finish, so `sm.configuration` and `state.is_active` still
  reflect the source snapshot during `on`.

```py
>>> class AtomicUpdateBase(StateChart):
...     draft = State(initial=True)
...     published = State(final=True)
...     publish = draft.to(published, on="record_on")
...
...     def __init__(self, *args, **kwargs):
...         self.trace = []
...         super().__init__(*args, **kwargs)
...
...     def on_exit_draft(self):
...         self.trace.append(("exit", sorted(self.configuration_values)))
...
...     def record_on(self, previous_configuration, new_configuration):
...         self.trace.append(("on", sorted(self.configuration_values)))
...         self.prev = sorted(s.id for s in previous_configuration)
...         self.new = sorted(s.id for s in new_configuration)
...
...     def on_enter_published(self):
...         self.trace.append(("enter", sorted(self.configuration_values)))

>>> sm_scxml = AtomicUpdateBase()
>>> _ = sm_scxml.send("publish")
>>> sm_scxml.trace  # incremental: 'draft' already exited during 'on'
[('exit', ['draft']), ('on', []), ('enter', ['published'])]
>>> (sm_scxml.prev, sm_scxml.new)
(['draft'], ['published'])

>>> class AtomicUpdateEnabled(AtomicUpdateBase):
...     atomic_configuration_update = True

>>> sm_atomic = AtomicUpdateEnabled()
>>> _ = sm_atomic.send("publish")
>>> sm_atomic.trace  # atomic: configuration stays ['draft'] during 'on', then flips to ['published']
[('exit', ['draft']), ('on', ['draft']), ('enter', ['published'])]
>>> (sm_atomic.prev, sm_atomic.new)
(['draft'], ['published'])

```

```{seealso}
See {ref}`dependency-injection` for the full list of parameters available
in callbacks.
```


### `allow_empty_regions`

Controls default entry into a compound state (or parallel region) that declares
neither an `initial=True` child nor an explicit `initial=True` transition.

- `False` (`StateChart`, `StateMachine`): select the first child in document
  order as the default initial state (W3C SCXML §3.3).
- `True` (`UMLStateMachine`): leave the compound state active with no active
  child (an empty region) and immediately emit `done.state.<id>` (OMG PSSM 1.0
  §8.5.3). If no transition listens for `done.state.<id>`, the compound stays
  active and responds to its own transitions. Explicit transitions targeting a
  child inside that compound still enter the child normally.

```py
>>> class EmptyRegionBase(StateChart):
...     validate_disconnected_states = False
...     waiting = State(initial=True)
...
...     class work(State.Compound):
...         step = State()
...
...     done = State(final=True)
...     start = waiting.to(work)
...     done_state_work = work.to(done)
...
...     def __init__(self, *args, **kwargs):
...         self.entered = []
...         super().__init__(*args, **kwargs)
...
...     def on_enter_state(self, state):
...         self.entered.append(state.id)

>>> sm_scxml = EmptyRegionBase()
>>> sm_scxml.entered.clear()
>>> _ = sm_scxml.send("start")
>>> sm_scxml.entered  # SCXML enters first child 'step' automatically
['work', 'step']
>>> sorted(sm_scxml.configuration_values)
['step', 'work']

>>> class EmptyRegionUML(EmptyRegionBase):
...     allow_empty_regions = True

>>> sm_uml = EmptyRegionUML()
>>> sm_uml.entered.clear()
>>> _ = sm_uml.send("start")
>>> sm_uml.entered  # UML leaves 'work' empty (never enters 'step') and completes via done.state.work
['work', 'done']
>>> sorted(sm_uml.configuration_values)
['done']

```


### `complete_on_enclosing_target`

Controls external transitions whose source is a descendant of the target
composite (compound or parallel) state, such as `work.active.to(work)`.

- `False` (`StateChart`, `StateMachine`): compute the transition domain via
  SCXML LCCA (the parent of the target), exiting and re-entering the enclosing
  composite state and its initial child.
- `True` (`UMLStateMachine`): exit only the active descendants inside the
  source's region, keep the enclosing composite active without exiting or
  re-entering it, and emit `done.state.<region>` to complete that region (OMG
  PSSM 1.0 §8.5.3 and §8.5.8).

```py
>>> class EnclosingTargetBase(StateChart):
...     class work(State.Compound, initial=True):
...         active = State(initial=True)
...
...     done = State(final=True)
...     finish_region = work.active.to(work, on="log_effect")
...     done_state_work = work.to(done)
...
...     def __init__(self, *args, **kwargs):
...         self.trace = []
...         super().__init__(*args, **kwargs)
...
...     def log_effect(self):
...         self.trace.append("effect")
...
...     def on_enter_state(self, state):
...         self.trace.append(f"enter:{state.id}")
...
...     def on_exit_state(self, state):
...         self.trace.append(f"exit:{state.id}")

>>> sm_scxml = EnclosingTargetBase()
>>> sm_scxml.trace.clear()
>>> _ = sm_scxml.send("finish_region")
>>> sm_scxml.trace  # work exits before effect and re-enters after
['exit:active', 'exit:work', 'effect', 'enter:work', 'enter:active']

>>> class EnclosingTargetUML(EnclosingTargetBase):
...     complete_on_enclosing_target = True

>>> sm_uml = EnclosingTargetUML()
>>> sm_uml.trace.clear()
>>> _ = sm_uml.send("finish_region")
>>> sm_uml.trace  # work stays active during effect, then exits via done.state.work
['exit:active', 'effect', 'exit:work', 'enter:done']

```


## Deprecated

### `enable_self_transition_entries`

```{deprecated} 3.3.0
This attribute has no effect, and setting it on a subclass emits a
`DeprecationWarning`.
```

A {ref}`self-transition <self-transition>` always executes the state's exit
and entry actions. Use an {ref}`internal transition <internal-transition>` on
an atomic state when you need a transition that stays in the same state
**without** running exit/entry actions.

```{seealso}
See {ref}`transitions` for the full reference on self-transitions and
internal transitions, and [](releases/upgrade_2x_to_3.md) if you are upgrading
from `StateMachine` 2.x to `StateChart` 3.x.
```
