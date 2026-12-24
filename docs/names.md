(names)=

# Names in a statechart

A class body holds states, events, callbacks and your own methods, and the machine has
attributes of its own, such as `model` and `send()`. All of them are found by name. This page
says who owns which name, and what happens when two of them meet.

| Names | Owner | Examples |
|---|---|---|
| Attributes of `StateChart` | The library | `send`, `model`, `states`, `configuration`, `name` |
| Ids of states and events | You | `draft`, `submit` |
| Callback conventions | You write them, the library calls them | `on_submit`, `on_enter_draft`, `before_transition` |
| Any other name | You | `log`, `_prepare`, `is_ready` |

In short:

1. Every state and event is found by id, whatever its name is.
2. A state or event may be named like a library attribute. The statechart works, and the class
   definition warns.
3. The library calls the callbacks described in [](actions.md), and the names you pass
   yourself, as in `cond="is_ready"`.
4. Any other method or attribute is yours: the library does not call it or replace it.


## States and events

`sm.draft` and `sm.submit()` are shortcuts. The id always works, also when the name is only
known at runtime:

```py
>>> from statemachine import State, StateChart

>>> class Order(StateChart):
...     draft = State(initial=True)
...     sent = State(final=True)
...     submit = draft.to(sent)

>>> sm = Order()
>>> sm.states["draft"].is_active
True

>>> sm.send("submit")
>>> sm.configuration_values
OrderedSet(['sent'])

```

See {ref}`states-by-id` and {ref}`triggering-events`.


(library-names)=

## A state or event named like a library attribute

The state or event works by id, and the class definition emits a `NameClashWarning` that says
what happens to the attribute:

- For most names the library attribute stays, and the state or event gets no shortcut.
- For names that the library can do without, such as `name`, `id` or `raise_`, the state or event
  replaces the attribute, as in earlier versions. When the attribute is a setting, such as
  `catch_errors_as_events`, the setting is then read as enabled.

```py
>>> import warnings
>>> from statemachine.exceptions import NameClashWarning

>>> with warnings.catch_warnings(record=True) as caught:
...     warnings.simplefilter("always")
...     class Parcel(StateChart):
...         packed = State(initial=True)
...         model = State()
...         name = State(final=True)
...         configuration = packed.to(model)
...         deliver = model.to(name)

>>> for warning in caught:
...     print(warning.message)
State 'model' of Parcel has the name of a library attribute, so Parcel gets no 'model' shortcut. Use sm.states['model'].
State 'name' of Parcel replaces the library attribute 'name'. Rename it if you need the attribute.
Event 'configuration' of Parcel has the name of a library attribute, so Parcel gets no 'configuration' shortcut. Use sm.send('configuration').

>>> sm = Parcel()
>>> sm.send("configuration")
>>> sm.states["model"].is_active
True

```

An event named `send` is the one case without a spelling by id: `sm.send(...)` triggers that
event, so rename it to send any other event by id.

The name `__statechart__` is reserved: a state or event at any level, or an attribute of the
statechart, with this name raises `InvalidDefinition`.

Ids that arrive as data never warn and never replace a library attribute. This covers SCXML,
JSON and YAML documents, `create_machine_class_from_definition()` and `States.from_enum()`.


## Callbacks

The names that the library looks for are the ones listed in [](actions.md): `on_<event>()`,
`before_<event>()`, `on_enter_<state>()`, the generic ones such as `on_transition()`, and the
others described there. They bind only to {ref}`callables <convention-callables>`, so a plain
data attribute named `on_hold` is not an action.

A name you pass yourself, as in `cond="is_ready"` or `on="log"`, can be any method, attribute
or property.

Callbacks receive the parameters they ask for by name, and some of these names are taken by the
library: a `source` that you send with an event is dropped, and the callback receives the source
state. See {ref}`the list of these names <reserved-parameter-names>`.


## Your own methods

Any other name is free, private ones included:

```py
>>> class Invoice(StateChart):
...     draft = State(initial=True)
...     sent = State(final=True)
...     submit = draft.to(sent)
...
...     def _setup(self):
...         return "ready to print"
...
...     def on_submit(self):
...         return self._setup()

>>> Invoice().send("submit")
'ready to print'

```

A method with the name of a `StateChart` attribute overrides it, as in any Python class.

A method declared in a nested body is shared with the whole statechart, unless another body, a
state, an event or the library has the name. A helper named `send` is then found by name only from
the states of its body, and `sm.send()` still sends events. See {ref}`nested-callback-names`.

A nested `__str__`, or another special method that `StateChart` has, does not change the statechart,
and emits the warning. Declare it in the statechart's class body.


## Other clashes that warn

`NameClashWarning` covers other clashes in a class body:

- A plain `name` or `id` attribute has no effect, because the library sets both from the
  class name.
- A guard named like an event sends that event each time the guard is evaluated.
- A method named like an event is discarded, whether the event is inherited or comes later in the
  class body. So is a method whose name a state takes later. A method that something else keeps,
  such as a `property`, is not discarded and does not warn. See {ref}`rebound-names`.
- A child state named like an attribute that every state has, such as `exit`, gets no shortcut
  on its compound state. See {ref}`compound-states`.
- A method of a nested body named like an attribute of the machine is only found from its body.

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

A name used twice in one class body can also be an error. When the second use would leave the
statechart wrong, the class raises `InvalidDefinition`. Two examples are `go = a.to(b)` followed by
`def go(self)`, and `def go(self)` followed by `go = a.to(b, on=go)`. See {ref}`rebound-names`, and {ref}`repeated-state-keys` for two states
with one id.


(name-clash-warning)=

## Silence the warning, or make it an error

`NameClashWarning` is a `UserWarning`, so the standard filters apply. For one statechart, wrap its
class statement:

```py
>>> with warnings.catch_warnings():
...     warnings.simplefilter("ignore", NameClashWarning)
...     class Quote(StateChart):
...         draft = State(initial=True)
...         model = State(final=True)
...         finish = draft.to(model)

```

For the whole program, filter the category once, before the statecharts are imported. Use `"ignore"`
to silence it, or `"error"` to reject every clash:

```py
>>> with warnings.catch_warnings():
...     warnings.filterwarnings("error", category=NameClashWarning)
...     try:
...         class Quote(StateChart):
...             draft = State(initial=True)
...             model = State(final=True)
...             finish = draft.to(model)
...     except NameClashWarning as e:
...         print(e)
State 'model' of Quote has the name of a library attribute, so Quote gets no 'model' shortcut. Use sm.states['model'].

```

The warning is reported at the class statement, so the `module` argument of `filterwarnings()`
limits the filter to the statecharts of one module. The exception is a statechart whose metaclass
overrides `__init__` or a step of the class creation: the warning is then reported at the line of
the metaclass that calls the library, as in `super().__init__(...)`.
