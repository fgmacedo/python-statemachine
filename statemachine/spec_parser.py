import ast
import operator
import re
from collections.abc import Callable
from functools import reduce
from inspect import iscoroutine
from typing import Any

replacements = {"!": "not ", "^": " and ", "v": " or "}

pattern = re.compile(r"\!(?!=)|\^|\bv\b")

comparison_repr = {
    operator.eq: "==",
    operator.ne: "!=",
    operator.gt: ">",
    operator.ge: ">=",
    operator.lt: "<",
    operator.le: "<=",
}


class UnsupportedExpression(ValueError):
    """The expression contains a structure that is not on the parser allowlist.

    Distinguishes a rejected expression from errors raised by the ``variable_hook``
    while resolving names, so callers can report each one properly. Inherits from
    ``ValueError`` to keep the previous behavior for callers catching it.
    """


def _unique_key(left, right, operator) -> str:
    left_key = getattr(left, "unique_key", "")
    right_key = getattr(right, "unique_key", "")
    return f"{left_key} {operator} {right_key}"


def _any_coroutine(*parts: Callable) -> bool:
    return any(getattr(part, "is_coroutine", False) for part in parts)


def awaited_in_guard(value: Any) -> bool:
    """Whether a restricted guard awaits an intermediate value.

    Coroutines come from async callables/properties; other awaitables (e.g. a
    ``Future`` held on the model) are treated as plain values.
    """
    return iscoroutine(value)


def replace_operators(expr: str) -> str:
    # preprocess the expression adding support for classical logical operators
    def match_func(match):
        return replacements[match.group(0)]

    return pattern.sub(match_func, expr)


def custom_not(predicate: Callable) -> Callable:
    def decorated(*args, **kwargs):
        result = predicate(*args, **kwargs)
        if awaited_in_guard(result):

            async def _negate():
                return not await result

            return _negate()
        return not result

    decorated.__name__ = f"not({predicate.__name__})"
    unique_key = getattr(predicate, "unique_key", "")
    decorated.unique_key = f"not({unique_key})"  # type: ignore[attr-defined]
    decorated.is_coroutine = _any_coroutine(predicate)  # type: ignore[attr-defined]
    return decorated


def custom_and(left: Callable, right: Callable) -> Callable:
    def decorated(*args, **kwargs):
        left_result = left(*args, **kwargs)
        if awaited_in_guard(left_result):

            async def _async_and():
                lr = await left_result
                if not lr:
                    return lr
                rr = right(*args, **kwargs)
                if awaited_in_guard(rr):
                    return await rr
                return rr

            return _async_and()
        if not left_result:
            return left_result
        return right(*args, **kwargs)

    decorated.__name__ = f"({left.__name__} and {right.__name__})"
    decorated.unique_key = _unique_key(left, right, "and")  # type: ignore[attr-defined]
    decorated.is_coroutine = _any_coroutine(left, right)  # type: ignore[attr-defined]
    return decorated


def custom_or(left: Callable, right: Callable) -> Callable:
    def decorated(*args, **kwargs):
        left_result = left(*args, **kwargs)
        if awaited_in_guard(left_result):

            async def _async_or():
                lr = await left_result
                if lr:
                    return lr
                rr = right(*args, **kwargs)
                if awaited_in_guard(rr):
                    return await rr
                return rr

            return _async_or()
        if left_result:
            return left_result
        return right(*args, **kwargs)

    decorated.__name__ = f"({left.__name__} or {right.__name__})"
    decorated.unique_key = _unique_key(left, right, "or")  # type: ignore[attr-defined]
    decorated.is_coroutine = _any_coroutine(left, right)  # type: ignore[attr-defined]
    return decorated


def build_constant(constant) -> Callable:
    def decorated(*args, **kwargs):
        return constant

    decorated.__name__ = str(constant)
    decorated.unique_key = str(constant)  # type: ignore[attr-defined]
    return decorated


