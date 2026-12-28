"""Safe data transformation built-in nodes.

The nodes in this module share a strict configuration model and never evaluate
caller-supplied Python.  ``json_extract`` implements a documented JSONPath-lite
subset, ``template_render`` resolves placeholders with HTML escaping by
default, ``aggregate`` computes scalar statistics over a list, and ``pivot``,
``flatten`` and ``unflatten`` provide bounded structural transforms.
"""

from __future__ import annotations

import copy
import html
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from ..engine.context import ExecutionContext
from ..engine.models import _thaw_json
from .errors import NodeConfigError, NodeExecutionError
from .paths import coerce_bool, resolve_value

MAX_TRANSFORM_DEPTH = 64
_MAX_TEMPLATE_BYTES = 1_048_576
_MAX_SEGMENTS = 128
_MAX_EXPANDED_NODES = 100_000
_PLACEHOLDER_PATTERN = re.compile(r"\{\{(.*?)\}\}", re.DOTALL)
_BARE_NAME_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_-]*$")
_IDENT_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_-]*")
_INT_PATTERN = re.compile(r"^(?:0|[1-9][0-9]*)$", re.ASCII)
_AGGREGATE_OPS = frozenset({"sum", "avg", "min", "max", "count"})
_MISSING = object()


def _error(kind: str, message: str, *, error_type: type[Exception] = NodeConfigError, **details: Any) -> Exception:
    payload: dict[str, Any] = {"kind": kind, **details}
    return error_type(message, details=payload)


