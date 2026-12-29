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

#### Sync delay modes (`sync_delay_mode`)

In the async engine, delays yield to the `asyncio` event loop. In the sync engine there is
no ambient event loop, so `StateChart.sync_delay_mode` selects how `delay > 0` is handled:

| `sync_delay_mode` | Behavior on `delay > 0` | Return value | Best for |
|---|---|---|---|
| `"block"` *(default)* | Calling thread waits on a condition variable until due (wakes immediately on cancel/earlier event) | Transition result | Single-threaded scripts, Django/SQLite models, SCXML batch runs |
| `"thread"` | Schedules a daemon `threading.Timer` and returns immediately | {class}`~statemachine.future.EventFuture` | Non-blocking sync machines needing autonomous timers and single-threaded cancellation |
| `"defer"` | Enqueues the trigger without threads and returns immediately; pump due events via `sm.process_due_events()` | {class}`~statemachine.future.EventFuture` | Deterministic unit tests, simulated clocks, GUI/game loops, Django/SQLite |

In `"block"` mode (the default), a single thread calling `sm.send("timeout", delay=5000)`
blocks until the 5 seconds elapse, so it cannot call `sm.cancel_event()` on the next line
from the same thread. Set `sync_delay_mode = "thread"` (or `"defer"`) for non-blocking sync
delays, or use {ref}`timeout` for state-scoped timeouts:

```py
>>> from statemachine import EventFuture, State, StateChart

>>> class NonBlockingTimeout(StateChart):
...     sync_delay_mode = "thread"
...
...     waiting = State(initial=True)
...     done = State(final=True)
...     timed_out = State(final=True)
...
...     ack = waiting.to(done)
...     expire = waiting.to(timed_out)
...
...     def on_enter_waiting(self):
...         self._timeout = self.send("expire", delay=5000)
...
...     def on_exit_waiting(self):
...         self._timeout.cancel()

>>> sm = NonBlockingTimeout()  # returns immediately
>>> sm.waiting.is_active
True
>>> isinstance(sm._timeout, EventFuture)
True
>>> sm.send("ack")
>>> sm.done.is_active
True

```

With `sync_delay_mode = "defer"`, no background thread is created and due events run when
you call `sm.process_due_events()` (or on the next `sm.send()` once due):

```py
>>> class DeferredMachine(StateChart):
...     sync_delay_mode = "defer"
...
...     idle = State(initial=True)
...     done = State(final=True)
...     finish = idle.to(done, on=lambda: "finished")

>>> sm = DeferredMachine()
>>> future = sm.send("finish", delay=5000)
>>> future.done()
False
>>> future.cancel()
True
>>> future.cancelled()
True

```

```{note}
In `"thread"` mode, delayed transition callbacks run on a background timer thread. Avoid
`"thread"` when callbacks touch thread-affine resources such as SQLite connections
(`check_same_thread=True`), Django `transaction.atomic()` blocks, or GUI widgets; prefer
`"defer"` or the async engine instead. On `StateMachine` (`catch_errors_as_events=False`),
an exception raised by a delayed event is delivered to `future.result()`, or forwarded to
`threading.excepthook` if the returned `EventFuture` is discarded.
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
| `states` | `States` | Collection of all top-level states |
| `final_states` | `list[State]` | Top-level states marked as `final` |
| `events` | `list[Event]` | All events declared on the class |
| `initial_state` | `State` | The top-level initial state |
| `states_map` | `dict` | Mapping from state values to `State` objects (all nesting levels) |

Every compiled `State` also exposes `state.parent` (`None` for top-level states,
or the enclosing compound/parallel `State` for nested states) and
`state.ancestors()` (yielding enclosing states from innermost to outermost,
stopping before the machine root).


(subclassing-statecharts)=

## Subclassing and inheritance

Each `StateChart` subclass compiles its own isolated state graph from its lineage's
declarations. Adding transitions, decorator callbacks (`@Base.state.enter`,
`@Base.event.on`), or new states in a subclass never mutates the base class or sibling
subclasses:

```py
>>> class BaseOrder(StateChart):
...     pending = State(initial=True)
...     done = State(final=True)
...
...     finish = pending.to(done)

>>> class RetryableOrder(BaseOrder):
...     retry = BaseOrder.pending.to.itself()

>>> [e.id for e in BaseOrder.events]
['finish']

>>> sorted(e.id for e in RetryableOrder.events)
['finish', 'retry']

```

Plain Python mixins that declare states, events, or transitions are supported as well,
and diamond inheritance merges each ancestor's declarations once without duplication.
Note that plain Python mixins do not run under `StateChart`'s class-body scope, so bare
`from_.any()` statements and decorators on sealed base states or events (`@Base.state.enter`,
`@Base.event.on`) require subclassing `StateChart`.


(reserved-names)=

## Reserved library names

The following public `StateChart` API names are protected so user declarations
cannot break the machine's public interface:

- **Properties & attributes:** {{ reserved_attributes }}.
- **Methods:** {{ reserved_methods }}.

If you declare a state or event with one of those names in a Python class body,
a {class}`~statemachine.exceptions.NameClashWarning` is emitted, the library API
stays intact, and the state or event remains usable via `sm.states["<id>"]` and
`sm.send("<event>")`:

```py
>>> import warnings
>>> from statemachine.exceptions import NameClashWarning

>>> with warnings.catch_warnings():
...     warnings.simplefilter("ignore", NameClashWarning)
...     class Mailer(StateChart):
...         model = State(initial=True)
...         done = State(final=True)
...         send = model.to(done)

>>> sm = Mailer()
>>> sm.states["model"].is_active
True
>>> sm.send("send")
>>> sm.states["done"].is_active
True

```

See [](names.md) for full details on name ownership, filtering
`NameClashWarning`, scoped nested callbacks, and rebinding rules.
