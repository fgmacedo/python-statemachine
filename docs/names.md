(names)=

# Names, scoping, and collisions

Statecharts declare states, events, transitions, and callbacks inside Python class bodies.
This page explains who owns each name on the class and its instances, how to reach states
and events safely by id, how nested state scopes resolve callbacks, and which accidental
overwrites are rejected.


(name-ownership)=

## Name ownership

A `StateChart` class exposes four kinds of names on `cls` and its instances `sm`:

1. **Protected library API** — core attributes and methods such as `send`, `model`,
   `states`, `states_map`, `configuration`, and `is_terminated` (see {ref}`reserved-names`).
   User declarations **never** overwrite them.
2. **Events** — registered in `cls.events` and bound as callable descriptors on `cls`/`sm`
   unless their name is protected. Always triggerable via `sm.send("<event>")`.
3. **States** — compiled into `cls.states` and bound as attributes (top-level states on
   `cls` and `sm`; nested states on `cls.<parent>.<child>` and as `InstanceState` proxies
   on `sm`) unless their name is protected or already an event. Always reachable via
   `cls.states["<id>"]` and `sm.states["<id>"]`.
4. **Callbacks and data attributes** — methods, properties, and plain fields declared on the
   class (or scoped to a nested `State.Compound` / `State.Parallel` body).


(state-lookup-by-id)=

## State lookup by id: `states["<id>"]`

Both `cls.states` and `sm.states` support string indexing by state `id` alongside existing
sequence indexing and iteration (`len()`, `states[0]`, `for s in states:`). On an instance,
`sm.states["<id>"]` returns an `InstanceState` with a live `.is_active` property — symmetric
with `sm.send("<event>")`.

Lookup covers top-level states, nested states, and states whose names match protected
library attributes:

```py
>>> from statemachine import State, StateChart

>>> class Journey(StateChart):
...     class shire(State.Compound, initial=True):
...         bag_end = State(initial=True)
...         pub = State()
...         visit = bag_end.to(pub)
...
...     road = State(final=True)
...     depart = shire.to(road)

>>> sm = Journey()
>>> sm.states["shire"].is_active
True
>>> sm.states["bag_end"].is_active
True
>>> sm.states["shire.bag_end"].is_active
True
>>> sm.states[0].id
'shire'
>>> len(sm.states)
2

>>> sm.send("visit")
>>> sm.states["pub"].is_active
True

```

When two nested states in different regions share the same `id` (each with its own `value`, see
{ref}`state-equality`), bare `states["<id>"]` raises `KeyError`; use the full dot-qualified path
instead, from the top-level state down, such as `states["<parent>.<region>.<child>"]`.


(name-clash-warning)=

## Protected names and `NameClashWarning`

Declaring a state or event in a Python class body with a name in the protected `StateChart`
API keeps the library attribute intact and emits a
{class}`~statemachine.exceptions.NameClashWarning` (`UserWarning` subclass) pointing at the
`class` statement:

```py
>>> import warnings
>>> from statemachine import State, StateChart
>>> from statemachine.exceptions import NameClashWarning

>>> with warnings.catch_warnings(record=True) as caught:
...     warnings.simplefilter("always", NameClashWarning)
...     class Mailer(StateChart):
...         model = State(initial=True)
...         done = State(final=True)
...         send = model.to(done)

>>> [w.category.__name__ for w in caught]
['NameClashWarning', 'NameClashWarning']

>>> sm = Mailer()
>>> sm.states["model"].is_active
True
>>> sm.send("send")
>>> sm.states["done"].is_active
True

```

Because `NameClashWarning` is a standard Python warning category emitted at the `class`
statement, you can silence it or turn it into an error globally or per module using
`warnings.filterwarnings`:

```py
>>> with warnings.catch_warnings(record=True) as caught:
...     warnings.filterwarnings("ignore", category=NameClashWarning)
...     class QuietMailer(StateChart):
...         model = State(initial=True)
...         done = State(final=True)
...         send = model.to(done)

>>> len(caught)
0

>>> with warnings.catch_warnings():
...     warnings.filterwarnings("error", category=NameClashWarning)
...     try:
...         class StrictMailer(StateChart):
...             model = State(initial=True)
...             done = State(final=True)
...             send = model.to(done)
...     except NameClashWarning as exc:
...         print(type(exc).__name__)
NameClashWarning

```

Data-driven definitions — `statemachine.io.load` (SCXML, JSON, YAML),
`create_machine_class_from_definition`, and `States.from_enum` — do **not** emit
`NameClashWarning`, since their identifiers come from external schemas or enums.


(scoped-nested-callbacks)=

## Scoped nested callbacks

Each `State.Compound` and `State.Parallel` body has its own callback scope:

- When a method name declared inside a nested body **does not collide** with any sibling
  body, top-level attribute, state, event, or protected API name, it is also unpacked onto
  the `StateChart` class for backwards compatibility (`sm.helper()` calls and subclass
  overrides work as before).
- When a method name **does collide** — for example, two sibling compounds both declare
  `def report(self)`, or a nested body declares `def send(self)` or shares a name with a
  top-level method, state, or event — it is kept scoped to its nested body. Name-based
  callbacks declared inside that nested body resolve to its own method (bound to `self`),
  without clobbering the class or sibling bodies:

```py
>>> class MiddleEarth(StateChart):
...     class shire(State.Compound, initial=True):
...         bag_end = State(initial=True)
...         pub = State()
...         visit = bag_end.to(pub, on="report")
...
...         def report(self):
...             return "shire"
...
...     class mordor(State.Compound):
...         gate = State(initial=True)
...         doom = State(final=True)
...         march = gate.to(doom, on="report")
...
...         def report(self):
...             return "mordor"
...
...     travel = shire.to(mordor, on="report")
...
...     def report(self):
...         return "top"

>>> sm = MiddleEarth()
>>> sm.send("visit")
'shire'
>>> sm.send("travel")
'top'
>>> sm.send("march")
'mordor'

```


(rebinding-rules)=

## Accidental rebinding in a class body

Inside a single `StateChart`, `State.Compound`, or `State.Parallel` class body, silently
overwriting a state, event, transition, or referenced callback with a conflicting
declaration raises {class}`~statemachine.exceptions.InvalidDefinition` immediately:

```py
>>> from statemachine.exceptions import InvalidDefinition

>>> try:
...     class OverwrittenEvent(StateChart):
...         a = State(initial=True)
...         b = State(final=True)
...         go = a.to(b)
...
...         def go(self):
...             return "oops"
... except InvalidDefinition as exc:
...     print("already bound" in str(exc))
True

>>> try:
...     class OverwrittenCallback(StateChart):
...         a = State(initial=True)
...         b = State(final=True)
...
...         def go(self):
...             return "ran"
...
...         go = a.to(b, on=go)
... except InvalidDefinition as exc:
...     print("already bound" in str(exc))
True

```

Valid Python patterns remain allowed:

- Extending a transition list with `|=` (or `go = go | ...`) and wrapping it in
  `go = Event(go, ...)`.
- `@property` paired with `@prop.setter` / `@prop.deleter`.
- Local helper variables, loop variables, and `@typing.overload` stubs on unreferenced
  helpers.


(non-callable-conventions)=

## Non-callable attributes and naming conventions

Callback naming conventions (`on_<event>`, `before_<event>`, `after_<event>`,
`on_enter_<state>`, `on_exit_<state>`, `on_init_<state>`, `prepare_event`, and generic
hooks) bind **only to callables**. Plain data attributes on the machine or model that happen to match a
convention name are never invoked as actions, while explicit guard or action references
such as `cond="on_hold"` still read them:

```py
>>> class Order(StateChart):
...     active = State(initial=True)
...     paused = State(final=True)
...
...     hold = active.to(paused, cond="on_hold")
...     on_hold = True

>>> sm = Order()
>>> sm.send("hold") is None
True
>>> sm.states["paused"].is_active
True

```
