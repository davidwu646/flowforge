# FlowForge Expression Language

`flowforge.expressions` is a dependency-free expression engine for trusted
workflow configuration and untrusted user-authored expressions. It tokenizes,
parses, constant-folds, and evaluates expressions with an immutable AST and no
dynamic Python evaluation. Every stage is bounded by explicit resource limits.

The package is exported from `flowforge.expressions`; the main entry points are
`tokenize`, `parse`, `evaluate`, `evaluate_ast`, `render_template`, and the
`Evaluator`, `EvaluatorLimits`, `FunctionRegistry`, `FunctionLimits`, and AST
classes.

```python
from flowforge.expressions import EvaluatorLimits, evaluate, render_template

context = {
    "user": {"name": "Ada", "roles": ["admin", "editor"]},
    "items": [{"price": 12.5}, {"price": 7.5}],
}

total = evaluate(
    "items.length == 2 ? items[0].price + items[1].price : 0", context
)
assert total == 20.0

message = render_template(
    "Hello, {{ trim(user.name) }}!",
    context,
    escape="html",
)
assert message == "Hello, Ada!"
```

## Package Layout

| Module | Responsibility |
| --- | --- |
| `errors.py` | Structured errors and `SourcePosition` |
| `lexer.py` | Bounded tokenizer and token types |
| `parser.py` | Recursive-descent parser, immutable AST, rendering, variable collection, constant folding |
| `evaluator.py` | Tree-walking evaluator, missing-value modes, sandbox limits, template rendering |
| `functions.py` | Builtin functions, custom registry, value helpers, size checks |
| `__init__.py` | Public exports |

## Lexical Syntax

### Tokens

- **Numbers**: decimal integers and floats written as digits with an optional
  fractional part containing at least one digit after `.`, followed by an
  optional `e`/`E` exponent with an optional sign and at least one digit.
  `1`, `3.14`, `1e3`, and `2.5E-2` are valid; `.5`, `1.`, and hexadecimal
  forms are not single numeric tokens. Numeric literals must be finite;
  overflow to infinity is rejected.
- **Strings**: single- or double-quoted, with no unescaped newline or carriage
  return. Supported escapes are `\\`, `\'`, `\"`, `\/`, `\a`, `\n`, `\r`,
  `\t`, `\b`, `\f`, `\v`, `\0`, `\xNN`, `\uNNNN`, and `\UNNNNNNNN`. Invalid
  escapes, surrogate code points, and values above `U+10FFFF` are rejected.
- **Identifiers**: a Unicode letter or `_`, followed by Unicode letters/digits
  or `_`. Identifiers are case-sensitive. The reserved lowercase keywords are
  `true`, `false`, `null`, `and`, `or`, `not`, and `in`. `True` is an ordinary
  identifier, not a boolean keyword.
- **Non-finite names**: `nan`, `inf`, and `infinity` (case-insensitive) are
  rejected anywhere as identifiers or numeric literals.
- **Operators and punctuation**: `+ - * / // % ** == != < <= > >= ? : ?? ( )
  [ ] , .`
- **Whitespace**: spaces, tabs, line breaks, and other Unicode whitespace are
  ignored between tokens. There is no comment syntax; `//` is floor division.

Token positions are one-based for line and column and zero-based for character
offset. An `EOF` token is always appended and is not counted against
`max_token_count`.

### Grammar

```ebnf
expression     := ternary ;
ternary        := coalesce [ "?" expression ":" ternary ] ;
coalesce       := or { "??" or } ;
or             := and { "or" and } ;
and            := not { "and" not } ;
not            := "not" not | comparison ;
comparison     := additive { comparison_op additive } ;
comparison_op  := "==" | "!=" | "<" | "<=" | ">" | ">="
                | "in" | "not" "in" ;
additive       := multiplicative { ( "+" | "-" ) multiplicative } ;
multiplicative := unary { ( "*" | "/" | "//" | "%" ) unary } ;
unary          := ( "+" | "-" ) unary | power ;
power          := postfix [ "**" unary ] ;
postfix        := primary { "." IDENTIFIER | "[" expression "]" } ;
primary        := NUMBER | STRING | "true" | "false" | "null"
                | IDENTIFIER "(" [ arguments ] ")"
                | IDENTIFIER
                | "(" expression ")"
                | "[" [ list_items ] "]" ;
arguments      := expression { "," expression } [ "," ] ;
list_items     := expression { "," expression } [ "," ] ;
```