class Functions:
    registry: dict[str, Callable] = {}

    @classmethod
    def register(cls, id) -> Callable:
        def register(func):
            cls.registry[id] = func
            return func

        return register

    @classmethod
    def get(cls, func_id):
        func_id = func_id.lower()
        if func_id not in cls.registry:
            raise UnsupportedExpression(f"Unsupported function: {func_id}")
        return cls.registry[func_id]


class InState:
    def __init__(self, machine):
        self.machine = machine

    def __call__(self, *state_ids: str):
        return set(state_ids).issubset({s.id for s in self.machine.configuration})


@Functions.register("in")
def build_in_call(*state_ids: str) -> Callable:
    if not state_ids or not all(isinstance(state_id, str) for state_id in state_ids):
        raise UnsupportedExpression("In() requires one or more state ids, given as strings")

    state_ids_set = set(state_ids)

    def decorated(*args, **kwargs):
        machine = kwargs["machine"]
        return InState(machine)(*state_ids)

    decorated.__name__ = f"in({state_ids_set})"
    decorated.unique_key = f"in({state_ids_set})"  # type: ignore[attr-defined]
    return decorated


def _combine(
    parts: "list[Callable]", combine: Callable, await_if: "Callable[[Any], bool] | None"
) -> Callable:
    """Evaluate ``parts`` left-to-right and pass the values to ``combine``."""
    if await_if is None:
        return lambda *args, **kwargs: combine(*[part(*args, **kwargs) for part in parts])

    def awaiting(*args, **kwargs):
        values = []
        for part in parts:
            value = part(*args, **kwargs)
            if await_if(value):
                return _combine_awaiting(parts, combine, await_if, values, value, args, kwargs)
            values.append(value)
        return combine(*values)

    return awaiting


async def _combine_awaiting(parts, combine, await_if, values, pending, args, kwargs):
    values.append(await pending)
    for part in parts[len(values) :]:
        value = part(*args, **kwargs)
        values.append(await value if await_if(value) else value)
    return combine(*values)


def build_custom_operator(operator) -> Callable:
    operator_repr = comparison_repr[operator]

    def compare(left_value, right_value):
        return bool(operator(left_value, right_value))

    def custom_comparator(left: Callable, right: Callable) -> Callable:
        decorated = _combine([left, right], compare, awaited_in_guard)
        decorated.__name__ = f"({left.__name__} {operator_repr} {right.__name__})"
        decorated.unique_key = _unique_key(left, right, operator_repr)  # type: ignore[attr-defined]
        decorated.is_coroutine = _any_coroutine(left, right)  # type: ignore[attr-defined]
        return decorated

    return custom_comparator


def build_binop(op_fn, left: Callable, right: Callable, await_if: "Callable | None") -> Callable:
    decorated = _combine([left, right], op_fn, await_if)
    decorated.__name__ = f"({left.__name__} {op_fn.__name__} {right.__name__})"
    return decorated


def build_unaryop(op_fn, operand: Callable, await_if: "Callable | None") -> Callable:
    decorated = _combine([operand], op_fn, await_if)
    decorated.__name__ = f"{op_fn.__name__}({operand.__name__})"
    return decorated


def build_collection(
    factory, item_exprs: "list[Callable]", await_if: "Callable | None"
) -> Callable:
    def collect(*items):
        _check_value_size(list(items), "collection")
        return factory(items)

    decorated = _combine(item_exprs, collect, await_if)
    decorated.__name__ = f"{factory.__name__}(...)"
    return decorated


def build_dict(
    key_exprs: "list[Callable]", value_exprs: "list[Callable]", await_if: "Callable | None"
) -> Callable:
    def collect(*keys_and_values):
        items = list(zip(keys_and_values[::2], keys_and_values[1::2], strict=True))
        _check_value_size(items, "dict")
        return dict(items)

    pairs = zip(key_exprs, value_exprs, strict=True)
    decorated = _combine([part for pair in pairs for part in pair], collect, await_if)
    decorated.__name__ = "dict(...)"
    return decorated


def build_subscript(
    value_expr: Callable, slice_expr: Callable, await_if: "Callable | None"
) -> Callable:
    decorated = _combine([value_expr, slice_expr], operator.getitem, await_if)
    decorated.__name__ = f"{value_expr.__name__}[{slice_expr.__name__}]"
    return decorated


