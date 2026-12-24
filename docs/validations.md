(validations)=

# Validations

The library validates your statechart structure at two stages: **class
definition time** (when the Python class body is evaluated) and **instance
creation time** (when you call the constructor). These checks catch common
mistakes early — before any event is ever processed.

All validation errors raise `InvalidDefinition`.

```py
>>> from statemachine import StateChart, State
>>> from statemachine.exceptions import InvalidDefinition

```


## Class definition validations

These checks run as soon as the class body is evaluated by the
`StateMachineMetaclass`. If any check fails, the class itself is not
created.

```{note}
Statecharts loaded via {func}`statemachine.io.load` (SCXML/JSON/YAML) disable the three
**structural** checks below — unreachable states, trap states and final-state
reachability — because declarative documents legitimately express configurations they
would reject. See [](io/index.md#validation-of-loaded-documents).
```


### Exactly one initial state

Every statechart must have exactly one `initial` state at the root level:

```py
>>> try:
...     class Bad(StateChart):
...         a = State(initial=True)
...         b = State(initial=True)
...         go = a.to(b)
... except InvalidDefinition as e:
...     print(e)
There should be one and only one initial state. Your currently have these: a, b

```

### No transitions from final states

Final states represent completion — outgoing transitions are not allowed:

```py
>>> try:
...     class Bad(StateChart):
...         draft = State(initial=True)
...         closed = State(final=True)
...         reopen = closed.to(draft)
...         close = draft.to(closed)
... except InvalidDefinition as e:
...     print(e)
Cannot declare transitions from final state. Invalid state(s): ['closed']

```

(unreachable-states)=

### Unreachable states

Every state must be reachable from the initial state. Isolated states
indicate a wiring mistake:

```py
>>> try:
...     class Bad(StateChart):
...         red = State(initial=True)
...         green = State()
...         hazard = State()
...         cycle = red.to(green) | green.to(red)
...         blink = hazard.to.itself()
... except InvalidDefinition as e:
...     print(e)
There are unreachable states. The statemachine graph should have a single component. Disconnected states: ['hazard']

```

Disable with `validate_disconnected_states = False`.


(trap-states)=

### Trap states

Every non-final state must have at least one outgoing transition.
A state with no way out is a "trap" — likely a forgotten transition:

```py
>>> try:
...     class Bad(StateChart):
...         red = State(initial=True)
...         green = State()
...         hazard = State()
...         cycle = red.to(green) | green.to(red)
...         fault = red.to(hazard) | green.to(hazard)
... except InvalidDefinition as e:
...     print(e)
All non-final states should have at least one outgoing transition. These states have no outgoing transition: ['hazard']

```

Disable with `validate_trap_states = False`:

```py
>>> class Accepted(StateChart):
...     validate_trap_states = False
...     red = State(initial=True)
...     green = State()
...     hazard = State()
...     cycle = red.to(green) | green.to(red)
...     fault = red.to(hazard) | green.to(hazard)

```


### Final state reachability

When final states exist, every non-final state must have at least one path
to a final state:

```py
>>> try:
...     class Bad(StateChart):
...         draft = State(initial=True)
...         abandoned = State()
...         closed = State(final=True)
...         produce = draft.to(abandoned) | abandoned.to(abandoned)
...         close = draft.to(closed)
... except InvalidDefinition as e:
...     print(e)
All non-final states should have at least one path to a final state. These states have no path to a final state: ['abandoned']

```

Disable with `validate_final_reachability = False`.


### Internal transition targets

Internal transitions must target the same state (self) or a descendant —
they cannot cross to external states:

```py
>>> try:
...     class Bad(StateChart):
...         a = State(initial=True)
...         b = State(final=True)
...         go = a.to(b, internal=True)
... except InvalidDefinition as e:
...     assert "Not a valid internal transition" in str(e)

```

### Initial transitions have no conditions

Initial transitions (automatically generated for the initial state) cannot
carry conditions or events — they always fire unconditionally.