Parentheses only group; they do not create a tuple. Trailing commas are
accepted in call argument lists and list literals. There are no dictionary,
tuple, set, or object literals, slices, lambdas, assignments, method calls, or
chained call syntax (`f()()` and `obj.method()` are parse errors). Calls are
only allowed for a bare function identifier followed by `(`.

## Precedence and Associativity

From tightest to loosest binding:

| Level | Operators / forms | Associativity | Notes |
| --- | --- | --- | --- |
| 1 | literals, variables, `( )`, lists, `f(...)`, `.name`, `[index]` | left for postfix | Calls only follow bare identifiers |
| 2 | `**` | right | Right operand accepts unary `+`/`-` |
| 3 | unary `+`, unary `-` | right | Loose than `**` on the left: `-2 ** 2` is `-(2 ** 2)` |
| 4 | `*`, `/`, `//`, `%` | left | Numeric only |
| 5 | `+`, `-` | left | `+` also concatenates strings and lists/tuples |
| 6 | `==`, `!=`, `<`, `<=`, `>`, `>=`, `in`, `not in` | left | No Python-style chained comparison semantics |
| 7 | `not` | right | Loose than comparisons: `not a == b` is `not (a == b)` |
| 8 | `and` | left | Short-circuiting; returns boolean |
| 9 | `or` | left | Short-circuiting; returns boolean |
| 10 | `??` | left | Loose than `or`: `a or b ?? c` is `(a or b) ?? c` |
| 11 | `? :` | right | `a ? b : c ? d : e` is `a ? b : (c ? d : e)` |

Important consequences:

- `1 < 2 < 3` parses as `(1 < 2) < 3`, which then fails at runtime because a
  boolean is not a number. Use `and` for chained bounds.
- `a ? b ? c : d : e` is valid; the true branch is the nested ternary
  `b ? c : d`.
- `??` tests only for `null` (and, in lenient mode, a missing value); it does
  not treat `false`, `0`, or `""` as absent.

## Semantics

### Values and Types

Expression literals produce `null`, `bool`, `int`, `float`, `str`, or `list`.
Context data and custom functions may also supply `tuple` and `dict` values.
Unsupported Python objects are opaque leaves: they are never introspected.
Equality compares opaque objects by identity; most operators and builtins
reject them, and they are rejected when returned as the final expression
result.

Numbers are exact `int` or finite `float` values. Booleans are a distinct type
and are not numeric operands for arithmetic or ordered comparisons, although
`int`, `float`, and `bool` perform explicit conversions.

### Truthiness

Used by `not`, `and`, `or`, and `? :`:

- False: `null`, `false`, `0`, `0.0`, `""`, `[]`, `{}`, and `()`.
- True: `true`, non-zero finite numbers, and non-empty strings or collections.

Non-finite floats and opaque objects raise `TypeEvaluationError` in a boolean
context.

### Operators

- **Arithmetic**: `+ - * / // % **` require finite numbers. `bool` is not a
  number. Division and modulo by zero raise `EvaluationError`. `//` and `%`
  follow Python floor-division and modulo sign rules. `**` is right-associative,
  caps the exponent, rejects complex results, and bounds integer bit length.
- **Concatenation**: `+` also concatenates two strings, or concatenates two
  lists/tuples into a new list. Mixed types are errors. Results are checked
  against string length and collection item limits.
- **Unary**: `+` and `-` require finite numbers; `not` applies truthiness.
- **Logical**: `and` and `or` evaluate left to right and short-circuit. They
  return booleans, not their operands: `0 and 5` is `false`, `1 and 5` is
  `true`, `0 or 5` is `true`.
- **Null coalescing**: `left ?? right` evaluates `right` only when `left` is
  `null` or a lenient-mode missing value. Otherwise it returns the left value
  itself: `0 ?? 5` is `0`, and `false ?? 5` is `false`.
- **Conditional**: `condition ? when_true : when_false` evaluates only the
  selected branch using the truthiness rules above.
- **Equality**: `==` and `!=` compare `int` and `float` numerically by value,
  keep booleans distinct from numbers (`true == 1` is `false`), compare strings
  and null by value, compare lists/tuples recursively (list and tuple are not
  equal), and compare dictionaries by keys and recursive values. Cycles are
  handled safely and comparisons have a fixed budget.
- **Ordering**: `<`, `<=`, `>`, `>=` require two finite numbers (excluding
  booleans) or two strings.