def _require_mapping(value: Any, *, kind: str, field: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise _error(kind, f"{kind} {field} must be an object", field=field, value_type=type(value).__name__)
    if any(not isinstance(key, str) for key in value):
        raise _error(kind, f"{kind} {field} keys must be strings", field=field)
    return value


def _require_sequence(value: Any, *, kind: str, field: str) -> Sequence[Any]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise _error(kind, f"{kind} {field} must be a list", field=field, value_type=type(value).__name__)
    return value


def _check_depth(value: Any, *, max_depth: int = MAX_TRANSFORM_DEPTH) -> None:
    stack: list[tuple[Any, int]] = [(value, 0)]
    visited = 0
    while stack:
        current, depth = stack.pop()
        visited += 1
        if visited > _MAX_EXPANDED_NODES:
            raise _error("transform", "transform input exceeds the node expansion limit", error_type=NodeExecutionError, max_nodes=_MAX_EXPANDED_NODES)
        if depth > max_depth:
            raise _error("transform", f"transform input exceeds maximum depth {max_depth}", error_type=NodeExecutionError, max_depth=max_depth)
        if isinstance(current, Mapping):
            stack.extend((item, depth + 1) for item in current.values())
        elif isinstance(current, list):
            stack.extend((item, depth + 1) for item in current)


# ---------------------------------------------------------------------------
# JSONPath-lite parser and evaluator (no eval / no attribute access)
# ---------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class _Segment:
    kind: str
    value: Any = None
    extra: Any = None


@dataclass(frozen=True, slots=True)
class _CompiledPath:
    expression: str
    segments: tuple[_Segment, ...]


def _is_ident_start(char: str) -> bool:
    return char.isalpha() or char == "_"


def _is_ident_char(char: str) -> bool:
    return char.isalnum() or char in "_-"


class _PathParser:
    def __init__(self, expression: str) -> None:
        self.expression = expression
        self.position = 0
        self.length = len(expression)

    def parse(self) -> _CompiledPath:
        if self.length == 0 or self.length > 512:
            raise _error("json_extract", "json_extract path must be between 1 and 512 characters", field="path")
        if self.expression[0] != "$":
            raise _error("json_extract", "json_extract path must start with '$'", field="path", expression=self.expression)
        self.position = 1
        segments: list[_Segment] = []
        while self.position < self.length:
            if self.expression.startswith("..", self.position):
                self.position += 2
                if self.position >= self.length:
                    raise _error("json_extract", "json_extract path cannot end with '..'", field="path", position=self.position)
                segments.append(_Segment("recursive"))
                if self.expression[self.position] not in ".[":
                    segments.append(self._parse_child())
                continue
            segment = self._parse_segment()
            segments.append(segment)
            if len(segments) > _MAX_SEGMENTS:
                raise _error("json_extract", "json_extract path has too many segments", field="path", max_segments=_MAX_SEGMENTS)
        return _CompiledPath(self.expression, tuple(segments))

    def _parse_segment(self) -> _Segment:
        char = self.expression[self.position]
        if char == ".":
            self.position += 1
            if self.position < self.length and self.expression[self.position] == ".":
                self.position += 1
                return _Segment("recursive")
            return self._parse_child()
        if char == "[":
            return self._parse_bracket()
        raise _error("json_extract", "unsupported json_extract path syntax", field="path", position=self.position, expression=self.expression)

    def _parse_child(self) -> _Segment:
        if self.position >= self.length:
            raise _error("json_extract", "json_extract path cannot end with '.'", field="path", position=self.position)
        char = self.expression[self.position]
        if char == "*":
            self.position += 1
            return _Segment("wildcard")
        match = _IDENT_PATTERN.match(self.expression, self.position)
        if match is None:
            raise _error("json_extract", "invalid json_extract field name", field="path", position=self.position, expression=self.expression)
        self.position = match.end()
        return _Segment("field", match.group(0))

    def _parse_bracket(self) -> _Segment:
        self.position += 1
        if self.position >= self.length:
            raise _error("json_extract", "unterminated '[' in json_extract path", field="path", position=self.position)
        if self.expression[self.position] == "*":
            self.position += 1
            self._expect("]")
            return _Segment("wildcard")
        if self.expression[self.position] in ("'", '"'):
            key = self._parse_string()
            self._expect("]")
            return _Segment("field", key)
        if self.expression[self.position] == "?":
            self.position += 1
            self._expect("(")
            filter_spec = self._parse_filter()
            self._expect(")")
            self._expect("]")
            return _Segment("filter", filter_spec)
        start = self.position
        while self.position < self.length and self.expression[self.position].isdigit():
            self.position += 1
        digits = self.expression[start:self.position]
        if not digits or _INT_PATTERN.fullmatch(digits) is None:
            raise _error("json_extract", "invalid json_extract array index", field="path", position=start, expression=self.expression)
        self.position = start  # reparse below after optional colon
        return self._parse_index_or_slice(start)

    def _parse_index_or_slice(self, start: int) -> _Segment:
        # ``start`` is the original index position; parse a complete bracket body.
        end = self.expression.find("]", start)
        if end < 0:
            raise _error("json_extract", "unterminated '[' in json_extract path", field="path", position=start)
        body = self.expression[start:end]
        self.position = end + 1
        if ":" in body:
            parts = body.split(":")
            if len(parts) not in (2, 3) or any(part and _INT_PATTERN.fullmatch(part) is None for part in parts):
                raise _error("json_extract", "json_extract slices support only non-negative integers", field="path", expression=self.expression)
            start_value = int(parts[0]) if parts[0] else 0
            stop_value = int(parts[1]) if parts[1] else None
            step_value = int(parts[2]) if len(parts) == 3 and parts[2] else (1 if len(parts) == 2 else 0)
            if step_value <= 0:
                raise _error("json_extract", "json_extract slice step must be positive", field="path", expression=self.expression)
            return _Segment("slice", (start_value, stop_value, step_value))
        return _Segment("index", int(body))

    def _parse_string(self) -> str:
        quote = self.expression[self.position]
        self.position += 1
        chars: list[str] = []
        escapes = {"\\": "\\", "'": "'", '"': '"', "n": "\n", "r": "\r", "t": "\t"}
        while self.position < self.length:
            char = self.expression[self.position]
            self.position += 1
            if char == quote:
                return "".join(chars)
            if char == "\\":
                if self.position >= self.length:
                    break
                escaped = self.expression[self.position]
                self.position += 1
                if escaped not in escapes:
                    raise _error("json_extract", "unsupported escape in json_extract path string", field="path", position=self.position)
                chars.append(escapes[escaped])
                continue
            if ord(char) < 0x20:
                raise _error("json_extract", "control characters are not allowed in json_extract strings", field="path", position=self.position)
            chars.append(char)
        raise _error("json_extract", "unterminated string in json_extract path", field="path", position=self.position)

    def _parse_filter(self) -> tuple[str, str, Any]:
        self.position += 1  # optional root token
        self._expect(".")
        match = _IDENT_PATTERN.match(self.expression, self.position)
        if match is None:
            raise _error("json_extract", "json_extract filter requires a field name", field="path", position=self.position)
        self.position = match.end()
        field = match.group(0)
        while self.position < self.length and self.expression[self.position].isspace():
            self.position += 1
        operator = None
        for candidate in ("==", "!=", ">=", "<=", ">", "<"):
            if self.expression.startswith(candidate, self.position):
                operator = candidate
                self.position += len(candidate)
                break
        if operator is None:
            raise _error("json_extract", "json_extract filter requires a comparison operator", field="path", position=self.position, allowed=["==", "!=", ">=", "<=", ">", "<"])
        while self.position < self.length and self.expression[self.position].isspace():
            self.position += 1
        value = self._parse_literal()
        while self.position < self.length and self.expression[self.position].isspace():
            self.position += 1
        return (field, operator, value)

    def _parse_literal(self) -> Any:
        if self.position >= self.length:
            raise _error("json_extract", "json_extract filter requires a literal value", field="path", position=self.position)
        char = self.expression[self.position]
        if char in ("'", '"'):
            return self._parse_string()
        for word, value in (("true", True), ("false", False), ("null", None)):
            if self.expression.startswith(word, self.position) and (
                self.position + len(word) >= self.length
                or not _is_ident_char(self.expression[self.position + len(word)])
            ):
                self.position += len(word)
                return value
        match = re.match(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?", self.expression[self.position:])
        if match is None:
            raise _error("json_extract", "json_extract filter literal must be string, number, boolean, or null", field="path", position=self.position)
        self.position += match.end()
        token = match.group(0)
        if "." in token or "e" in token.lower():
            value = float(token)
            if not math.isfinite(value):
                raise _error("json_extract", "json_extract numeric literal must be finite", field="path")
            return value
        return int(token)

    def _expect(self, expected: str) -> None:
        if self.position >= self.length or self.expression[self.position] != expected:
            raise _error("json_extract", f"expected {expected!r} in json_extract path", field="path", position=self.position, expression=self.expression)
        self.position += 1


def _compile_path(expression: Any) -> _CompiledPath:
    if not isinstance(expression, str):
        raise _error("json_extract", "json_extract path must be a string", field="path", value_type=type(expression).__name__)
    return _PathParser(expression).parse()


def _walk_recursive(value: Any, *, budget: list[int]) -> list[Any]:
    budget[0] -= 1
    if budget[0] < 0:
        raise _error("json_extract", "json_extract expansion limit exceeded", error_type=NodeExecutionError, max_nodes=_MAX_EXPANDED_NODES)
    values = [value]
    if isinstance(value, Mapping):
        for nested in value.values():
            values.extend(_walk_recursive(nested, budget=budget))
    elif isinstance(value, list):
        for nested in value:
            values.extend(_walk_recursive(nested, budget=budget))
    return values


def _matches_filter(candidate: Any, filter_spec: tuple[str, str, Any]) -> bool:
    if not isinstance(candidate, Mapping):
        return False
    field, operator, expected = filter_spec
    actual = candidate.get(field, _MISSING)
    if actual is _MISSING:
        return False
    if operator == "==":
        return _json_equal(actual, expected)
    if operator == "!=":
        return not _json_equal(actual, expected)
    if actual is None or expected is None:
        return False
    if isinstance(actual, bool) or isinstance(expected, bool):
        return False
    if isinstance(actual, (int, float)) and isinstance(expected, (int, float)):
        left, right = float(actual), float(expected)
    elif isinstance(actual, str) and isinstance(expected, str):
        left, right = actual, expected
    else:
        return False
    if operator == ">":
        return left > right
    if operator == ">=":
        return left >= right
    if operator == "<":
        return left < right
    return left <= right


def _json_equal(left: Any, right: Any) -> bool:
    if isinstance(left, (int, float)) and not isinstance(left, bool) and isinstance(right, (int, float)) and not isinstance(right, bool):
        return float(left) == float(right)
    if type(left) is not type(right):
        return False
    try:
        return bool(left == right)
    except Exception:
        return False


def _apply_segment(nodes: list[Any], segment: _Segment, *, budget: list[int]) -> list[tuple[Any, bool]]:
    output: list[tuple[Any, bool]] = []
    if segment.kind == "field":
        for node in nodes:
            if isinstance(node, Mapping) and segment.value in node:
                output.append((node[segment.value], True))
    elif segment.kind == "index":
        for node in nodes:
            if isinstance(node, list) and segment.value < len(node):
                output.append((node[segment.value], True))
    elif segment.kind == "slice":
        start, stop, step = segment.value
        for node in nodes:
            if isinstance(node, list):
                limit = len(node) if stop is None else min(stop, len(node))
                for index in range(start, limit, step):
                    output.append((node[index], True))
    elif segment.kind == "wildcard":
        for node in nodes:
            if isinstance(node, Mapping):
                output.extend((item, True) for item in node.values())
            elif isinstance(node, list):
                output.extend((item, True) for item in node)
    elif segment.kind == "recursive":
        for node in nodes:
            output.extend((item, False) for item in _walk_recursive(node, budget=budget)[1:])
    elif segment.kind == "filter":
        for node in nodes:
            items = node if isinstance(node, list) else list(node.values()) if isinstance(node, Mapping) else []
            for item in items:
                if _matches_filter(item, segment.value):
                    output.append((item, True))
    if len(output) > _MAX_EXPANDED_NODES:
        raise _error("json_extract", "json_extract expansion limit exceeded", error_type=NodeExecutionError, max_nodes=_MAX_EXPANDED_NODES)
    return output


def _is_multivalue(compiled: _CompiledPath) -> bool:
    return any(
        segment.kind in {"wildcard", "recursive", "filter", "slice"}
        for segment in compiled.segments
    )


def _evaluate_path(
    root: Any,
    compiled: _CompiledPath,
    *,
    path_filter: Any = None,
    default: Any = _MISSING,
) -> tuple[Any, bool]:
    """Evaluate one compiled path, returning ``(value, found)``.

    Wildcard, recursive-descent, filter and slice expressions always return a
    list (possibly empty).  Exact field/index paths return the selected value
    or ``default``/``None`` when absent.
    """

    nodes: list[tuple[Any, bool]] = [(root, True)]
    budget = [_MAX_EXPANDED_NODES]
    for segment in compiled.segments:
        nodes = _apply_segment([node for node, _ in nodes], segment, budget=budget)
        if not nodes:
            break
    if path_filter is not None:
        if compiled.segments and compiled.segments[-1].kind != "filter":
            nodes = [(node, definite) for node, definite in nodes if _matches_filter(node, path_filter)]
        else:
            nodes = [(node, definite) for node, definite in nodes if _matches_filter(node, path_filter)]
    if not _is_multivalue(compiled):
        if not nodes:
            return copy.deepcopy(default) if default is not _MISSING else None, False
        return copy.deepcopy(nodes[0][0]), True
    return copy.deepcopy([node for node, _ in nodes]), True


def _parse_simple_path(path: Any, *, field: str) -> tuple[str | int | None, ...]:
    if path in (None, "", "$"):
        return ()
    if isinstance(path, int) and not isinstance(path, bool) and path >= 0:
        return (path,)
    if not isinstance(path, str):
        raise _error("template", "template path must be a string", field=field, value_type=type(path).__name__)
    segments: list[str | int] = []
    if path.startswith("$"):
        path = path[1:]
    if path and not path.startswith((".", "[")):
        match = _IDENT_PATTERN.match(path)
        if match is None:
            raise _error("template", "invalid template path", field=field)
        segments.append(match.group(0))
        path = path[match.end():]
    while path.startswith(".") or path.startswith("["):
        if path.startswith("."):
            path = path[1:]
            if not path:
                raise _error("template", "template path cannot end with '.'", field=field)
            match = _IDENT_PATTERN.match(path)
            if match is None:
                raise _error("template", "invalid template path", field=field)
            segments.append(match.group(0))
            path = path[match.end():]
            continue
        closing = path.find("]", 1)
        if closing < 0:
            raise _error("template", "unterminated '[' in template path", field=field)
        body = path[1:closing]
        if body.isdigit():
            segments.append(int(body))
        elif len(body) >= 2 and body[0] in ("'", '"') and body[-1] == body[0]:
            key = body[1:-1]
            if "\\" in key or "\x00" in key:
                raise _error("template", "unsupported path key in template", field=field)
            segments.append(key)
        else:
            raise _error("template", "invalid template path segment", field=field)
        path = path[closing + 1:]
    if path:
        raise _error("template", "unsupported template path syntax", field=field)
    return tuple(segments)


def _lookup_simple(root: Any, path: tuple[str | int | None, ...]) -> Any:
    current = root
    for segment in path:
        if segment is None:
            raise _error("template", "unsupported template lookup", field="path")
        if isinstance(segment, int):
            if not isinstance(current, list) or segment >= len(current):
                return _MISSING
            current = current[segment]
        else:
            if not isinstance(current, Mapping) or segment not in current:
                return _MISSING
            current = current[segment]
    return current


def _render_string_value(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    import json

    return json.dumps(_thaw_json(value), ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _stringify_template_value(value: Any, *, escape: str, default: Any) -> str:
    if value is _MISSING:
        if default is _MISSING:
            raise _error("template", "template path was not found", error_type=NodeExecutionError, reason="missing_path")
        value = default
    text = _render_string_value(value)
    if escape == "html":
        return html.escape(text, quote=True)
    return text


def _template_source(context: ExecutionContext, config: Mapping[str, Any], kind: str) -> str:
    raw_template = config.get("template")
    if raw_template is None:
        raw_template = config.get("text")
    if raw_template is None:
        raise _error(kind, f"{kind} requires a 'template' string", field="template")
    if not isinstance(raw_template, str):
        raise _error(kind, f"{kind} template must be a string", field="template", value_type=type(raw_template).__name__)
    source = raw_template
    if "{{" not in raw_template and "}}" not in raw_template:
        # ``context.config`` has already resolved node config templates.  Using
        # a dedicated ``template_text`` input clarifies that case while the
        # normal configuration path preserves ordinary placeholder syntax.
        pass
    if _PLACEHOLDER_PATTERN.search(source) is None and ("{{" in source or "}}" in source):
        raise _error(kind, f"{kind} template contains malformed delimiters", field="template")
    if len(source.encode("utf-8")) > _MAX_TEMPLATE_BYTES:
        raise _error(kind, f"{kind} template exceeds {_MAX_TEMPLATE_BYTES} bytes", field="template", max_bytes=_MAX_TEMPLATE_BYTES)
    return source


def _resolve_template_root(context: ExecutionContext, config: Mapping[str, Any], source: Any = _MISSING) -> Any:
    if source is not _MISSING:
        return source
    data = config.get("data", config.get("source"))
    if data is not None:
        return _thaw_json(resolve_value(data, context, source=context.node_inputs))
    if "node_inputs" in config:
        return resolve_value(config["node_inputs"], context, source=context.node_inputs)
    return {"inputs": _thaw_json(context.inputs), "node_inputs": _thaw_json(context.node_inputs), "node_outputs": _thaw_json(context.node_outputs)}


def template_render(context: ExecutionContext) -> str:
    """Render safe ``{{ path }}`` placeholders with optional HTML escaping.

    Unmatched placeholders may use ``{{ path | default: "fallback" }}``.  The
    default escaping mode is ``html`` to prevent HTML/script injection when a
    rendered value is inserted into markup; callers must opt into ``none``.
    Templates are scanned and parsed, never passed to ``eval`` or a template
    engine.
    """

    node_config = context.node.config if context.node is not None else None
    config = node_config if isinstance(node_config, Mapping) else context.config
    kind = "template_render"
    source = _template_source(context, config, kind)
    escape = config.get("escape", "html")
    if escape is True:
        escape = "html"
    elif escape is False or escape is None:
        escape = "none"
    if escape not in {"html", "none"}:
        raise _error(kind, "template_render escape must be 'html', 'none', or a boolean", field="escape", value=repr(escape))
    strict = coerce_bool(config.get("strict"), field="strict", default=True)
    root = _resolve_template_root(context, config)

    rendered: list[str] = []
    cursor = 0
    for match in _PLACEHOLDER_PATTERN.finditer(source):
        literal = source[cursor:match.start()]
        if "{{" in literal or "}}" in literal:
            raise _error(kind, "template_render found malformed or nested placeholders", field="template")
        rendered.append(literal)
        expression = match.group(1).strip()
        if not expression:
            raise _error(kind, "template_render placeholder cannot be empty", field="template")
        if any(token in expression for token in ("(", ")", ";", "__", "__import__", "eval", "exec", "lambda", "import")):
            raise _error(kind, "template_render expression contains forbidden syntax", field="template", reason="forbidden_expression")
        if "|" in expression:
            path_text, *filters = expression.split("|")
            if len(filters) != 1:
                raise _error(kind, "template_render supports at most one default filter", field="template")
            filter_text = filters[0].strip()
            filter_match = re.fullmatch(r"default\s*:\s*(.*)", filter_text, re.DOTALL)
            if filter_match is None:
                raise _error(kind, "template_render filter must be 'default: <literal>'", field="template", filter_name=filter_text.split(":", 1)[0].strip())
            default_spec = filter_match.group(1).strip()
            default = _parse_template_default(default_spec)
            path = _parse_simple_path(path_text.strip(), field="template")
            value = _lookup_simple(root, path)
        else:
            default = _MISSING
            path = _parse_simple_path(expression, field="template")
            value = _lookup_simple(root, path)
        if value is _MISSING and strict:
            if default is _MISSING:
                raise _error(kind, "template_render path was not found", field="path", path=expression)
        if value is _MISSING and default is _MISSING:
            value = None
        rendered.append(_stringify_template_value(value, escape=escape, default=default))
        cursor = match.end()
    rendered.append(source[cursor:])
    output = "".join(rendered)
    if "{{" in output or "}}" in output:
        # Literal braces in the original template are only possible when they
        # were not part of a valid placeholder; reject rather than emit them.
        if "{{" in source or "}}" in source:
            raise _error(kind, "template_render found malformed delimiters", field="template")
    return output


def _parse_template_default(spec: str) -> Any:
    if not spec:
        raise _error("template_render", "template_render default value cannot be empty", field="template")
    if spec[0] in ("'", '"') and spec[-1:] == spec[0] and len(spec) >= 2:
        return bytes(spec[1:-1], "utf-8").decode("unicode_escape")
    lowered = spec.lower()
    if lowered == "true":
        return True
    if lowered == "false":
        return False
    if lowered == "null":
        return None
    if re.fullmatch(r"-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?", spec):
        return float(spec) if "." in spec else int(spec)
    raise _error("template_render", "template_render default must be a quoted string, number, boolean, or null", field="template")


# ---------------------------------------------------------------------------
# json_extract
# ---------------------------------------------------------------------------


def _json_extract_source(context: ExecutionContext, config: Mapping[str, Any]) -> Any:
    source_spec = config.get("source")
    if source_spec is None:
        return _thaw_json(context.inputs)
    return _thaw_json(resolve_value(source_spec, context, source=context.node_inputs))


def json_extract(context: ExecutionContext) -> dict[str, Any]:
    """Extract values with a safe JSONPath-lite subset."""

    config = context.config
    kind = "json_extract"
    root = _json_extract_source(context, config)
    _check_depth(root)
    raw_path = config.get("path", config.get("expr"))
    if raw_path is None:
        raise _error(kind, "json_extract requires a 'path' expression", field="path")
    path_list: list[Any]
    if isinstance(raw_path, str):
        path_list = [raw_path]
    else:
        path_list = list(_require_sequence(raw_path, kind=kind, field="path"))
        if not path_list:
            raise _error(kind, "json_extract path list cannot be empty", field="path")
    if len(path_list) > _MAX_SEGMENTS:
        raise _error(kind, f"json_extract supports at most {_MAX_SEGMENTS} paths", field="path", max_paths=_MAX_SEGMENTS)
    compiled = [_compile_path(item) for item in path_list]
    default_given = "default" in config
    default_value = _thaw_json(config.get("default")) if default_given else _MISSING
    multi = config.get("multi")
    if multi is None:
        multi = len(compiled) > 1 or any(
            segment.kind in {"wildcard", "recursive", "filter", "slice"}
            for path in compiled
            for segment in path.segments
        )
    elif not isinstance(multi, bool):
        raise _error(kind, "json_extract multi must be a boolean", field="multi", value_type=type(multi).__name__)

    values: list[Any] = []
    found: list[bool] = []
    for expression, path in zip(path_list, compiled, strict=True):
        path_is_multivalue = _is_multivalue(path)
        nodes: list[tuple[Any, bool]] = [(root, True)]
        budget = [_MAX_EXPANDED_NODES]
        for segment in path.segments:
            next_nodes = _apply_segment([node for node, _ in nodes], segment, budget=budget)
            if segment.kind == "recursive":
                next_nodes = [(node, True) for node, _ in next_nodes]
            nodes = next_nodes
            if not nodes:
                break
        resolved = [node for node, definite in nodes]
        if not resolved:
            if default_given:
                found.append(True)
                values.append(copy.deepcopy(default_value))
            else:
                found.append(False)
                values.append([] if multi and path_is_multivalue else None)
            continue
        if multi:
            # A recursive/wildcard expression may produce multiple matches.
            # For an exact single path, expose its value as a one-item result.
            found.append(True)
            values.append(copy.deepcopy(resolved))
        else:
            found.append(True)
            values.append(copy.deepcopy(resolved[0]))
    if multi:
        return {"value": values[0] if len(values) == 1 else values, "matches": values[0] if len(values) == 1 else values, "count": len(values[0]) if len(values) == 1 and isinstance(values[0], list) else len(values), "found": any(found)}
    if len(values) == 1:
        return {"value": values[0], "found": found[0]}
    return {"value": values, "found": all(found), "count": sum(found)}


# ---------------------------------------------------------------------------
# aggregate
# ---------------------------------------------------------------------------


def _aggregate_source(context: ExecutionContext, config: Mapping[str, Any]) -> list[Any]:
    if "source" not in config:
        raise _error("aggregate", "aggregate requires 'source'", field="source")
    source = resolve_value(config.get("source"), context, source=context.node_inputs)
    source = _thaw_json(source)
    if not isinstance(source, list):
        raise _error("aggregate", "aggregate source must resolve to a list", field="source", value_type=type(source).__name__)
    if len(source) > 100_000:
        raise _error("aggregate", "aggregate source exceeds the row limit", error_type=NodeExecutionError, field="source", max_rows=100_000)
    return copy.deepcopy(source)


def _numeric_values(rows: Sequence[Any], field: str | None, kind: str, operator: str, output_name: str) -> list[int | float]:
    values: list[int | float] = []
    for index, row in enumerate(rows):
        if field is None:
            value: Any = row
        elif isinstance(row, Mapping):
            if field not in row:
                continue
            value = row[field]
        else:
            continue
        if value is None:
            continue
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise _error(
                kind,
                f"aggregate field {field!r} contains a non-numeric value",
                error_type=NodeExecutionError,
                field=field or "value",
                aggregate=output_name,
                operator=operator,
                row_index=index,
                value_type=type(value).__name__,
            )
        numeric = float(value)
        if not math.isfinite(numeric):
            raise _error(
                kind,
                f"aggregate field {field!r} contains a non-finite number",
                error_type=NodeExecutionError,
                field=field or "value",
                aggregate=output_name,
                operator=operator,
                row_index=index,
                reason="non_finite",
            )
        values.append(value)
    return values


def aggregate(context: ExecutionContext) -> dict[str, Any]:
    """Compute bounded scalar statistics over a list of values or row objects."""

    config = context.config
    kind = "aggregate"
    rows = _aggregate_source(context, config)
    field = config.get("field", config.get("path"))
    if field is not None:
        if not isinstance(field, str) or not field or any(ch in field for ch in ".;()[]{}\x00"):
            raise _error(kind, "aggregate field must be a simple non-empty field name", field="field", value=repr(field))
        if field not in {key for row in rows if isinstance(row, Mapping) for key in row} and config.get("field") is not None:
            # Missing fields are intentionally ignored; only reject malformed
            # path-like strings above.
            pass
    op = config.get("op", config.get("operation"))
    if op is not None and op not in _AGGREGATE_OPS:
        raise _error(kind, f"unsupported aggregate operation {op!r}", field="op", allowed=sorted(_AGGREGATE_OPS))
    group_by = config.get("group_by")
    if group_by is not None:
        if not isinstance(group_by, str) or not group_by or any(ch in group_by for ch in ".;()[]{}\x00"):
            raise _error(kind, "aggregate group_by must be a simple non-empty field name", field="group_by", value=repr(group_by))
    groups: dict[Any, list[Any]] = {}
    for index, row in enumerate(rows):
        if group_by is None:
            key: Any = None
        elif not isinstance(row, Mapping) or group_by not in row:
            key = None
        else:
            key = row[group_by]
        canonical = _canonical_group_key(key, index=index)
        groups.setdefault(canonical, []).append(row)

    def run_operation(rows_for_group: Sequence[Any]) -> dict[str, Any]:
        if op is not None:
            return {op: _compute_operation(rows_for_group, op, field, kind, field or "value")}
        if field is not None:
            ops = ("count", "sum", "avg", "min", "max")
        else:
            ops = ("count", "sum", "avg", "min", "max")
        return {name: _compute_operation(rows_for_group, name, field, kind, name) for name in ops}

    if group_by is None:
        result = run_operation(rows)
        if op is None:
            result["count_rows"] = len(rows)
        return result

    group_results: list[dict[str, Any]] = []
    for canonical_key, group_rows in groups.items():
        sample = group_rows[0]
        key_value = sample.get(group_by) if isinstance(sample, Mapping) and group_by in sample else None
        entry: dict[str, Any] = {group_by: copy.deepcopy(key_value)}
        entry.update(run_operation(group_rows))
        if op is None:
            entry["count_rows"] = len(group_rows)
        group_results.append(entry)
    return {"groups": group_results, "count": len(group_results)}


def _canonical_group_key(value: Any, *, index: int) -> Any:
    import json

    if value is None or isinstance(value, (str, int, float, bool)):
        return (type(value).__name__, json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False))
    if isinstance(value, Mapping):
        return ("object", json.dumps(_thaw_json(value), ensure_ascii=False, sort_keys=True, allow_nan=False))
    if isinstance(value, list):
        return ("list", json.dumps(value, ensure_ascii=False, sort_keys=True, allow_nan=False))
    raise _error("aggregate", "aggregate group key must be JSON-compatible", error_type=NodeExecutionError, row_index=index, value_type=type(value).__name__)


def _compute_operation(rows: Sequence[Any], op: str, field: str | None, kind: str, output_name: str) -> Any:
    if op == "count":
        if field is None:
            return len(rows)
        return sum(1 for row in rows if isinstance(row, Mapping) and field in row and row[field] is not None)
    values = _numeric_values(rows, field, kind, op, output_name)
    if op == "sum":
        return sum(values) if values else 0
    if not values:
        return None
    if op == "avg":
        return float(sum(values)) / len(values)
    if op == "min":
        return min(values)
    return max(values)


# ---------------------------------------------------------------------------
# pivot / flatten / unflatten
# ---------------------------------------------------------------------------


def pivot(context: ExecutionContext) -> dict[str, Any]:
    """Convert long rows into a keyed object or wide rows."""

    config = context.config
    kind = "pivot"
    rows = _aggregate_source(context, config)
    row_key = config.get("row_key", config.get("index"))
    column_key = config.get("column_key")
    value_field = config.get("value_field", config.get("value"))
    if not isinstance(row_key, str) or not row_key:
        raise _error(kind, "pivot requires a non-empty 'row_key'", field="row_key")
    if not isinstance(column_key, str) or not column_key:
        raise _error(kind, "pivot requires a non-empty 'column_key'", field="column_key")
    if not isinstance(value_field, str) or not value_field:
        raise _error(kind, "pivot requires a non-empty 'value_field'", field="value_field")
    mode = config.get("mode", "wide")
    if mode not in {"wide", "map"}:
        raise _error(kind, "pivot mode must be 'wide' or 'map'", field="mode", value=repr(mode))
    duplicate = config.get("duplicate", "last")
    if duplicate not in {"last", "first", "sum", "error"}:
        raise _error(kind, "pivot duplicate must be 'last', 'first', 'sum', or 'error'", field="duplicate", value=repr(duplicate))
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise _error(kind, "pivot rows must be objects", error_type=NodeExecutionError, row_index=index, value_type=type(row).__name__)
    result_map: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    wide_rows: dict[str, dict[str, Any]] = {}
    for index, row in enumerate(rows):
        if row_key not in row or column_key not in row or value_field not in row:
            raise _error(kind, "pivot row is missing a required field", error_type=NodeExecutionError, row_index=index, fields=[row_key, column_key, value_field])
        rk = row[row_key]
        ck = row[column_key]
        if not isinstance(rk, (str, int, float)) or isinstance(rk, bool) or not isinstance(ck, (str, int, float)) or isinstance(ck, bool):
            raise _error(kind, "pivot row_key and column_key must be scalar", error_type=NodeExecutionError, row_index=index)
        rk_text, ck_text = _pivot_scalar(rk), _pivot_scalar(ck)
        if rk_text not in result_map:
            result_map[rk_text] = {}
            order.append(rk_text)
        bucket = result_map[rk_text]
        if ck_text in bucket:
            if duplicate == "error":
                raise _error(kind, "pivot encountered duplicate cell", error_type=NodeExecutionError, row_index=index, row=order[-1], column=ck_text)
            if duplicate == "first":
                continue
            if duplicate == "sum":
                existing = bucket[ck_text]
                if isinstance(existing, bool) or not isinstance(existing, (int, float)) or isinstance(row[value_field], bool) or not isinstance(row[value_field], (int, float)):
                    raise _error(kind, "pivot duplicate=sum requires numeric values", error_type=NodeExecutionError, row_index=index)
                bucket[ck_text] = existing + row[value_field]
                continue
        bucket[ck_text] = copy.deepcopy(row[value_field])
    if mode == "map":
        return {"pivoted": result_map, "count": len(order)}
    for rk_text in order:
        entry: dict[str, Any] = {row_key: result_map[rk_text].get("__row_key__", rk_text)}
        entry.update(copy.deepcopy(result_map[rk_text]))
        wide_rows[rk_text] = entry
    # Preserve the original scalar type of the row key where possible.
    scalar_keys: dict[str, Any] = {}
    for row in rows:
        text = _pivot_scalar(row[row_key])
        scalar_keys.setdefault(text, row[row_key])
    output_rows = [{"row_key": scalar_keys[key], **{k: v for k, v in result_map[key].items()}} for key in order]
    return {"rows": output_rows, "map": result_map, "count": len(output_rows)}


def _pivot_scalar(value: Any) -> str:
    if isinstance(value, float):
        return format(value, ".15g")
    return str(value)


def _flatten_object(value: Mapping[str, Any], *, separator: str) -> dict[str, Any]:
    output: dict[str, Any] = {}

    def visit(current: Any, prefix: str, depth: int) -> None:
        if depth > MAX_TRANSFORM_DEPTH:
            raise _error("flatten", "flatten input exceeds maximum depth", error_type=NodeExecutionError, max_depth=MAX_TRANSFORM_DEPTH)
        if isinstance(current, Mapping):
            if not current and prefix:
                output[prefix] = {}
                return
            for key, nested in current.items():
                if not isinstance(key, str) or not key:
                    raise _error("flatten", "flatten object keys must be non-empty strings", field="separator")
                if separator in key:
                    raise _error("flatten", "flatten key contains the separator", error_type=NodeExecutionError, key=key, separator=separator)
                next_prefix = f"{prefix}{separator}{key}" if prefix else key
                visit(nested, next_prefix, depth + 1)
            return
        output[prefix] = copy.deepcopy(current)

    visit(value, "", 0)
    return output


def flatten(context: ExecutionContext) -> dict[str, Any]:
    """Flatten nested objects into dotted keys."""

    config = context.config
    kind = "flatten"
    source = config.get("source", context.inputs)
    source = _thaw_json(resolve_value(source, context, source=context.node_inputs))
    _check_depth(source)
    separator = config.get("separator", ".")
    if not isinstance(separator, str) or not separator or len(separator) > 8 or separator != separator.strip():
        raise _error(kind, "flatten separator must be a non-empty string of at most 8 characters", field="separator")
    max_depth = config.get("max_depth", MAX_TRANSFORM_DEPTH)
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 1 or max_depth > MAX_TRANSFORM_DEPTH:
        raise _error(kind, f"flatten max_depth must be an integer between 1 and {MAX_TRANSFORM_DEPTH}", field="max_depth")
    if isinstance(source, Mapping):
        return {"data": _flatten_with_limit(source, separator=separator, max_depth=max_depth), "count": None}
    rows = _require_sequence(source, kind=kind, field="source")
    flattened_rows: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise _error(kind, "flatten rows must be objects", error_type=NodeExecutionError, row_index=index, value_type=type(row).__name__)
        flattened_rows.append(_flatten_with_limit(row, separator=separator, max_depth=max_depth))
    return {"rows": flattened_rows, "count": len(flattened_rows)}


def _flatten_with_limit(value: Mapping[str, Any], *, separator: str, max_depth: int) -> dict[str, Any]:
    output: dict[str, Any] = {}
    def visit(current: Any, prefix: str, depth: int) -> None:
        if depth > max_depth:
            raise _error("flatten", f"flatten input exceeds max_depth {max_depth}", error_type=NodeExecutionError, max_depth=max_depth)
        if isinstance(current, Mapping):
            if not current and prefix:
                output[prefix] = {}
                return
            for key, nested in current.items():
                if separator in key:
                    raise _error("flatten", "flatten key contains the separator", error_type=NodeExecutionError, key=key, separator=separator)
                next_prefix = f"{prefix}{separator}{key}" if prefix else key
                visit(nested, next_prefix, depth + 1)
            return
        output[prefix] = copy.deepcopy(current)
    visit(value, "", 0)
    return output


def unflatten(context: ExecutionContext) -> dict[str, Any]:
    """Expand dotted keys back into nested objects with collision protection."""

    config = context.config
    kind = "unflatten"
    source = config.get("source", context.inputs)
    source = _thaw_json(resolve_value(source, context, source=context.node_inputs))
    separator = config.get("separator", ".")
    if not isinstance(separator, str) or not separator or len(separator) > 8 or separator != separator.strip():
        raise _error(kind, "unflatten separator must be a non-empty string of at most 8 characters", field="separator")
    def expand(mapping: Mapping[str, Any]) -> dict[str, Any]:
        root: dict[str, Any] = {}
        for flat_key, value in mapping.items():
            if not isinstance(flat_key, str) or not flat_key:
                raise _error(kind, "unflatten keys must be non-empty strings", field="source")
            parts = flat_key.split(separator)
            if any(not part for part in parts):
                raise _error(kind, "unflatten key contains an empty segment", error_type=NodeExecutionError, key=flat_key, separator=separator)
            current = root
            for part in parts[:-1]:
                if part in current and not isinstance(current[part], dict):
                    raise _error(kind, "unflatten key conflicts with an existing scalar", error_type=NodeExecutionError, key=flat_key, segment=part)
                current = current.setdefault(part, {})
            leaf = parts[-1]
            if leaf in current:
                if isinstance(current[leaf], dict):
                    raise _error(kind, "unflatten key conflicts with an object", error_type=NodeExecutionError, key=flat_key, segment=leaf)
                raise _error(kind, "unflatten key collides with an existing value", error_type=NodeExecutionError, key=flat_key, segment=leaf)
            current[leaf] = copy.deepcopy(value)
        return root
    if isinstance(source, Mapping):
        return {"data": expand(source)}
    rows = _require_sequence(source, kind=kind, field="source")
    output_rows: list[dict[str, Any]] = []
    for index, row in enumerate(rows):
        if not isinstance(row, Mapping):
            raise _error(kind, "unflatten rows must be objects", error_type=NodeExecutionError, row_index=index, value_type=type(row).__name__)
        output_rows.append(expand(row))
    return {"rows": output_rows, "count": len(output_rows)}


def register_handlers(registry: Any) -> None:
    """Register all data transformation nodes in the supplied registry."""

    for kind, handler in (
        ("json_extract", json_extract),
        ("template_render", template_render),
        ("aggregate", aggregate),
        ("pivot", pivot),
        ("flatten", flatten),
        ("unflatten", unflatten),
    ):
        registry.register_kind("action", kind, handler)


__all__ = [
    "MAX_TRANSFORM_DEPTH",
    "aggregate",
    "flatten",
    "json_extract",
    "pivot",
    "register_handlers",
    "template_render",
    "unflatten",
]