### `donedata` on final states only

The `donedata` parameter can only be used on states marked as `final=True`:

```py
>>> try:
...     class Bad(StateChart):
...         a = State(initial=True, donedata="get_data")
...         b = State(final=True)
...         go = a.to(b)
... except InvalidDefinition as e:
...     print(e)
'donedata' can only be specified on final states.

```


(repeated-state-keys)=

### States with the same key

The statechart finds a state by its `value`, which defaults to the state's id. Two states with the
same value, at any depth, are rejected:

```py
>>> try:
...     class Bad(StateChart):
...         class day(State.Compound):
...             idle = State(initial=True)
...
...         class night(State.Compound):
...             idle = State(initial=True)
...
...         sunset = day.to(night)
... except InvalidDefinition as e:
...     print(e)
The value 'idle' identifies two states: 'idle' in 'day' and 'idle' in 'night'. Give each state its own id or its own value.

```

Children of sibling compounds may share an id when each one has its own `value`. The id of a
`HistoryState` must always be unique, because what it remembers is stored by id.


### Transitions to an undeclared state

The target of a transition must be a state declared in a statechart:

```py
>>> try:
...     class Bad(StateChart):
...         home = State(initial=True)
...         leave = home.to(State("Road", final=True))
... except InvalidDefinition as e:
...     print(e)
The target of the transition leave from Home to Road is not a state of 'Bad'. Assign it to a name in the class body.

```


(rebound-names)=

### A name bound twice

A class body keeps only the last value bound to a name. When a second binding takes the name
of an event, its transitions would be left without an event and fire on their own as soon as
the machine starts. When it takes the name of a state, its transitions would lead to a state the
statechart does not have. Both are rejected, in the statechart's body and in nested bodies:

```py
>>> try:
...     class Job(StateChart):
...         queued = State(initial=True)
...         done = State(final=True)
...         finish = queued.to(done)
...
...         def finish(self):
...             print("finished")
... except InvalidDefinition as e:
...     print(e)
'finish' is bound twice in the body of Job: first to an event, then to a function. To run the function when the event fires, decorate it with the transition (@source.to(target)) or name it on_finish.

```

Either spelling in the message works:

```py
>>> class Job(StateChart):
...     queued = State(initial=True)
...     running = State()
...     done = State(final=True)
...     start = queued.to(running)
...
...     @running.to(done)
...     def finish(self):
...         print("finished")
...
...     def on_start(self):
...         print("started")

>>> sm = Job()
>>> sm.send("start")
started
>>> sm.send("finish")
finished

```

The other order is rejected when a function defined in that body is used as a callback, by reference
or through a decorator. A callback receives the machine as `self` only while the machine has it
under its name:

```py
>>> try:
...     class Job(StateChart):
...         queued = State(initial=True)
...         done = State(final=True)
...
...         def finish(self):
...             print("finished")
...
...         finish = queued.to(done, on=finish)
... except InvalidDefinition as e:
...     print(e)
'finish' is bound twice in the body of Job: first to a function that is used as a callback, then to an event. To run it when the event fires, name it on_finish. For any other use, give it another name.

```

Rebinding that loses nothing stays legal, such as `go |= b.to(c)`, or a temporary name whose
transitions are collected into another event. So does rebinding plain attributes and methods, and
a callback that comes from elsewhere, such as a method of the model.

A method that nothing else uses, neither a callback nor a `property`, is discarded when an event or
a state takes its name, later in the same class body or, for an event, in a base class. That emits a `NameClashWarning`, a
`UserWarning` from `statemachine.exceptions`:

```py
>>> import warnings

>>> with warnings.catch_warnings(record=True) as caught:
...     warnings.simplefilter("always")
...     class LoudJob(Job):
...         def finish(self):
...             print("FINISHED")

>>> print(caught[0].message)
The method 'finish' of LoudJob is discarded because 'finish' is an event. To run it when the event fires, name it on_finish.

```