- **Membership**: `in` and `not in` accept a string haystack when the needle is
  also a string, a list/tuple haystack using structural equality, or a dict
  haystack using key lookup. Other haystack or needle combinations are type
  errors.

### Variables, Paths, and Indexing

- A bare identifier reads a top-level key from the context mapping.
- `mapping.key` performs a dictionary key lookup using the exact `dict` type; it
  never resolves Python attributes or methods. `list.length` and
  `tuple.length` are the only pseudo-attributes.
- `target[index]` reads a dict key (must be finite and hashable), or indexes a
  `list`, `tuple`, or `str` with an exact `int` (booleans are rejected).
  Negative indices follow Python semantics. Slice syntax is not supported; use
  `substring` for strings.
- Any variable or dotted attribute whose name starts with `_` is forbidden with
  `SandboxLimitError`, including dunder names and accesses in lenient mode.
  A dictionary key such as `data["__class__"]` is inert mapping data and is
  allowed through bracket lookup.

### Missing-Value Modes

`missing_mode` controls absent variables, dictionary keys, and dotted paths:

- `"strict"` (default): missing variables, keys, and attributes raise
  `MissingVariableError`. An out-of-range sequence index raises
  `EvaluationError`.
- `"lenient"`: missing values become an internal missing sentinel that
  propagates through attribute/index chains and resolves to `null` at the final
  result. `??` treats it like `null`; list literals and call arguments convert
  it to `null`; `not`, logical operators, equality, and ternary treat it like
  `null`. An out-of-range sequence index also becomes missing.

## Builtin Functions

Functions are called by bare name and dispatch only through the configured
`FunctionRegistry`. Builtins accept the exact expression value types described
above; tuple arguments are accepted where sequences are accepted.

| Function | Semantics |
| --- | --- |
| `len(value)` | Length of str, list, tuple, or dict. |
| `upper(text)`, `lower(text)`, `trim(text)` | Case conversion and surrounding-whitespace removal for str. |
| `contains(haystack, needle)` | Substring for str (needle must be str), structural membership for list/tuple, key membership for dict. |
| `starts_with(text, prefix)`, `ends_with(text, suffix)` | String prefix/suffix checks. |
| `replace(text, old, new)` | Replace all occurrences in a str. Empty `old` inserts `new` around characters. |
| `split(text[, separator])` | Split by a non-empty str separator, or by whitespace when omitted or `null`. |
| `join(items, separator)` | Join a list/tuple of strings; separator and collection may be supplied in either order. |
| `substring(text, start[, end])` | Python-style string slice with integer bounds. |
| `abs(number)` | Absolute value of a finite number. |
| `min(...)`, `max(...)` | Minimum/maximum of one or more homogeneous numbers or strings, or of a single non-empty list/tuple. |
| `round(number[, digits])` | Python round semantics (half-to-even); `digits` is in `-15..15`. |
| `floor(number)`, `ceil(number)` | Mathematical floor/ceiling returning int. |
| `int(value)` | Converts bool, int, finite float (toward zero), or a signed base-10 string. |
| `float(value)` | Converts bool, int, finite float, or a finite decimal/exponent string. |
| `str(value)` | Safe textual conversion. Null is `null`, booleans are lowercase, strings stay unquoted, collections render compactly with unquoted strings (this is not JSON). |
| `bool(value)` | Applies expression truthiness rules. |
| `coalesce(value, ...)` | Returns the first non-null argument; at least one argument is required. |
| `default(value, fallback)` | Returns `fallback` only when `value` is null; false and zero are retained. |
| `keys(dict)`, `values(dict)` | Keys or values in insertion order as a list. |
| `get(dict, key[, default])` | Dictionary lookup; returns `default` (or null) when absent. |
| `first(value)`, `last(value)` | First/last item of str, list, or tuple; returns null when empty. |
| `sum(values)` | Sum of a list/tuple of finite numbers; empty list returns `0`. |
| `avg(values)` | Arithmetic mean of a non-empty list/tuple of finite numbers, returned as float. |
| `count(collection[, needle])` | With one argument, returns collection length. With two, counts non-overlapping substr occurrences in str, structural matches in list/tuple, or matching values in a dict. |
| `now_iso()` | Current time from the injectable clock in ISO 8601; naive datetimes are treated as UTC. |
| `date_add_days(text, days)` | Adds whole days (`-1_000_000..1_000_000`) to an ISO 8601 date or datetime and returns ISO text. |
| `format_number(number[, decimals])` | Decimal half-up formatting with comma grouping; `decimals` defaults to `0` and is in `0..15`. |