def build_attribute(value_expr: Callable, attr: str, await_if: "Callable | None") -> Callable:
    decorated = _combine([value_expr], lambda value: getattr(value, attr), await_if)
    decorated.__name__ = f"{value_expr.__name__}.{attr}"
    return decorated


def build_expression(  # noqa: C901
    node,
    variable_hook,
    operator_mapping,
    allow_value_nodes: bool = False,
    await_if: "Callable[[Any], bool] | None" = None,
):
    """Build a callable from an AST node using an allowlist of allowed structures.

    Args:
        allow_value_nodes: when ``True``, value-producing structures (arithmetic,
            collections, subscript, attribute read) are also accepted. The DSL
            boolean-guard parser keeps this ``False`` so non-boolean expressions
            (e.g. ``a * b``, ``{}``) remain rejected; the SCXML datamodel parser
            (:func:`parse_expr`) sets it ``True``.
        await_if: predicate for values that value-producing nodes await. ``None``
            awaits nothing.
    """

    def recurse(child):
        return build_expression(
            child, variable_hook, operator_mapping, allow_value_nodes, await_if
        )

    match node:
        case ast.BoolOp():
            # `and` / `or` operations
            operator_fn = operator_mapping[type(node.op)]
            left_expr = recurse(node.values[0])
            for right in node.values[1:]:
                right_expr = recurse(right)
                left_expr = operator_fn(left_expr, right_expr)
            return left_expr
        case ast.Compare():
            # `==` / `!=` / `>` / `<` / `>=` / `<=` operations
            expressions = []
            left_expr = recurse(node.left)
            for right_op, right in zip(node.ops, node.comparators, strict=True):
                right_expr = recurse(right)
                operator_fn = operator_mapping[type(right_op)]
                expression = operator_fn(left_expr, right_expr)
                left_expr = right_expr
                expressions.append(expression)
            return reduce(custom_and, expressions)
        case ast.Call(func=ast.Name(id=func_id), args=args, keywords=keywords):
            # Only allowlisted functions from the registry (e.g. ``In(...)``) are
            # callable. Method calls (``obj.method()``) have an ``ast.Attribute``
            # func and fall through to the ``case _`` guard below — this prevents
            # using calls as a sandbox-escape vector.
            constructor = Functions.get(func_id)
            params = [arg.value for arg in args if isinstance(arg, ast.Constant)]
            if keywords or len(params) != len(args):
                raise UnsupportedExpression(
                    f"{func_id}() only accepts constant positional arguments"
                )
            return constructor(*params)
        case ast.UnaryOp(op=ast.Not()):
            return operator_mapping[type(node.op)](recurse(node.operand))
        case ast.UnaryOp(op=(ast.USub() | ast.UAdd())) if allow_value_nodes:
            return build_unaryop(unary_operators[type(node.op)], recurse(node.operand), await_if)
        case ast.BinOp() if allow_value_nodes:
            op_type = type(node.op)
            if op_type not in binary_operators:
                # e.g. bitwise ``^``/``|``/``<<`` are outside the allowlist. (``**`` and ``*``
                # are allowed but magnitude-capped, see ``binary_operators``.)
                raise ValueError(f"Binary operator '{op_type.__name__}' is not allowed")
            return build_binop(
                binary_operators[op_type], recurse(node.left), recurse(node.right), await_if
            )
        case ast.List(elts=elts) if allow_value_nodes:
            return build_collection(list, [recurse(e) for e in elts], await_if)
        case ast.Tuple(elts=elts) if allow_value_nodes:
            return build_collection(tuple, [recurse(e) for e in elts], await_if)
        case ast.Set(elts=elts) if allow_value_nodes:
            return build_collection(set, [recurse(e) for e in elts], await_if)
        case ast.Dict(keys=keys, values=values) if allow_value_nodes and all(
            key is not None for key in keys
        ):
            # ``key is not None`` rejects dict unpacking (``{**other}``), whose key
            # node is ``None``.
            return build_dict(
                [recurse(key) for key in keys], [recurse(value) for value in values], await_if
            )
        case ast.Subscript() if allow_value_nodes:
            return build_subscript(recurse(node.value), recurse(node.slice), await_if)
        case ast.Attribute(attr=attr) if allow_value_nodes:
            # Block dunder/private attribute access (``__class__``, ``__globals__``,
            # ...), the classic sandbox-escape chain. Subscript is allowed because,
            # without underscore-attribute access or method calls, it cannot reach
            # type objects.
            if attr.startswith("_"):
                raise UnsupportedExpression(f"Attribute access to '{attr}' is not allowed")
            return build_attribute(recurse(node.value), attr, await_if)
        case ast.Name(id=name):
            return variable_hook(name)
        case ast.Constant(value=value):
            return build_constant(value)
        case _:
            raise UnsupportedExpression(
                f"Unsupported expression structure: {node.__class__.__name__}"
            )


