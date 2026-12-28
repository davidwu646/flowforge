"""Outbound webhook and chat notification nodes with SSRF safeguards."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import re
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from typing import Any

from ..engine.context import ExecutionContext
from ..engine.errors import TemplateResolutionError
from .errors import (
    HttpNetworkError,
    HttpStatusError,
    NodeConfigError,
    NodeExecutionError,
    UnsafeUrlError,
)
from .http_request import Transport, validate_http_url

LOGGER = logging.getLogger(__name__)

SIGNATURE_HEADER = "X-Webhook-Signature"
DEFAULT_TIMEOUT = 10.0
MAX_TIMEOUT = 300.0
MAX_PAYLOAD_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 1024 * 1024
MAX_SLACK_BLOCKS = 50

_HEADER_NAME = re.compile(r"^[!#$%&'*+.^_`|~0-9A-Za-z-]+$")
_TOKEN_PATTERN = re.compile(r"\{\{\s*([^{}]+?)\s*\}\}")
_REFERENCE_PATTERN = re.compile(
    r"^[A-Za-z_][A-Za-z0-9_-]*(?:\.[A-Za-z0-9_-]+)*$"
)
_CHAT_PROVIDERS = frozenset({"generic", "slack", "feishu", "lark", "dingtalk"})
_SENSITIVE_KEY_TOKENS = (
    "authorization",
    "cookie",
    "token",
    "secret",
    "password",
    "passwd",
    "apikey",
    "credential",
    "signature",
    "hmac",
    "privatekey",
    "accesskey",
)
_SENSITIVE_KEYS = frozenset({"sign", "session"})
_MISSING = object()


class _SafeNotifyRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, *, allow_private: bool) -> None:
        super().__init__()
        self._allow_private = allow_private

    def redirect_request(  # type: ignore[override]
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        target = urllib.parse.urljoin(req.full_url, newurl)
        validate_http_url(target, allow_private=self._allow_private, resolve_dns=True)
        return super().redirect_request(req, fp, code, msg, headers, target)


class WebhookNotifyNode:
    """POST a JSON payload to an arbitrary HTTP(S) webhook endpoint."""

    def __init__(
        self,
        *,
        transport: Transport | None = None,
        allow_private: bool = False,
    ) -> None:
        if transport is not None and not callable(transport):
            raise NodeConfigError(
                "webhook transport must be callable",
                details={"field": "transport", "value_type": type(transport).__name__},
            )
        if not isinstance(allow_private, bool):
            raise NodeConfigError(
                "allow_private must be a boolean",
                details={"field": "allow_private", "value_type": type(allow_private).__name__},
            )
        self._transport = transport
        self._allow_private = allow_private

    def __call__(self, context: ExecutionContext) -> dict[str, Any]:
        config = _raw_config(context)
        url = _resolve_required_string(config, "url", context)
        allow_private = _config_bool(config, "allow_private", self._allow_private)
        timeout = _config_timeout(config.get("timeout", DEFAULT_TIMEOUT))
        raise_for_status = _config_bool(config, "raise_for_status", True)
        _validate_webhook_url(
            url,
            allow_private=allow_private,
            resolve_dns=self._transport is None,
        )

        headers = _resolve_headers(config.get("headers"), context)
        _ensure_json_content_type(headers)
        payload = _resolve_webhook_payload(config, context)
        body = _encode_json(payload, field="payload")
        signature_header = _resolve_signature_header(config)
        secret = _optional_secret(config, ("hmac_secret", "signing_secret", "secret"))
        if secret is not None:
            _apply_hmac_signature(headers, body, secret, signature_header)
        return _send_json_webhook(
            kind="webhook_notify",
            url=url,
            body=body,
            payload=payload,
            headers=headers,
            timeout=timeout,
            raise_for_status=raise_for_status,
            allow_private=allow_private,
            transport=self._transport,
            secrets=tuple(item for item in (secret,) if item),
        )


class ChatWebhookNode:
    """Build Slack, Feishu/Lark, or DingTalk-compatible chat webhook payloads."""

    def __init__(
        self,
        *,
        transport: Transport | None = None,
        allow_private: bool = False,
        provider: str | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        if transport is not None and not callable(transport):
            raise NodeConfigError(
                "chat webhook transport must be callable",
                details={"field": "transport", "value_type": type(transport).__name__},
            )
        if not isinstance(allow_private, bool):
            raise NodeConfigError(
                "allow_private must be a boolean",
                details={"field": "allow_private", "value_type": type(allow_private).__name__},
            )
        if provider is not None and provider not in _CHAT_PROVIDERS:
            raise NodeConfigError(
                "provider is not supported",
                details={"field": "provider", "allowed": sorted(_CHAT_PROVIDERS)},
            )
        if clock is not None and not callable(clock):
            raise NodeConfigError(
                "clock must be callable",
                details={"field": "clock", "value_type": type(clock).__name__},
            )
        self._transport = transport
        self._allow_private = allow_private
        self._forced_provider = provider
        self._clock = clock

    def __call__(self, context: ExecutionContext) -> dict[str, Any]:
        config = _raw_config(context)
        provider = _resolve_provider(config, self._forced_provider)
        url = _resolve_required_string(config, "url", context)
        allow_private = _config_bool(config, "allow_private", self._allow_private)
        timeout = _config_timeout(config.get("timeout", DEFAULT_TIMEOUT))
        raise_for_status = _config_bool(config, "raise_for_status", True)
        _validate_webhook_url(
            url,
            allow_private=allow_private,
            resolve_dns=self._transport is None,
        )

        headers = _resolve_headers(config.get("headers"), context)
        _ensure_json_content_type(headers)
        signature_header = _resolve_signature_header(config)
        header_secret = _optional_secret(config, ("hmac_secret", "signing_secret"))
        dingtalk_secret: str | None = None
        if provider == "dingtalk":
            dingtalk_secret = _optional_secret(config, ("secret", "dingtalk_secret"))
        else:
            if "dingtalk_secret" in config and config["dingtalk_secret"] is not None:
                raise NodeConfigError(
                    "dingtalk_secret requires provider='dingtalk'",
                    details={"field": "dingtalk_secret"},
                )
            if header_secret is None and "secret" in config:
                header_secret = _optional_secret(config, ("secret",))

        payload = _build_chat_payload(config, context, provider)
        if dingtalk_secret is not None:
            url = _sign_dingtalk_url(url, dingtalk_secret, self._clock)
            _validate_webhook_url(
                url,
                allow_private=allow_private,
                resolve_dns=self._transport is None,
            )
        body = _encode_json(payload, field="payload")
        if header_secret is not None:
            _apply_hmac_signature(headers, body, header_secret, signature_header)
        return _send_json_webhook(
            kind="chat_webhook",
            url=url,
            body=body,
            payload=payload,
            headers=headers,
            timeout=timeout,
            raise_for_status=raise_for_status,
            allow_private=allow_private,
            transport=self._transport,
            secrets=tuple(item for item in (header_secret, dingtalk_secret) if item),
        )


class SlackNotifyNode(ChatWebhookNode):
    """Specialized chat webhook that always builds a Slack-compatible payload."""

    def __init__(
        self,
        *,
        transport: Transport | None = None,
        allow_private: bool = False,
        clock: Callable[[], float] | None = None,
    ) -> None:
        super().__init__(
            transport=transport,
            allow_private=allow_private,
            provider="slack",
            clock=clock,
        )


def _raw_config(context: ExecutionContext) -> Mapping[str, Any]:
    node = context.node
    if node is None or not isinstance(node.config, Mapping):
        return {}
    return node.config


def _render_value(value: Any, context: ExecutionContext) -> Any:
    if isinstance(value, str):
        return _render_template(value, context)
    if isinstance(value, Mapping):
        return {key: _render_value(item, context) for key, item in value.items()}
    if isinstance(value, list):
        return [_render_value(item, context) for item in value]
    if isinstance(value, tuple):
        return tuple(_render_value(item, context) for item in value)
    return value


def _render_template(template: str, context: ExecutionContext) -> Any:
    matches = list(_TOKEN_PATTERN.finditer(template))
    if not matches:
        if "{{" in template or "}}" in template:
            raise TemplateResolutionError(template, reason="malformed_template")
        return template
    chunks: list[str] = []
    cursor = 0
    for match in matches:
        literal = template[cursor : match.start()]
        if "{{" in literal or "}}" in literal:
            raise TemplateResolutionError(template, reason="malformed_template")
        chunks.append(literal)
        expression = match.group(1).strip()
        reference, has_default, default = _parse_expression(expression, template)
        try:
            resolved = _resolve_reference(reference, context)
        except TemplateResolutionError:
            if not has_default:
                raise
            resolved = default
        if len(matches) == 1 and match.span() == (0, len(template)):
            return resolved
        chunks.append(_stringify(resolved))
        cursor = match.end()
    tail = template[cursor:]
    if "{{" in tail or "}}" in tail:
        raise TemplateResolutionError(template, reason="malformed_template")
    chunks.append(tail)
    return "".join(chunks)


def _parse_expression(expression: str, template: str) -> tuple[str, bool, Any]:
    for separator in ("|", "??"):
        if separator in expression:
            reference, fallback = expression.split(separator, 1)
            reference = reference.strip()
            if not reference:
                raise TemplateResolutionError(template, reason="malformed_reference")
            return reference, True, _parse_default(fallback.strip(), template)
    return expression.strip(), False, None


def _parse_default(raw: str, template: str) -> Any:
    if not raw:
        return ""
    if raw.startswith("default(") and raw.endswith(")"):
        raw = raw[8:-1].strip()
    elif raw.startswith("default="):
        raw = raw[8:].strip()
    elif raw.startswith("default:"):
        raw = raw[8:].strip()
    if len(raw) >= 2 and raw[0] == raw[-1] == "'":
        return raw[1:-1]
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        if raw.startswith(("{", "[")):
            raise TemplateResolutionError(template, reason="malformed_default") from None
        return raw


def _resolve_reference(reference: str, context: ExecutionContext) -> Any:
    if _REFERENCE_PATTERN.fullmatch(reference) is None:
        raise TemplateResolutionError(reference, reason="malformed_reference")
    root = reference.split(".", 1)[0]
    if root in {"inputs", "node_inputs", "nodes"}:
        return context.resolve_reference(reference)
    segments = reference.split(".")
    candidates: list[Any] = [context.inputs]
    if len(context.node_inputs) == 1:
        candidates.append(next(iter(context.node_inputs.values())))
    candidates.append(context.node_inputs)
    if len(context.node_outputs) == 1:
        candidates.append(next(iter(context.node_outputs.values())))
    for candidate in candidates:
        found = _walk_candidate(candidate, segments)
        if found is not _MISSING:
            return found
    raise TemplateResolutionError(
        reference,
        reason="missing_field",
        details={"segment": segments[-1]},
    )


def _walk_candidate(value: Any, segments: Sequence[str]) -> Any:
    current = value
    for segment in segments:
        if isinstance(current, Mapping):
            if segment not in current:
                return _MISSING
            current = current[segment]
            continue
        if isinstance(current, Sequence) and not isinstance(current, (str, bytes, bytearray)):
            if not segment.isdigit() or int(segment) >= len(current):
                return _MISSING
            current = current[int(segment)]
            continue
        return _MISSING
    return current


def _stringify(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (str, int, float)):
        return str(value)
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _resolve_required_string(
    config: Mapping[str, Any],
    field: str,
    context: ExecutionContext,
) -> str:
    if field not in config:
        raise NodeConfigError(
            f"notification requires a non-empty '{field}'",
            details={"field": field},
        )
    value = _render_value(config[field], context)
    if not isinstance(value, str) or not value.strip():
        raise NodeConfigError(
            f"notification requires a non-empty '{field}'",
            details={"field": field, "value_type": type(value).__name__},
        )
    return value.strip()


def _config_bool(config: Mapping[str, Any], field: str, default: bool) -> bool:
    value = config.get(field, default)
    if not isinstance(value, bool):
        raise NodeConfigError(
            f"{field} must be a boolean",
            details={"field": field, "value_type": type(value).__name__},
        )
    return value


def _config_timeout(value: object) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(float(value))
        or float(value) <= 0
        or float(value) > MAX_TIMEOUT
    ):
        raise NodeConfigError(
            f"timeout must be a positive finite number <= {MAX_TIMEOUT:g}",
            details={"field": "timeout", "value": repr(value)},
        )
    return float(value)


def _validate_webhook_url(
    url: str,
    *,
    allow_private: bool,
    resolve_dns: bool,
) -> None:
    if any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        raise NodeConfigError(
            "webhook URL must not contain whitespace or control characters",
            details={"field": "url"},
        )
    try:
        validate_http_url(url, allow_private=allow_private, resolve_dns=resolve_dns)
    except UnsafeUrlError as exc:
        details = dict(getattr(exc, "details", {}) or {})
        if "url" in details:
            details["url"] = _safe_webhook_url(url)
        raise UnsafeUrlError(str(exc), details=details) from None


def _resolve_headers(value: object, context: ExecutionContext) -> dict[str, str]:
    if value is None:
        return {}
    if not isinstance(value, Mapping):
        raise NodeConfigError(
            "headers must be an object of string values",
            details={"field": "headers", "value_type": type(value).__name__},
        )
    headers: dict[str, str] = {}
    for key, item in value.items():
        _validate_header_name(key, field="headers")
        rendered = _render_value(item, context)
        if not isinstance(rendered, str) or "\r" in rendered or "\n" in rendered:
            raise NodeConfigError(
                "HTTP header value must be a single-line string",
                details={"field": "headers", "header": key},
            )
        headers[key] = rendered
    return headers


def _validate_header_name(value: object, *, field: str) -> str:
    if not isinstance(value, str) or _HEADER_NAME.fullmatch(value) is None:
        raise NodeConfigError(
            f"{field} contains an invalid HTTP header name",
            details={"field": field},
        )
    return value


def _resolve_signature_header(config: Mapping[str, Any]) -> str:
    present = [
        (field, config[field])
        for field in ("hmac_header", "signature_header")
        if field in config and config[field] is not None
    ]
    if len(present) > 1:
        raise NodeConfigError(
            "Specify only one of hmac_header or signature_header",
            details={"field": "hmac_header/signature_header"},
        )
    if not present:
        return SIGNATURE_HEADER
    field, value = present[0]
    return _validate_header_name(value, field=field)


def _optional_secret(config: Mapping[str, Any], fields: Sequence[str]) -> str | None:
    present = [
        (field, config[field])
        for field in fields
        if field in config and config[field] is not None
    ]
    if len(present) > 1:
        raise NodeConfigError(
            "Specify at most one webhook secret field",
            details={"fields": [field for field, _ in present]},
        )
    if not present:
        return None
    field, value = present[0]
    if not isinstance(value, str) or not value:
        raise NodeConfigError(
            f"{field} must be a non-empty string",
            details={"field": field, "value_type": type(value).__name__},
        )
    return value


def _ensure_json_content_type(headers: dict[str, str]) -> None:
    if not any(key.lower() == "content-type" for key in headers):
        headers["Content-Type"] = "application/json"


def _resolve_webhook_payload(config: Mapping[str, Any], context: ExecutionContext) -> Any:
    keys = [key for key in ("payload", "json_body", "json") if key in config]
    if len(keys) > 1:
        raise NodeConfigError(
            "Specify only one of payload, json_body, or json",
            details={"field": "payload/json_body/json"},
        )
    if not keys:
        return {}
    field = keys[0]
    return _normalize_json_value(_render_value(config[field], context), field=field)


def _normalize_json_value(value: Any, *, field: str) -> Any:
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            raise NodeConfigError(
                "JSON payload numbers must be finite",
                details={"field": field},
            )
        return value
    if isinstance(value, Mapping):
        result: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise NodeConfigError(
                    "JSON payload object keys must be strings",
                    details={"field": field, "key_type": type(key).__name__},
                )
            result[key] = _normalize_json_value(item, field=field)
        return result
    if isinstance(value, (list, tuple)):
        return [_normalize_json_value(item, field=field) for item in value]
    raise NodeConfigError(
        "Webhook payload must be JSON-compatible",
        details={"field": field, "value_type": type(value).__name__},
    )


def _encode_json(value: Any, *, field: str) -> bytes:
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise NodeConfigError(
            "Webhook payload is not valid JSON",
            details={"field": field, "reason": type(exc).__name__},
        ) from None
    if len(encoded) > MAX_PAYLOAD_BYTES:
        raise NodeConfigError(
            f"Webhook payload exceeds {MAX_PAYLOAD_BYTES} bytes",
            details={"field": field, "max_bytes": MAX_PAYLOAD_BYTES},
        )
    return encoded


def _apply_hmac_signature(
    headers: dict[str, str],
    body: bytes,
    secret: str,
    header_name: str,
) -> None:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    for existing in list(headers):
        if existing.lower() == header_name.lower():
            del headers[existing]
    headers[header_name] = f"sha256={digest}"


def _resolve_provider(config: Mapping[str, Any], forced: str | None) -> str:
    present = [
        (field, config[field])
        for field in ("provider", "platform")
        if field in config and config[field] is not None
    ]
    if len(present) > 1:
        raise NodeConfigError(
            "Specify only one of provider or platform",
            details={"field": "provider/platform"},
        )
    if present:
        field, value = present[0]
        if not isinstance(value, str) or not value.strip():
            raise NodeConfigError(
                "provider must be a non-empty string",
                details={"field": field},
            )
        provider = value.strip().lower()
    else:
        provider = forced or "generic"
    if provider not in _CHAT_PROVIDERS:
        raise NodeConfigError(
            "provider is not supported",
            details={"field": "provider", "allowed": sorted(_CHAT_PROVIDERS)},
        )
    if forced is not None and provider != forced:
        raise NodeConfigError(
            f"{forced}_notify requires provider={forced!r}",
            details={"field": "provider"},
        )
    return "feishu" if provider == "lark" else provider


def _build_chat_payload(
    config: Mapping[str, Any],
    context: ExecutionContext,
    provider: str,
) -> dict[str, Any]:
    msg_type = _resolve_msg_type(config)
    text = _resolve_message_text(config, context, required=(provider != "slack"))
    if provider == "slack":
        blocks: list[dict[str, Any]] | None = None
        if "blocks" in config and config["blocks"] is not None:
            rendered = _render_value(config["blocks"], context)
            blocks = _validate_slack_blocks(rendered)
        if text is None and blocks is None:
            raise NodeConfigError(
                "slack_notify requires text or blocks",
                details={"field": "text/blocks"},
            )
        payload: dict[str, Any] = {}
        if text is not None:
            payload["text"] = text
        if blocks is not None:
            payload["blocks"] = blocks
        return payload
    if "blocks" in config and config["blocks"] is not None:
        raise NodeConfigError(
            "blocks is only supported for Slack chat webhooks",
            details={"field": "blocks"},
        )
    if text is None:
        raise NodeConfigError("chat webhook requires 'text'", details={"field": "text"})
    return {"msg_type": msg_type, "text": {"content": text}}


def _resolve_msg_type(config: Mapping[str, Any]) -> str:
    value = config.get("msg_type", "text")
    if not isinstance(value, str) or value != "text":
        raise NodeConfigError(
            "msg_type must be 'text'",
            details={"field": "msg_type", "value": repr(value)},
        )
    return value


def _resolve_message_text(
    config: Mapping[str, Any],
    context: ExecutionContext,
    *,
    required: bool,
) -> str | None:
    present = [
        (field, config[field])
        for field in ("text", "message")
        if field in config
    ]
    if len(present) > 1:
        raise NodeConfigError(
            "Specify only one of text or message",
            details={"field": "text/message"},
        )
    if not present:
        if required:
            raise NodeConfigError("chat webhook requires 'text'", details={"field": "text"})
        return None
    field, raw = present[0]
    value = _render_value(raw, context)
    if not isinstance(value, str) or not value.strip():
        raise NodeConfigError(
            f"{field} must resolve to a non-empty string",
            details={"field": field, "value_type": type(value).__name__},
        )
    return value


def _validate_slack_blocks(value: object) -> list[dict[str, Any]]:
    if not isinstance(value, (list, tuple)):
        raise NodeConfigError(
            "Slack blocks must be a list",
            details={"field": "blocks", "value_type": type(value).__name__},
        )
    if not 1 <= len(value) <= MAX_SLACK_BLOCKS:
        raise NodeConfigError(
            f"Slack blocks must contain between 1 and {MAX_SLACK_BLOCKS} items",
            details={"field": "blocks", "count": len(value)},
        )
    return [_validate_slack_block(item, index) for index, item in enumerate(value)]


def _validate_slack_block(value: object, index: int) -> dict[str, Any]:
    field = f"blocks[{index}]"
    if not isinstance(value, Mapping):
        raise NodeConfigError(
            "Slack block must be an object",
            details={"field": field, "value_type": type(value).__name__},
        )
    block_type = value.get("type")
    if not isinstance(block_type, str):
        raise NodeConfigError("Slack block requires a type", details={"field": field})
    allowed = {
        "header": {"type", "text", "block_id"},
        "section": {"type", "text", "fields", "block_id"},
        "context": {"type", "elements", "block_id"},
        "divider": {"type", "block_id"},
    }
    if block_type not in allowed:
        raise NodeConfigError(
            "Unsupported Slack block type",
            details={"field": field, "block_type": block_type},
        )
    unknown = set(value) - allowed[block_type]
    if unknown:
        raise NodeConfigError(
            "Unsupported field in Slack block",
            details={"field": field, "unsupported": sorted(unknown)},
        )
    block: dict[str, Any] = {"type": block_type}
    if "block_id" in value:
        block_id = value["block_id"]
        if not isinstance(block_id, str) or not block_id.strip() or len(block_id) > 255:
            raise NodeConfigError(
                "Slack block_id must be a non-empty string up to 255 characters",
                details={"field": f"{field}.block_id"},
            )
        block["block_id"] = block_id
    if block_type == "divider":
        return block
    if block_type == "header":
        block["text"] = _validate_slack_text(
            value.get("text"),
            field=f"{field}.text",
            allowed_types=("plain_text",),
            max_length=150,
        )
        return block
    if block_type == "section":
        block["text"] = _validate_slack_text(
            value.get("text"),
            field=f"{field}.text",
            allowed_types=("plain_text", "mrkdwn"),
            max_length=3000,
        )
        if "fields" in value:
            fields = value["fields"]
            if not isinstance(fields, (list, tuple)) or not 1 <= len(fields) <= 10:
                raise NodeConfigError(
                    "Slack section fields must contain between 1 and 10 text objects",
                    details={"field": f"{field}.fields"},
                )
            block["fields"] = [
                _validate_slack_text(
                    item,
                    field=f"{field}.fields[{item_index}]",
                    allowed_types=("plain_text", "mrkdwn"),
                    max_length=2000,
                )
                for item_index, item in enumerate(fields)
            ]
        return block
    elements = value.get("elements")
    if not isinstance(elements, (list, tuple)) or not 1 <= len(elements) <= 10:
        raise NodeConfigError(
            "Slack context block requires 1 to 10 elements",
            details={"field": f"{field}.elements"},
        )
    block["elements"] = [
        _validate_slack_text(
            item,
            field=f"{field}.elements[{item_index}]",
            allowed_types=("plain_text", "mrkdwn"),
            max_length=3000,
        )
        for item_index, item in enumerate(elements)
    ]
    return block


def _validate_slack_text(
    value: object,
    *,
    field: str,
    allowed_types: tuple[str, ...],
    max_length: int,
) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise NodeConfigError("Slack text object must be an object", details={"field": field})
    unknown = set(value) - {"type", "text"}
    if unknown:
        raise NodeConfigError(
            "Unsupported field in Slack text object",
            details={"field": field, "unsupported": sorted(unknown)},
        )
    text_type = value.get("type")
    if text_type not in allowed_types:
        raise NodeConfigError(
            "Unsupported Slack text object type",
            details={"field": field, "allowed": list(allowed_types)},
        )
    text = value.get("text")
    if not isinstance(text, str) or not text.strip():
        raise NodeConfigError(
            "Slack text must be a non-empty string",
            details={"field": field},
        )
    if len(text) > max_length:
        raise NodeConfigError(
            f"Slack text exceeds {max_length} characters",
            details={"field": field, "max_length": max_length},
        )
    return {"type": text_type, "text": text}


def _sign_dingtalk_url(
    url: str,
    secret: str,
    clock: Callable[[], float] | None,
) -> str:
    now = time.time() if clock is None else clock()
    if (
        isinstance(now, bool)
        or not isinstance(now, (int, float))
        or not math.isfinite(float(now))
    ):
        raise NodeExecutionError(
            "DingTalk signing clock returned an invalid timestamp",
            details={"reason": "invalid_clock"},
        )
    timestamp = str(int(float(now) * 1000))
    string_to_sign = f"{timestamp}\n{secret}".encode("utf-8")
    digest = hmac.new(secret.encode("utf-8"), string_to_sign, hashlib.sha256).digest()
    sign = base64.b64encode(digest).decode("ascii")
    parts = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    query = [(key, value) for key, value in query if key not in {"timestamp", "sign"}]
    query.extend((("timestamp", timestamp), ("sign", sign)))
    encoded_query = urllib.parse.urlencode(query)
    return urllib.parse.urlunsplit(
        (parts.scheme, parts.netloc, parts.path, encoded_query, parts.fragment)
    )


def _send_json_webhook(
    *,
    kind: str,
    url: str,
    body: bytes,
    payload: Any,
    headers: dict[str, str],
    timeout: float,
    raise_for_status: bool,
    allow_private: bool,
    transport: Transport | None,
    secrets: tuple[str, ...],
) -> dict[str, Any]:
    safe_headers = _sanitize_headers(headers, secrets)
    safe_url = _safe_webhook_url(url)
    LOGGER.debug(
        "Dispatching %s to %s headers=%s payload=%s",
        kind,
        safe_url,
        safe_headers,
        _redact_value(payload, secrets),
    )
    request = urllib.request.Request(url, data=body, headers=headers, method="POST")
    response: Any = None
    try:
        if transport is not None:
            response = transport(request, timeout)
        else:
            opener = urllib.request.build_opener(
                _SafeNotifyRedirectHandler(allow_private=allow_private)
            )
            response = opener.open(request, timeout=timeout)
        status, response_headers, text = _read_http_response(response, safe_url=safe_url)
        safe_response_headers = _sanitize_headers(response_headers, secrets)
        if not 200 <= status < 300:
            safe_body = _redact_text(text[:4096], secrets)
            if raise_for_status:
                raise HttpStatusError(
                    method="POST",
                    url=safe_url,
                    status=status,
                    body=safe_body,
                    response_headers=safe_response_headers,
                )
            LOGGER.warning("%s failed with HTTP status %s at %s", kind, status, safe_url)
            return {
                "ok": False,
                "status": status,
                "headers": safe_response_headers,
                "body": safe_body,
                "content_type": response_headers.get("content-type", ""),
            }
        LOGGER.info("%s delivered to %s with status %s", kind, safe_url, status)
        return {
            "ok": True,
            "status": status,
            "headers": safe_response_headers,
            "body": _parse_response_body(text, response_headers),
            "content_type": response_headers.get("content-type", ""),
        }
    except (HttpStatusError, HttpNetworkError):
        raise
    except NodeConfigError:
        raise
    except urllib.error.HTTPError as exc:
        try:
            status = exc.code
            response_headers = _normalize_response_headers(getattr(exc, "headers", {}) or {})
            try:
                raw = exc.read(MAX_RESPONSE_BYTES + 1)
            except Exception:
                raw = b""
            payload_bytes = raw if isinstance(raw, bytes) else bytes(raw)
            text = _decode_body(payload_bytes[:MAX_RESPONSE_BYTES], response_headers)
            safe_response_headers = _sanitize_headers(response_headers, secrets)
            safe_body = _redact_text(text[:4096], secrets)
            if raise_for_status:
                raise HttpStatusError(
                    method="POST",
                    url=safe_url,
                    status=status,
                    body=safe_body,
                    response_headers=safe_response_headers,
                ) from None
            LOGGER.warning("%s failed with HTTP status %s at %s", kind, status, safe_url)
            return {
                "ok": False,
                "status": status,
                "headers": safe_response_headers,
                "body": safe_body,
                "content_type": response_headers.get("content-type", ""),
            }
        finally:
            close = getattr(exc, "close", None)
            if callable(close):
                close()
    except (urllib.error.URLError, TimeoutError, socket.timeout, OSError) as exc:
        reason = _network_reason(exc)
        LOGGER.warning("%s network failure at %s: %s", kind, safe_url, reason)
        raise HttpNetworkError(
            f"Webhook POST request failed: {reason}",
            method="POST",
            url=safe_url,
            reason=reason,
        ) from None
    except NodeExecutionError:
        raise
    except Exception as exc:
        reason = f"transport_error:{type(exc).__name__}"
        LOGGER.warning("%s transport failure at %s: %s", kind, safe_url, reason)
        raise HttpNetworkError(
            f"Webhook POST request failed: {reason}",
            method="POST",
            url=safe_url,
            reason=reason,
        ) from None
    finally:
        if response is not None:
            close = getattr(response, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:
                    pass


def _read_http_response(response: Any, *, safe_url: str) -> tuple[int, dict[str, str], str]:
    status = _response_status(response, safe_url=safe_url)
    headers = _normalize_response_headers(getattr(response, "headers", {}) or {})
    reader = getattr(response, "read", None)
    if not callable(reader):
        return status, headers, ""
    try:
        try:
            raw = reader(MAX_RESPONSE_BYTES + 1)
        except TypeError:
            raw = reader()
    except Exception as exc:
        raise HttpNetworkError(
            "Failed while reading webhook response",
            method="POST",
            url=safe_url,
            reason=f"read_error:{type(exc).__name__}",
        ) from None
    if isinstance(raw, str):
        payload = raw.encode("utf-8")
    elif isinstance(raw, (bytes, bytearray)):
        payload = bytes(raw)
    else:
        try:
            payload = bytes(raw)
        except Exception:
            raise HttpNetworkError(
                "Webhook response body had an unsupported type",
                method="POST",
                url=safe_url,
                reason="invalid_response_body",
            ) from None
    if len(payload) > MAX_RESPONSE_BYTES:
        raise NodeExecutionError(
            f"Webhook response exceeded {MAX_RESPONSE_BYTES} bytes",
            details={"status": status, "max_bytes": MAX_RESPONSE_BYTES},
        )
    return status, headers, _decode_body(payload, headers)


def _response_status(response: Any, *, safe_url: str) -> int:
    status = getattr(response, "status", None)
    if status is None:
        status = getattr(response, "code", None)
    if status is None:
        status = getattr(response, "status_code", None)
    if status is None and callable(getattr(response, "getcode", None)):
        status = response.getcode()
    if isinstance(status, bool) or not isinstance(status, int):
        raise HttpNetworkError(
            "Webhook response did not provide an integer status code",
            method="POST",
            url=safe_url,
            reason="invalid_response_status",
        )
    return status


def _normalize_response_headers(headers: Any) -> dict[str, str]:
    if isinstance(headers, Mapping):
        items = headers.items()
    elif callable(getattr(headers, "items", None)):
        items = headers.items()
    else:
        return {}
    return {str(key).lower(): str(value) for key, value in items}


def _decode_body(payload: bytes, headers: Mapping[str, str]) -> str:
    content_type = headers.get("content-type", "")
    charset = "utf-8"
    match = re.search(r"charset=([A-Za-z0-9._-]+)", content_type, re.IGNORECASE)
    if match:
        charset = match.group(1)
    try:
        return payload.decode(charset)
    except (LookupError, UnicodeDecodeError):
        return payload.decode("utf-8", errors="replace")


def _parse_response_body(text: str, headers: Mapping[str, str]) -> Any:
    if not text.strip():
        return ""
    content_type = headers.get("content-type", "").lower()
    stripped = text.lstrip()
    if "json" in content_type or (not content_type and stripped[:1] in {"{", "["}):
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return text
    return text


def _network_reason(exc: BaseException) -> str:
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    if isinstance(exc, urllib.error.URLError):
        nested = exc.reason
        if isinstance(nested, (TimeoutError, socket.timeout)):
            return "timeout"
        return f"url_error:{type(nested).__name__}"
    return f"network_error:{type(exc).__name__}"


def _safe_webhook_url(url: str) -> str:
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "[REDACTED_URL]"
    hostname = parts.hostname or ""
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    try:
        port = parts.port
    except ValueError:
        port = None
    netloc = hostname if port is None else f"{hostname}:{port}"
    path = "/[REDACTED]" if parts.path and parts.path != "/" else parts.path
    return urllib.parse.urlunsplit((parts.scheme, netloc, path, "", ""))


def _is_sensitive_key(key: object) -> bool:
    normalized = re.sub(r"[^a-z0-9]", "", str(key).lower())
    return normalized in _SENSITIVE_KEYS or any(
        token in normalized for token in _SENSITIVE_KEY_TOKENS
    )


def _redact_text(value: str, secrets: Sequence[str]) -> str:
    redacted = value
    for secret in secrets:
        if len(secret) >= 4:
            redacted = redacted.replace(secret, "[REDACTED]")
    return redacted


def _redact_value(value: Any, secrets: Sequence[str] = ()) -> Any:
    if isinstance(value, Mapping):
        return {
            key: ("[REDACTED]" if _is_sensitive_key(key) else _redact_value(item, secrets))
            for key, item in value.items()
        }
    if isinstance(value, (list, tuple)):
        return [_redact_value(item, secrets) for item in value]
    if isinstance(value, str):
        return _redact_text(value, secrets)
    return value


def _sanitize_headers(headers: Mapping[str, str], secrets: Sequence[str] = ()) -> dict[str, str]:
    return {
        key: ("[REDACTED]" if _is_sensitive_key(key) else _redact_text(value, secrets))
        for key, value in headers.items()
    }


def webhook_notify(context: ExecutionContext) -> dict[str, Any]:
    """Default webhook notification handler using the standard-library opener."""

    return WebhookNotifyNode()(context)


def slack_notify(context: ExecutionContext) -> dict[str, Any]:
    """Default Slack-compatible notification handler."""

    return SlackNotifyNode()(context)


def chat_webhook(context: ExecutionContext) -> dict[str, Any]:
    """Default generic chat webhook handler."""

    return ChatWebhookNode()(context)


def register_handlers(
    registry: Any,
    *,
    transport: Transport | None = None,
    allow_private: bool = False,
) -> None:
    registry.register_kind(
        "action",
        "webhook_notify",
        WebhookNotifyNode(transport=transport, allow_private=allow_private),
    )
    registry.register_kind(
        "action",
        "slack_notify",
        SlackNotifyNode(transport=transport, allow_private=allow_private),
    )
    registry.register_kind(
        "action",
        "chat_webhook",
        ChatWebhookNode(transport=transport, allow_private=allow_private),
    )


__all__ = [
    "ChatWebhookNode",
    "DEFAULT_TIMEOUT",
    "MAX_PAYLOAD_BYTES",
    "MAX_RESPONSE_BYTES",
    "MAX_SLACK_BLOCKS",
    "MAX_TIMEOUT",
    "SIGNATURE_HEADER",
    "SlackNotifyNode",
    "WebhookNotifyNode",
    "chat_webhook",
    "register_handlers",
    "slack_notify",
    "webhook_notify",
]