Additional conversion details:

- `int(str)` strips surrounding whitespace and accepts only an optional sign
  plus ASCII decimal digits (maximum 256 characters). Underscores, decimals,
  and hexadecimal prefixes are rejected.
- `float(str)` strips surrounding whitespace and accepts finite decimal or
  exponent notation (maximum 256 characters); `nan`, `inf`, and overflow are
  rejected.
- `round` uses Python half-to-even rounding, while `format_number` uses decimal
  `ROUND_HALF_UP`; choose according to the required financial semantics.
- `count(dict, needle)` counts matching dictionary values, not keys.

### Custom Functions

Create an empty `FunctionRegistry` or extend `create_builtin_registry()`.
Custom function names must start with an ASCII letter, contain only ASCII
letters, digits, and `_`, be at most 64 characters, and not be reserved
keywords. The registry validates arity, runs an optional trusted validator, and
contains non-expression exceptions as `FunctionError`; expression errors pass
through unchanged. Custom functions receive only their evaluated arguments and
do not receive the expression context.

```python
from flowforge.expressions import FunctionLimits, FunctionRegistry, evaluate

registry = FunctionRegistry(limits=FunctionLimits(max_string_length=100))
registry.register(
    "double",
    lambda value: value * 2,
    min_arity=1,
    max_arity=1,
    description="Double a number.",
)

assert evaluate("double(21)", functions=registry) == 42
```

Validators receive `(arguments, runtime)`, where `runtime` exposes `position`,
`limits`, and `clock`. Registering a duplicate name requires
`allow_overwrite=True`; `unregister`, `contains`, `names`, `get_spec`, `len()`,
and `in` are available for registry inspection.

## Variable Collection and Constant Folding

`collect_variable_references(ast)` returns `VariableReference` records for
maximal static paths such as `input.user.orders[0]` and separately traverses
dynamic index expressions such as `orders[index]`. Function names are not
variables. `collect_variable_roots`, `collect_variable_paths`, and the alias
`collect_variables` provide convenience views.

`fold_constants(ast, *, max_string_length=10_000, max_integer_bits=4_096,
max_power_exponent=64)` folds safe literal-only subtrees without calling
functions. It handles arithmetic, string concatenation, comparisons,
short-circuit logical operators, coalesce, and constant ternaries. Operations
that would divide by zero, overflow, exceed configured caps, or raise runtime
type errors are left for the evaluator.

`evaluate(..., optimize=True)` (the default) folds constants using the active
evaluation limits before walking the AST. `optimize=False` evaluates every AST
node. Folding reduces the number of nodes that consume a step, so `Evaluator`
step counts can differ between modes; both modes enforce the same result and
operation limits.

## Template Rendering

`render_template(template, context=None, *, escape=False, functions=None,
limits=None, missing_mode="strict", optimize=True,
max_interpolations=100)` renders `{{ expression }}` placeholders:

- Literal text is copied unchanged and is never escaped.
- Non-empty expressions are parsed and evaluated independently under the same
  context, registry, missing mode, optimization, and limits.
- A string literal inside an expression may contain `}}` without ending the
  interpolation.
- Unexpected `}}`, unterminated `{{`, and empty interpolations raise
  `TemplateError`.
- Without escaping, `null` renders as an empty string, booleans as
  `true`/`false`, finite numbers via `str`, strings unchanged, and collections
  as compact JSON.
- `escape=True` or `escape="html"` HTML-escapes each rendered value with quote
  escaping; `escape="json"` embeds the raw value as compact JSON (so `null`
  becomes `null` and strings include JSON quotes); a callable receives the
  rendered string and must return a string.
- The template input length, each interpolated value, and the total rendered
  output are bounded. `max_interpolations` caps placeholder count.

```python
from flowforge.expressions import render_template

assert render_template(
    "Hi {{ name }}: {{ count }} items",
    {"name": "Ada", "count": 3},
    escape="html",
) == "Hi Ada: 3 items"

assert render_template("{{ value }}", {"value": None}, escape="json") == "null"
assert render_template("{{ missing }}", missing_mode="lenient") == ""
```

## Resource Limits and Errors

All defaults are intentionally conservative and can be tightened through
`EvaluatorLimits`, `FunctionLimits`, and parser/lexer keyword arguments.