def parse_boolean_expr(expr, variable_hook, operator_mapping):
    """Parses the expression into an AST and build a custom expression tree"""
    if expr.strip() == "":
        raise SyntaxError("Empty expression")

    # Optimization: a lone identifier can only be a variable name, so there is
    # nothing to parse. Anything else (operators, comparisons, spaces, calls)
    # goes through the parser.
    if expr.isidentifier():
        return variable_hook(expr)
    expr = replace_operators(expr)
    tree = ast.parse(expr, mode="eval")
    return build_expression(tree.body, variable_hook, operator_mapping)


def names_in_boolean_expr(expr: str) -> "set[str]":
    """Variable names that :func:`parse_boolean_expr` would resolve in ``expr``."""
    try:
        tree = ast.parse(replace_operators(expr), mode="eval")
    except SyntaxError:
        return set()
    return {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}


def parse_expr(expr: str, variable_hook: Callable, await_parts: bool = False) -> Callable:
    """Parse a value expression into a callable using the restricted AST allowlist.

    Unlike :func:`parse_boolean_expr`, this does not apply the DSL operator
    replacement (``!``/``^``/``v``) and does not coerce the top-level result to
    ``bool`` — it returns the raw evaluated value. Used to safely evaluate SCXML
    datamodel expressions (``<assign>``, ``<send>``, ``<foreach>``, ``<data>``)
    without :func:`eval`.

    Raises:
        ValueError: if the expression uses a structure outside the allowlist
            (e.g. attribute access to dunders, method calls, lambdas).
        SyntaxError: if the expression is empty or not valid Python.
    """
    if expr.strip() == "":
        raise SyntaxError("Empty expression")
    tree = ast.parse(expr, mode="eval")
    await_if = awaited_in_guard if await_parts else None
    compiled: Callable = build_expression(
        tree.body, variable_hook, operator_mapping, allow_value_nodes=True, await_if=await_if
    )
    return compiled


operator_mapping = {
    ast.Or: custom_or,
    ast.And: custom_and,
    ast.Not: custom_not,
    ast.GtE: build_custom_operator(operator.ge),
    ast.Gt: build_custom_operator(operator.gt),
    ast.LtE: build_custom_operator(operator.le),
    ast.Lt: build_custom_operator(operator.lt),
    ast.Eq: build_custom_operator(operator.eq),
    ast.NotEq: build_custom_operator(operator.ne),
}

# Result-size caps for the values an expression can build cheaply. Ordinary arithmetic and
# collections are well under these; the caps only reject the denial-of-service forms (giant
# bignums, giant or deeply shared sequences and collections).
_MAX_POW_RESULT_BITS = 4096
_MAX_VALUE_SIZE = 1_000_000

_TEXT_TYPES = (str, bytes, bytearray)
_SEQUENCE_TYPES = (*_TEXT_TYPES, list, tuple)
_CONTAINER_TYPES = (list, tuple, set, frozenset)


