(statechart-instance)=
(statechart)=
(statemachine)=

# StateChart

```{seealso}
New to statecharts? See [](concepts.md) for an overview of how states,
transitions, events, and actions fit together.
```

Once you define a `StateChart` class with states, transitions, and events, you
work with **instances** of that class. Each instance is a live, running machine
with its own configuration, event queues, and listeners. This page documents what
you can do with that instance at runtime.


## Creating an instance

```py
>>> from statemachine import State, StateChart

>>> class TrafficLight(StateChart):
...     green = State(initial=True)
...     yellow = State()
...     red = State()
...
...     cycle = green.to(yellow) | yellow.to(red) | red.to(green)

>>> sm = TrafficLight()

```

The constructor activates the initial state and runs any `on_enter` callbacks.
You can pass a `model` object to store state externally (see {ref}`models`) and
`listeners` to observe the machine (see {ref}`listeners`).


(sending-events)=

## Sending events

The primary way to drive a state machine is by sending events.

**`send(event, **kwargs)`** places the event on the **external queue**. External
events are processed after the current macrostep completes:

```py
>>> sm.send("cycle")
>>> sm.yellow.is_active
True

```

Events can also be called as methods — `sm.cycle()` is equivalent to
`sm.send("cycle")`:

```py
>>> sm.cycle()
>>> sm.red.is_active
True

```

**`raise_(event, **kwargs)`** places the event on the **internal queue**. Internal
events are processed within the current macrostep, before any pending external
events. This is useful inside callbacks when you need to trigger follow-up
transitions immediately:

```py
>>> from statemachine import State, StateChart

>>> class WithInternalEvent(StateChart):
...     a = State(initial=True)
...     b = State()
...     c = State(final=True)
...
...     go = a.to(b)
...     finish = b.to(c)
...
...     def on_enter_b(self):
...         self.raise_("finish")

>>> sm = WithInternalEvent()
>>> sm.send("go")
>>> sm.c.is_active
True

```

Called from outside a callback, `raise_()` has no macrostep to join, so it
behaves like `send()` and returns the result:

```py
>>> class Greeter(StateChart):
...     idle = State(initial=True)
...     done = State(final=True)
...
...     greet = idle.to(done, on="say_hello")
...
...     def say_hello(self):
...         return "hello"

>>> Greeter().raise_("greet")
'hello'

```

Both methods accept arbitrary keyword arguments that are forwarded to all
callbacks via {ref}`dependency injection <dependency-injection>`.

```{seealso}
See {ref}`processing model` for the full macrostep/microstep lifecycle and how
internal and external queues interact.
```

(delayed-events)=

### Delayed events

Events can be scheduled to fire after a delay (in milliseconds):

```python
sm.send("timeout", delay=5000)
```

Delayed events can be cancelled before firing by providing a `send_id`:

```python
sm.send("timeout", delay=5000, send_id="my_timeout")
sm.cancel_event("my_timeout")
```

On the async engine, a coroutine awaiting the `send()` of a cancelled event gets `None`.

A delay declared on the event itself, `Event(..., delay=5000)`, applies every time the event
is triggered, whether by `send()` or by calling it as a method (see {ref}`events`). An explicit
`delay=0` overrides it.

Only `send()` delivers an event later. An internal event runs within the current macrostep,
which takes no time, so any delay on an internal event, given or declared, raises
{class}`~statemachine.exceptions.InvalidDefinition`: `raise_(..., delay=...)`,
`send(..., delay=..., internal=True)`, `raise_()` on an event declared with a `delay`, and
`send(..., delay=...)` on an event declared `internal=True`. An explicit `delay=0` overrides a
declared delay.

```{note}
The delay is **blocking** in the sync engine: the processing loop sleeps until the
delay elapses, holding the calling thread. In the async engine, delays are scheduled
with `asyncio` and do not block the event loop.
```


(querying-events)=

## Querying events

Not every event is relevant in every state. The instance provides two levels
of event introspection:

**`allowed_events`** — events that have at least one transition **from the
current configuration**, regardless of whether guards pass:

```py
>>> from statemachine import State, StateChart

>>> class Turnstile(StateChart):
...     locked = State(initial=True)
...     unlocked = State()
...
...     coin = locked.to(unlocked)
...     push = unlocked.to(locked)

>>> sm = Turnstile()
>>> [e.id for e in sm.allowed_events]
['coin']

```

**`enabled_events(**kwargs)`** — a subset of `allowed_events` where at least one
transition's guards are **satisfied** given the provided arguments. Use this when
guards depend on runtime data:

```py
>>> from statemachine import State, StateChart

>>> class Gate(StateChart):
...     closed = State(initial=True)
...     open = State()
...
...     enter = closed.to(open, cond="has_badge")
...     close = open.to(closed)
...
...     def has_badge(self, badge: bool = False):
...         return badge

>>> sm = Gate()
>>> [e.id for e in sm.allowed_events]
['enter']

>>> [e.id for e in sm.enabled_events()]
[]

>>> [e.id for e in sm.enabled_events(badge=True)]
['enter']

```

`allowed_events` is cheap — it only checks the state topology. `enabled_events`
evaluates guards, so pass the same keyword arguments you would pass to `send()`.


(querying-configuration)=

## Querying the configuration

The **configuration** is the set of currently active states. In a flat machine
this is a single state; with compound and parallel states, multiple states are
active simultaneously.

**`configuration`** returns the active states as an `OrderedSet[State]`:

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
>>> {s.id for s in sm.configuration} == {"shire", "bag_end"}
True

```

**`configuration_values`** returns the values (or IDs when no custom `value` is
set) instead of `State` objects — useful for serialization or quick checks:

```py
>>> set(sm.configuration_values) == {"shire", "bag_end"}
True

```


(states-by-id)=

### A state by its id

`sm.draft` and `sm.states["draft"]` are the same state. Index `states` when the id is only
known at runtime, or when the attribute of that name is not the state (see
{ref}`library-names`). It finds a state at any depth and raises a `KeyError` for an unknown
id:

```py
>>> sm.states["bag_end"].is_active
True

>>> sm.states["road"] is sm.road
True

```

Positions, slices, `len()` and iteration cover the top-level states only:

```py
>>> [state.id for state in sm.states]
['shire', 'road']

```

The class has the same collection: `Journey.states["bag_end"]` is the state as declared,
which has no machine and so is never active.


(checking-termination)=

## Checking termination

**`is_terminated`** returns `True` when the machine has completed its work. In a
flat machine this means a final state is active. With compound and parallel
states, the condition is structural — all parallel regions must have completed,
nested compounds must have reached their final children, and so on:

```py
>>> sm.send("visit_pub")
>>> sm.is_terminated
False

>>> sm.send("depart")
>>> sm.is_terminated
True

```

Use `is_terminated` instead of checking individual states — it handles
arbitrarily nested structures for you.

**`final_states`** lists all top-level states marked as `final`:

```py
>>> sm.final_states
[State('Road', id='road', value='road', initial=False, final=True, parallel=False)]

```


(runtime-listeners)=

## Managing listeners at runtime

Class-level listeners are declared on the class (see {ref}`listeners`). You can
also add listeners to a running instance:

```py
>>> class Logger:
...     def after_transition(self, source: State, target: State, event: str):
...         print(f"[log] {source.id} →({event})→ {target.id}")

>>> sm = Turnstile()
>>> _ = sm.add_listener(Logger())
>>> sm.send("coin")
[log] locked →(coin)→ unlocked

