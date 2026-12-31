(states)=
(state)=

# States

```{seealso}
New to statecharts? See [](concepts.md) for an overview of how states,
transitions, events, and actions fit together.
```

A **state** represents a distinct mode or condition of the system at a given
point in time. States are the building blocks of a statechart — you define them
as class attributes, and the library handles initialization, validation, and
lifecycle management.

```py
>>> from statemachine import State, StateChart

>>> class TrafficLight(StateChart):
...     green = State(initial=True)
...     yellow = State()
...     red = State()
...
...     cycle = green.to(yellow) | yellow.to(red) | red.to(green)

>>> sm = TrafficLight()
>>> "green" in sm.configuration_values
True

```


## State parameters

| Parameter | Default | Description |
|---|---|---|
| `name` | `""` | Human-readable display name. Defaults to the attribute name, capitalized. Accepts any object castable to `str` (e.g. a lazy translation proxy), resolved via `str()` at display time. |
| `value` | The `id` | Value that identifies this state, accessible via `configuration_values`. |
| `initial` | `False` | Marks this as the initial state. Exactly one per machine (or per compound). |
| `final` | `False` | Marks this as a final (accepting) state. No outgoing transitions allowed. |
| `enter` | `None` | Callback(s) to run when entering this state. See {ref}`state-actions`. |
| `exit` | `None` | Callback(s) to run when leaving this state. See {ref}`state-actions`. |
| `invoke` | `None` | Background work spawned on entry, cancelled on exit. See {ref}`invoke-actions`. |

```py
>>> class CampaignMachine(StateChart):
...     draft = State("Draft", value=1, initial=True)
...     producing = State("Being produced", value=2)
...     closed = State("Closed", value=3, final=True)
...
...     produce = draft.to(producing)
...     deliver = producing.to(closed)

>>> sm = CampaignMachine()
>>> sm.send("produce")
>>> list(sm.configuration_values)
[2]

```


## Initial state

A {ref}`StateChart` must have exactly one `initial` state. The initial state is
entered when the machine starts, and the corresponding {ref}`enter actions
<state-actions>` are called.


(final-state)=

## Final state

A **final** state signals that the machine has completed its work. No outgoing
transitions are allowed from a final state.

```py
>>> sm = CampaignMachine()
>>> sm.send("produce")
>>> sm.send("deliver")
>>> sm.is_terminated
True

```

You can query the list of all declared final states:

```py
>>> sm.final_states
[State('Closed', id='closed', value=3, initial=False, final=True, parallel=False)]

```

```{seealso}
See {ref}`validations` for the checks the library performs at class definition
time — including final state reachability, unreachable states, and trap states.
```


(compound-states)=

## Compound states

```{versionadded} 3.0.0
```

Compound states contain inner child states, enabling hierarchical state machines.
Define them using the `State.Compound` inner class syntax:

```py
>>> from statemachine import State, StateChart

>>> class Journey(StateChart):
...     class shire(State.Compound):
...         bag_end = State(initial=True)
...         green_dragon = State()
...         visit_pub = bag_end.to(green_dragon)
...     road = State(final=True)
...     depart = shire.to(road)

>>> sm = Journey()
>>> set(sm.configuration_values) == {"shire", "bag_end"}
True

```

Entering a compound activates both the parent and its `initial` child. You can query
whether a state is compound using the `is_compound` property.

Nested `State.Compound` and `State.Parallel` bodies accept states, history states,
transitions, events, and callbacks/methods — declare data attributes and `property`
descriptors on the enclosing `StateChart` class instead.

(explicit-initial-transition)=

### Explicit initial transition

To enter a compound at a nested descendant, or to run an action each time the compound
is entered by default, declare its initial transition explicitly with
`parent.to(target, initial=True)`. The target must be a proper descendant of `parent`,
and the `on` action runs after the parent's `enter` callbacks and before any child is
entered:

```py
>>> class Trip(StateChart):
...     class travel(State.Compound):
...         class planning(State.Compound):
...             dates = State(initial=True)
...             route = State()
...             next_step = dates.to(route)
...         booked = State()
...         book = planning.to(booked)
...         replan = booked.to(planning)
...     travel.to(travel.planning.route, initial=True, on="load_saved_route")
...     home = State()
...     cancel = travel.to(home)
...     restart = home.to(travel)
...
...     def __init__(self):
...         self.log = []
...         super().__init__()
...
...     def load_saved_route(self):
...         self.log.append("load saved route")
...
...     def on_enter_state(self, state):
...         self.log.append(f"enter {state.id}")

>>> sm = Trip()
>>> sm.log
['enter travel', 'load saved route', 'enter planning', 'enter route']

>>> sm.send("cancel")
>>> sm.log.clear()
>>> sm.send("restart")
>>> sm.log
['enter travel', 'load saved route', 'enter planning', 'enter route']

```

An explicit initial transition replaces the default document-order choice and must be
declared as a bare statement (without assigning it to an event name). Following SCXML
and UML rules, a compound state accepts at most one initial transition, cannot combine
an explicit initial transition with a child marked `initial=True`, and cannot attach
events, guards, validators, `before`/`after`, or `internal=True` to it. Parallel and
atomic states cannot declare initial transitions — declare them on each region of a
parallel state instead.

A method named `on_init_<state>()` runs as part of the initial transition of that
compound state, whether the transition is explicit or picked by document order. It
runs after the state's `enter` callbacks and after the transition's `on` action, and
only when the compound is entered by default: a transition that targets one of its
descendants directly skips it. Dependency injection receives `state` and `source` as
the compound state, `target` as the initial transition's target, and `transition` as
the initial transition itself. Initial transitions do not fire `on_transition()` and
their return values are not included in `send()`. A parallel state never runs its own
`on_init_<state>()`; each of its regions runs theirs. An event named `init_<state>`
would bind the same method name, so it raises `InvalidDefinition` (see
{ref}`callback-name-conflicts`).

To run an initial action for the whole chart, before any substate is entered, wrap the
states in a top-level compound and give it an explicit initial transition:

```py
>>> class Device(StateChart):
...     class top(State.Compound):
...         class idle(State.Compound):
...             waiting = State()
...         class active(State.Compound):
...             class job(State.Compound):
...                 running = State()
...         stop = active.to(idle)
...     top.to(top.active, initial=True, on="reset_counters")
...
...     def __init__(self):
...         self.log = []
...         super().__init__()
...
...     def reset_counters(self):
...         self.log.append("top init")
...
...     def on_init_active(self):
...         self.log.append("active init")
...
...     def on_enter_state(self, state):
...         self.log.append(f"enter {state.id}")

>>> sm = Device()
>>> sm.log
['enter top', 'top init', 'enter active', 'active init', 'enter job', 'enter running']

```

```{seealso}
See {ref}`done-state-events` for completion events when a compound state's
final child is reached.
```


(parallel-states)=

## Parallel states

```{versionadded} 3.0.0
```

Parallel states activate all child regions simultaneously. Each region operates
independently. Define them using `State.Parallel`:

```py
>>> from statemachine import State, StateChart

>>> class WarOfTheRing(StateChart):
...     class war(State.Parallel):
...         class quest(State.Compound):
...             start = State(initial=True)
...             end = State(final=True)
...             go = start.to(end)
...         class battle(State.Compound):
...             fighting = State(initial=True)
...             won = State(final=True)
...             victory = fighting.to(won)

>>> sm = WarOfTheRing()
>>> "start" in sm.configuration_values and "fighting" in sm.configuration_values
True

```

Regions run independently, but their class bodies share one namespace. Callbacks attached
through a decorator, or by passing the function itself, may reuse a name across bodies and each
runs in its own body. Any other reuse of a name, such as a naming-convention callback, a string
reference or a plain method, raises `InvalidDefinition` (see {ref}`callback-name-collision`).

```{seealso}
See {ref}`done-state-events` for how `done.state` events work with parallel
states (all regions must reach a final state).
```


(history-states)=

## History pseudo-states

```{versionadded} 3.0.0
```

A history pseudo-state records the active child of a compound state when it is exited.
Re-entering via the history state restores the previously active child. Import and use
`HistoryState` inside a `State.Compound`:

```py
>>> from statemachine import HistoryState, State, StateChart

>>> class WithHistory(StateChart):
...     class mode(State.Compound):
...         a = State(initial=True)
...         b = State()
...         h = HistoryState()
...         switch = a.to(b)
...     outside = State()
...     leave = mode.to(outside)
...     resume = outside.to(mode.h)

>>> sm = WithHistory()
>>> sm.send("switch")
>>> sm.send("leave")
>>> sm.send("resume")
>>> "b" in sm.configuration_values
True

```

Use `HistoryState(type="deep")` for deep history that remembers the exact leaf state
in nested compounds.

On the first visit there is nothing recorded yet. A transition declared from the history
state (`h.to(b)`) is its default: its target is entered and its actions run. Without one,
the compound state is entered as usual, through its initial state. Either way, the actions
of the transition that led to the history state run exactly once.

```py
>>> sm = WithHistory()
>>> sm.send("leave")
>>> sm.send("resume")
>>> sorted(sm.configuration_values)
['a', 'mode']

```

A `HistoryState` can also be declared directly at the root of a `StateChart` (as allowed
by UML 2.5) or inside a `State.Parallel` (as allowed by SCXML). Its default transition
(`h.to(...)`) must be eventless and unconditional, and each history state can declare at
most one default transition:

```py
>>> class RootHistory(StateChart):
...     idle = State(initial=True)
...     working = State()
...     paused = State()
...     h = HistoryState()
...     h.to(idle)
...
...     start = idle.to(working)
...     pause = working.to(paused)
...     resume = paused.to(h)

>>> sm = RootHistory()
>>> sm.send("start")
>>> sm.send("pause")
>>> sm.send("resume")
>>> "working" in sm.configuration_values
True

```


```{seealso}
See {ref}`querying-configuration` for how to inspect which states are currently
active at runtime.
```


(state-equality)=

## State identity and equality

The `value` of a state identifies it in the whole statechart, and two states are equal when
their values are equal. A state declared without a `value` gets its `id` as the `value`, so in a
statechart that sets no `value` the states are identified by their `id`:

```py
>>> class Door(StateChart):
...     closed = State(initial=True)
...     opened = State()
...     toggle = closed.to(opened) | opened.to(closed)

>>> Door.closed.value
'closed'

```

The `id` and the `name` are not compared, so states that share an `id` in different regions are
different states when each one sets its own `value`. Without it, both would get the same `id` as
their `value`, and the class raises `InvalidDefinition`:

```py
>>> class Office(StateChart):
...     class open(State.Parallel, initial=True):
...         class printer(State.Compound):
...             idle = State(value="printer_idle", initial=True)
...             busy = State(value="printer_busy")
...             print_page = idle.to(busy)
...         class scanner(State.Compound):
...             idle = State(value="scanner_idle", initial=True)
...             busy = State(value="scanner_busy")
...             scan_page = idle.to(busy)

>>> Office.open.printer.idle == Office.open.scanner.idle
False

>>> sm = Office()
>>> sm.send("scan_page")
>>> sorted(sm.configuration_values)
['open', 'printer', 'printer_idle', 'scanner', 'scanner_busy']

```

The same state seen through the class, an instance or a subclass is equal, and a state is also
equal to its raw value, with the same hash:

```py
>>> sm.open.printer.idle == Office.open.printer.idle
True

>>> "printer_idle" in sm.configuration
True

```

The `id` still names what the statechart derives from it. Callbacks such as `on_enter_idle()`, the
`In('idle')` condition and the events `done.state.idle` and `done.invoke.idle` apply to every state
with that `id`. Use different ids for states that need their own.

A state that is not part of a statechart yet and has no `value` is equal only to itself, and a
history state is never equal to a regular state.


(states from enum types)=

## States from Enum types

{ref}`States` can also be declared from standard `Enum` classes.

For this, use {ref}`States (class)` to convert your `Enum` type to a list of {ref}`State` objects.


```{eval-rst}
.. automethod:: statemachine.states.States.from_enum
  :noindex:
```

```{seealso}
See the example {ref}`sphx_glr_auto_examples_enum_campaign_machine.py`.
```