def _value_size(value) -> int:
    """Size of ``value`` counting a shared reference every time it appears.

    ``[[0] * 1000] * 1000`` holds a thousand references to one list, so it is cheap to build,
    but comparing, hashing or printing it walks a million elements. That walked size is what
    is measured here, in elements, characters or bytes, memoized by identity so the
    measurement itself stays cheap.
    """
    memo: "dict[int, int]" = {}

    def size(item) -> int:
        key = id(item)
        if key in memo:
            return memo[key]
        memo[key] = 1
        if isinstance(item, _TEXT_TYPES):
            total = len(item)
        elif isinstance(item, int):
            total = item.bit_length() // 8
        elif isinstance(item, dict):
            total = sum(size(k) + size(v) for k, v in item.items())
        elif isinstance(item, _CONTAINER_TYPES):
            total = sum(size(element) for element in item)
        else:
            total = 1
        memo[key] = max(total, 1)
        return memo[key]

    return size(value)


def _check_value_size(value, what: str):
    if _value_size(value) > _MAX_VALUE_SIZE:
        raise ValueError(f"{what} is too large for the restricted evaluator")


def _guarded_pow(base, exp):
    """``**`` with a magnitude cap (GHSA-r8gj-366q-cgvj).

    ``int ** int`` can allocate a giant bignum from a tiny expression (``9**9**9`` is a
    ~370-million-digit number). The result size is estimated *before* computing, so the
    allocation never happens. Non-integer operands (floats overflow to ``inf`` instead of
    growing without bound) are passed straight through.
    """
    if isinstance(base, int) and isinstance(exp, int) and exp > 0 and base not in (0, 1, -1):
        if base.bit_length() * exp > _MAX_POW_RESULT_BITS:
            raise ValueError("'**' result is too large for the restricted evaluator")
    return operator.pow(base, exp)


def _guarded_mul(a, b):
    """``*`` with a result-size cap (GHSA-r8gj-366q-cgvj).

    ``seq * n`` (list/str/bytes/tuple times an int) can allocate an enormous object from a
    12-character expression (``[0]*20000000``), and repeatedly squaring an ``int`` doubles its
    size every time. The result size is checked *before* allocating. Other operands (floats)
    are passed straight through.
    """
    if isinstance(a, int) and isinstance(b, int):
        if a.bit_length() + b.bit_length() > _MAX_POW_RESULT_BITS:
            raise ValueError("'*' result is too large for the restricted evaluator")
    for seq, n in ((a, b), (b, a)):
        if isinstance(seq, _SEQUENCE_TYPES) and isinstance(n, int):
            if n > 0 and n * _value_size(seq) > _MAX_VALUE_SIZE:
                raise ValueError("'*' repetition is too large for the restricted evaluator")
    return operator.mul(a, b)


def _guarded_add(a, b):
    """``+`` with a sequence-length cap: repeated ``x + x`` doubles a sequence every time."""
    sizes = [_value_size(x) for x in (a, b) if isinstance(x, _SEQUENCE_TYPES)]
    if len(sizes) == 2 and sum(sizes) > _MAX_VALUE_SIZE:
        raise ValueError("'+' result is too large for the restricted evaluator")
    return operator.add(a, b)


def _guarded_mod(a, b):
    """``%`` restricted to numbers.

    printf-style formatting (``'%2000000000d' % 0``) allocates whatever field width the
    expression asks for, so it is rejected on ``str``/``bytes`` operands.
    """
    if isinstance(a, _TEXT_TYPES):
        raise ValueError("'%' string formatting is not allowed by the restricted evaluator")
    return operator.mod(a, b)


# ``**``, ``*``, ``+`` and ``%`` stay available for ordinary arithmetic but are wrapped so a
# tiny untrusted expression cannot exhaust CPU/memory (GHSA-r8gj-366q-cgvj). ``trusted=True``
# uses the full Python evaluator instead, without these caps.
binary_operators = {
    ast.Add: _guarded_add,
    ast.Sub: operator.sub,
    ast.Mult: _guarded_mul,
    ast.Div: operator.truediv,
    ast.FloorDiv: operator.floordiv,
    ast.Mod: _guarded_mod,
    ast.Pow: _guarded_pow,
}

unary_operators = {
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}