| Stage / object | Default limit |
| --- | --- |
| Lexer | `10_000` input characters, `2_048` non-EOF tokens, `256` characters per numeric literal |
| Parser | depth `128`, AST nodes `4_096`, folded constant string `10_000`, integer bits `4_096`, power exponent `64` |
| Evaluator | `10_000` steps, power exponent `64`, `100` template interpolations |
| Function limits | string `10_000`, collection items `1_000`, collection depth `64`, result size `100_000`, integer bits `4_096` |
| Registration and functions | name length `64`; `round`/`format_number` digits bounded; `date_add_days` bounded to `1_000_000` days |

`EvaluatorLimits` combines parse and evaluation limits and carries a
`FunctionLimits` instance. Result size is measured in deterministic local units
(characters, collection entries, integer byte equivalents, and small scalar
units), not by serializing the value. Cycles are visited once.

Error hierarchy:

- `ExpressionError` (also a `FlowForgeError` and `ValueError`)
  - `LexError`
  - `ParseError`, `ParseLimitError`
  - `EvaluationError`
    - `MissingVariableError`
    - `TypeEvaluationError`
    - `SandboxLimitError`
      - `StepLimitError`, `ResultSizeError`
    - `FunctionError`
      - `UnknownFunctionError`, `FunctionArityError`
      - `FunctionTypeError` (also a `TypeEvaluationError`)
  - `FunctionRegistrationError`
  - `TemplateError`

Errors expose a stable `code`, a message, structured `details`, and a
`SourcePosition` when available. `SourcePosition` has one-based `line` and
`column`, zero-based `offset`, and `to_dict()`.

## Security Model

- **No dynamic code execution**: expressions are tokenized, parsed into frozen
  dataclasses, and interpreted. The implementation never calls `eval`, `exec`,
  `compile`, or `getattr` on user-controlled values.
- **No Python attribute or method access**: dotted access is a dictionary key
  lookup or the list/tuple `length` pseudo-property only. Exact container types
  are required; subclasses are opaque. Private/dunder variable and attribute
  names are rejected before resolution, including on missing targets.
- **No implicit user code**: equality, truthiness, comparisons, membership, and
  numeric coercion use type checks and engine-defined behavior rather than
  calling user-defined `__eq__`, `__bool__`, or similar methods.
- **Function allowlist**: only explicitly registered functions can be called.
  Unknown names raise `UnknownFunctionError`; custom functions are trusted code
  supplied by the host, run with validated arguments, and have their results
  checked against function limits.
- **Bounded resource use**: input length, token count, AST size/depth, step
  budget, exponent, numeric bits, string/collection/result sizes, template
  interpolations, and rendered output are all capped. Constant folding obeys
  the active evaluation limits and never bypasses them.
- **Safe template escaping**: HTML escaping is opt-in per value while literal
  template text is preserved; JSON escaping failures raise typed expression
  errors rather than leaking raw serializer exceptions.

## Examples

```python
from flowforge.expressions import (
    EvaluatorLimits,
    FunctionLimits,
    MissingVariableError,
    evaluate,
    parse,
    to_source,
)

context = {
    "order": {
        "status": "paid",
        "items": [{"qty": 2, "price": 5.0}, {"qty": 1, "price": 3.5}],
        "coupon": None,
    },
    "limits": {"max_items": 3},
}

# Indexing, pseudo-attribute length, ternary, and builtin functions.
assert evaluate(
    "order.items.length <= limits.max_items ? "
    "sum([order.items[0].qty, order.items[1].qty]) : 0",
    context,
) == 3

# Null coalescing and default values.
assert evaluate("order.coupon ?? 'none'", context) == "none"
assert evaluate("default(order.coupon, 0)", context) == 0

# Strict vs lenient access, and short-circuiting.
try:
    evaluate("order.missing")
except MissingVariableError as error:
    assert error.details["path"] == "order.missing"

assert evaluate("order.missing ?? 'fallback'", context, missing_mode="lenient") == "fallback"

# Custom limits apply to both folded constants and evaluated results.
strict_limits = EvaluatorLimits(
    function_limits=FunctionLimits(max_string_length=4),
)
assert evaluate("upper('ok')", limits=strict_limits) == "OK"

# AST rendering and constant folding.
ast = parse("(1 + 2) * 3")
assert to_source(ast) == "(1 + 2) * 3"
assert evaluate("1 + 2 * 3") == 7
```