```

`add_listener()` returns the instance for chaining. Use `active_listeners` to
inspect all currently attached listeners.


## Class-level attributes

These are set by the metaclass at class definition time and are available on both
the class and its instances:

| Attribute | Type | Description |
|---|---|---|
| `name` | `str` | The class name (e.g., `"TrafficLight"`) |
| `states` | `States` | Collection of all top-level states, {ref}`indexed by id <states-by-id>` at any depth |
| `final_states` | `list[State]` | Top-level states marked as `final` |
| `events` | `list[Event]` | All events declared on the class |
| `initial_state` | `State` | The top-level initial state |
| `states_map` | `dict` | Mapping from state values to `State` objects (all nesting levels) |


(library-names)=

## Names the library already uses

A machine exposes each state and each event as an attribute named by its id. Some names are
already taken by the library: `model`, `send`, `name`, `configuration` and every other
attribute of `StateChart`. A state or an event can still have one of these names. It works
by id, and the class definition emits a `NameClashWarning` that says what happens to the
attribute:

- For most names the library attribute stays, and the state or event gets no shortcut.
- For names that already replaced the library attribute in earlier versions, such as `name`,
  `id` or `is_terminated`, the state or event still replaces it. When the attribute is a
  setting, such as `catch_errors_as_events`, the setting is then read as enabled.

```py
>>> import warnings
>>> from statemachine import State, StateChart
>>> from statemachine.exceptions import NameClashWarning

>>> with warnings.catch_warnings(record=True) as caught:
...     warnings.simplefilter("always")
...     class Order(StateChart):
...         draft = State(initial=True)
...         model = State(final=True)
...         configuration = draft.to(model)

>>> for warning in caught:
...     print(warning.message)
State 'model' of Order has the name of a library attribute, so Order gets no 'model' shortcut. Use sm.states['model'].
Event 'configuration' of Order has the name of a library attribute, so Order gets no 'configuration' shortcut. Use sm.send('configuration').

>>> sm = Order()
>>> sm.send("configuration")
>>> sm.states["model"].is_active
True

```

An event named `send` is the one case without a spelling by id: `sm.send(...)` triggers that
event, so rename it to send any other event by id.

The name `__statechart__` is reserved: a state or event at any level, or an attribute of the
chart, with this name raises `InvalidDefinition`.

Ids that arrive as data never warn and never replace a library attribute. This covers SCXML,
JSON and YAML documents, `create_machine_class_from_definition()` and `States.from_enum()`.

### Other clashes that warn

The same category covers other clashes in a class body:

- A plain `name` or `id` attribute has no effect, because the library sets both from the
  class name.
- A guard named like an event sends that event each time the guard is evaluated.
- A method named like an event, such as one inherited from the base class, is discarded. See
  {ref}`rebound-names`.
- A child state named like an attribute that every state has, such as `exit`, gets no shortcut
  on its compound state. See {ref}`compound-states`.
- A function in a nested body named like an attribute of the machine, such as `send`, is only
  found by name from the states of that body. See {ref}`nested-callback-names`.

```py
>>> with warnings.catch_warnings(record=True) as caught:
...     warnings.simplefilter("always")
...     class Shipping(StateChart):
...         name = "Shipping workflow"
...         packing = State(initial=True)
...         waiting = State()
...         sent = State(final=True)
...         ready = packing.to(waiting)
...         ship = packing.to(sent, cond="ready") | waiting.to(sent)

>>> for warning in caught:
...     print(warning.message)
The attribute 'name' in the body of Shipping has no effect: the library sets it from the class name. Rename it.
The guard 'ready' of Shipping is also an event: evaluating the guard may send the event. Rename one of them.

```

### Silencing the warning

`NameClashWarning` is a `UserWarning`, so the standard filters apply. For one chart, wrap its
class statement:

```py
>>> with warnings.catch_warnings():
...     warnings.simplefilter("ignore", NameClashWarning)
...     class Invoice(StateChart):
...         draft = State(initial=True)
...         model = State(final=True)
...         finish = draft.to(model)

```

For the whole program, filter the category once, before the charts are imported:

```py
>>> warnings.filterwarnings("ignore", category=NameClashWarning)

```

The warning is reported at the class statement, so the `module` argument of
`filterwarnings()` limits the filter to the charts of one module.