(callback-name-collision)=

### `prepare_event` in more than one body

Each nested body has {ref}`its own callback names <nested-callback-names>`, so two bodies may
declare the same one. `prepare_event()` is the exception: it runs for every event of the statechart,
whatever the active states are, so only one body can declare it:

```py
>>> try:
...     class Bad(StateChart):
...         class war(State.Parallel):
...             class quest(State.Compound):
...                 start = State(initial=True)
...
...                 def prepare_event(self):
...                     return {"region": "quest"}
...
...             class battle(State.Compound):
...                 fighting = State(initial=True)
...
...                 def prepare_event(self):
...                     return {"region": "battle"}
... except InvalidDefinition as e:
...     print(e)
Callback 'prepare_event' is declared in more than one body: quest, battle. It runs for every event of the statechart, so declare it only once.

```

### Invalid listener entries

Entries in the `listeners` class attribute must be classes, callables, or
object instances — not primitives like strings or numbers:

```py
>>> try:
...     class Bad(StateChart):
...         listeners = ["not_a_listener"]
...         a = State(initial=True)
...         b = State(final=True)
...         go = a.to(b)
... except InvalidDefinition as e:
...     assert "Invalid entry in 'listeners'" in str(e)

```


## Instance creation validations

These checks run when you instantiate a statechart (call `MyChart()`).
They verify that the runtime wiring is correct — callbacks resolve to
actual methods, boolean expressions parse, etc.


### Callback resolution

Every callback name declared on a transition or state (via `on`, `before`,
`after`, `enter`, `exit`, `cond`, etc.) must resolve to an actual attribute
on the statechart, model, or one of the registered listeners.

```py
>>> class MyChart(StateChart):
...     a = State(initial=True)
...     b = State(final=True)
...     go = a.to(b, on="nonexistent_method")

>>> try:
...     MyChart()
... except InvalidDefinition as e:
...     assert "Did not found name 'nonexistent_method'" in str(e)

```

This validation ensures there are no typos in callback names. It checks all
sources in order: the statechart class itself, then the model (if
provided), then each listener.

```{note}
Convention-based callbacks (like `on_enter_<state>` or `before_<event>`)
are **not** validated — they are optional by design. Only explicitly
declared callback names (passed as strings to `on`, `cond`, etc.) are
checked.
```


### Boolean expression parsing

Guard conditions written as boolean expressions must be syntactically valid:

```py
>>> try:
...     class MyChart(StateChart):
...         a = State(initial=True)
...         b = State(final=True)
...         go = a.to(b, cond="valid_a and valid_b")
...         def valid_a(self):
...             return True
...         def valid_b(self):
...             return True
...     sm = MyChart()
...     sm.send("go")
... except InvalidDefinition:
...     pass  # would fail if expression didn't parse

>>> "b" in sm.configuration_values
True

```

Expressions support `and`, `or`, `not`, and parentheses. See
{ref}`guards` for the full syntax.


## Summary

| Validation                        | When            | Configurable               |
|-----------------------------------|-----------------|----------------------------|
| Exactly one initial state         | Class definition| No                         |
| No transitions from final states  | Class definition| No                         |
| Unreachable states                | Class definition| `validate_disconnected_states` |
| Trap states                       | Class definition| `validate_trap_states`     |
| Final state reachability          | Class definition| `validate_final_reachability` |
| Internal transition targets       | Class definition| No                         |
| Initial transitions have no cond  | Class definition| No                         |
| `donedata` on final states only   | Class definition| No                         |
| Invalid listener entries          | Class definition| No                         |
| States with the same key          | Class definition| No                         |
| Transitions to unknown states     | Class definition| No                         |
| A name bound twice                | Class definition| No                         |
| `prepare_event` in several bodies | Class definition| No                         |
| Callback resolution               | Instance creation | No                       |
| Boolean expression parsing        | Instance creation | No                       |

All configurable flags default to `True`. Set them to `False` on the class
to disable the corresponding check.
