# Webhooks

`flowforge.webhooks` is an in-memory outbound webhook subsystem. It provides
tenant-scoped endpoint registration, event fan-out, deterministic JSON bodies,
Stripe-style HMAC-SHA256 signing, retries with full jitter and `Retry-After`,
per-endpoint circuit breakers, SSRF-safe URL validation, delivery statistics,
and JSON state export/import. It uses only the Python 3.12 standard library and
accepts an injectable clock, transport, RNG, and secret store.

## Quick start

```python
from flowforge.webhooks import (
    RetryPolicy,
    WebhookEvent,
    WebhookResponse,
    WebhookService,
)

requests = []


def transport(request):
    requests.append(request)
    return WebhookResponse(200, {}, b"ok")


service = WebhookService(
    transport=transport,
    retry_policy=RetryPolicy(
        base_delay_seconds=1.0,
        max_delay_seconds=300.0,
        max_attempts=5,
    ),
    secret_store={"whsec_primary": "replace-with-a-real-secret"},
)

service.create_endpoint(
    "ep-orders",
    tenant_id="tenant-payments",
    url="https://hooks.example.com/orders",
    event_patterns=("workflow.*", "order.created"),
    secret_id="whsec_primary",
)

event = WebhookEvent(
    id="evt-1001",
    type="workflow.completed",
    tenant_id="tenant-payments",
    payload={"workflow_id": "wf-42", "status": "completed"},
    idempotency_key="workflow-completed:wf-42",
)

queued = service.dispatch_event(event)
service.deliver_due()
```

`dispatch_event()` queues one pending `Delivery` per matching, enabled endpoint
and returns a `DispatchResult` containing the event, queued deliveries, and
matched endpoint IDs. Call `deliver_due()` whenever pending deliveries are due
(for example, from a worker loop), or pass an explicit `now` for deterministic
processing.

## Endpoints and events

`WebhookEndpoint` is immutable and stores only a `secret_id` reference, never a
raw signing secret. Its main fields are:

- `id`, `tenant_id`, `url`, `event_patterns` (default `("*",)`)
- `secret_id`, `enabled`, `created_at`
- custom `headers`, `timeout_seconds` (default 10, maximum 300)
- `max_attempts` (default 5, allowed range 1..20)
- `previous_secret_id` and `rotation_until` during secret rotation

`WebhookService` provides endpoint CRUD and lifecycle operations:
`create_endpoint`, `get_endpoint`/`require_endpoint`/`find_endpoint`,
`list_endpoints(tenant_id=..., enabled=...)`, `update_endpoint`,
`enable_endpoint`, `disable_endpoint`, `delete_endpoint`, and
`test_ping`/`ping_endpoint` (aliases `ping`, `send_test_ping`). `test_ping()`
queues a `webhook.ping` event directly to one endpoint, bypassing event filters;
pass `deliver=True` to attempt immediate delivery.

`WebhookEvent` is immutable and contains `id`, `type`, `tenant_id`, `payload`,
`occurred_at`, and optional `idempotency_key`. Its payload must be a JSON object
up to 1 MiB with a maximum nesting depth of 32. `to_canonical_body()` emits the
compact, key-sorted UTF-8 JSON envelope that is actually signed and sent.

### Event patterns

Event types are dot-separated lowercase segments, for example
`workflow.created`, `workflow.step.completed`, or `order.created`.
Patterns use `*` as a wildcard:

- `"*"` matches every event type.
- `"workflow.*"` matches workflow events such as `workflow.created` and
  `workflow.step.completed`.
- Partial segment wildcards such as `"workflow.created*"` are accepted.
- `**`, empty segments, uppercase characters, and invalid segment syntax are
  rejected with `InvalidEventPatternError`.

`event_matches(patterns, event_type)` returns whether any pattern matches, and
`event_pattern_matches(pattern, event_type)` checks a single pattern. During
fan-out, an endpoint is selected only when it is enabled, its `tenant_id`
matches the event's tenant, and at least one of its patterns matches the event
type.

## Dispatch and delivery

`dispatch_event(event)` validates the event and each endpoint URL, then creates
pending deliveries in endpoint iteration order. If an endpoint's circuit is
open, its delivery is queued with `next_attempt_at` set to the circuit's
`open_until` timestamp.

`WebhookDispatcher.deliver_due(now=None)` processes pending deliveries whose
`next_attempt_at` is due, in stable due order (earliest next attempt, then
creation time, then queue insertion order). Each attempt sends a `POST` request
through the configured transport. A transport may be a callable accepting a
`WebhookRequest` or an object exposing `.send(request)`; it returns a
`WebhookResponse`, a mapping, or an object with `status_code`, `headers`, and
`body`.

Outbound requests include these FlowForge headers (custom endpoint headers
cannot override them):

- `Content-Type: application/json`
- `X-FlowForge-Event`, `X-FlowForge-Event-Id`, `X-FlowForge-Delivery`
- `X-FlowForge-Attempt`, `X-FlowForge-Timestamp`
- `X-FlowForge-Signature`
- `Idempotency-Key` (the event's idempotency key, falling back to its ID)

Delivery outcomes:

- `2xx` response: delivery becomes `delivered`; the endpoint circuit closes.
- Retryable status (`408`, `429`, or `500`-`599` by default): the delivery stays
  `pending` until retries are exhausted, then becomes `dead`.
- Other non-2xx status or a missing secret: the delivery becomes `failed`.
- Transport exceptions and invalid transport responses are treated as retryable
  failures.
- An open circuit defers the delivery without consuming an attempt.

Delivery queries are available on the dispatcher:
`pending_deliveries`, `deliveries_for_endpoint`, `deliveries_for_event`,
`deliveries_by_status`, `list_deliveries`, and `get_delivery`. `stats()` returns
aggregate and per-endpoint counters (`total`, `pending`, `delivered`, `failed`,
`dead`, `success_rate`, last success/failure timestamps). `success_rate` is
`delivered / terminal`, or `0.0` when there are no terminal deliveries.

## Receiver signature verification

Signatures use the header `X-FlowForge-Signature` with the format
`t=<unix-seconds>,v1=<hex-digest>[,v1=<hex-digest>...]`. The digest is
HMAC-SHA256 over the exact bytes:

```text
<timestamp-as-ascii>.<raw-request-body>
```

using the endpoint signing secret as the UTF-8 key. The body must be verified
exactly as received, before any JSON parsing or reserialization. The default
timestamp tolerance is 300 seconds, and verification uses constant-time digest
comparison.

Recommended receiver verification:

```python
from flowforge.webhooks import SignatureError, verify_signature_or_raise

CURRENT_SECRET = "replace-with-a-real-secret"
PREVIOUS_SECRET = None  # set during a secret rotation window


def receive_webhook(raw_body: bytes, headers: dict[str, str]) -> dict:
    try:
        verified = verify_signature_or_raise(
            raw_body,
            headers["X-FlowForge-Signature"],
            CURRENT_SECRET,
            previous_secret=PREVIOUS_SECRET,
            tolerance_seconds=300,
        )
    except SignatureError:
        raise

    # verified.timestamp is the signed Unix timestamp.
    # Parse and process the event only after verification succeeds.
    return {"timestamp": verified.timestamp, "body": raw_body}
```

`verify_signature()` is a boolean wrapper around the same check. The lower-level
helpers `parse_signature_header()`, `compute_signature()`, `sign()`, and
`format_signature_header()` are also public. A receiver that checks manually
must accept any `v1` tag, compare digests with `hmac.compare_digest`, and reject
timestamps outside its tolerance window.

## Retry schedule

`RetryPolicy` defaults to `base_delay_seconds=1.0`, `max_delay_seconds=300.0`,
`max_attempts=5`, and retryable status codes `{408, 429, 500..599}`. Attempt
numbers are one-based failed-attempt numbers. The exponential cap is:

```text
cap = min(max_delay_seconds, base_delay_seconds * 2 ** (attempt - 1))
```

Full jitter selects a delay uniformly from `[0, cap]`. With default settings
and an endpoint using `max_attempts=5`:

| Failed attempt | Exponential cap | Jittered delay | Next state |
| --- | --- | --- | --- |
| 1 | 1 s | 0..1 s | pending retry |
| 2 | 2 s | 0..2 s | pending retry |
| 3 | 4 s | 0..4 s | pending retry |
| 4 | 8 s | 0..8 s | pending retry |
| 5 | 16 s | not scheduled | dead |

The endpoint's `max_attempts` is the total number of attempts; once it is
reached, a retryable failure becomes `dead`. A valid `Retry-After` response
header overrides the jittered delay. It may be numeric seconds or an HTTP-date;
past dates yield zero, and invalid values are ignored. If the endpoint circuit
opens, the next attempt is deferred to at least `open_until`.

Use `is_retryable_status()`, `retry_after_seconds()`/`parse_retry_after()`, and
`RetryPolicy.backoff_cap()`, `delay_seconds()`, `next_delay()`, or
`should_retry()` directly when implementing custom workers.

## Circuit breaker

Each endpoint has an independent closed/open/half-open circuit breaker. The
dispatcher defaults are `failure_threshold=5` and `circuit_open_seconds=60.0`.
Consecutive retryable failures increment the endpoint counter; reaching the
threshold opens the circuit for the configured duration.

While open, attempts for that endpoint are deferred with `CircuitOpenError`
internally and the delivery remains pending until `open_until`. When the open
window expires, the circuit becomes half-open and permits one probe request:

- A successful probe closes the circuit and resets the failure count.
- A failed probe reopens the circuit for a fresh open window.
- Concurrent requests while a probe is in flight are deferred.

Inspect or reset state with `dispatcher.circuit_state(endpoint_id, now=...)`,
`circuit_open_until(endpoint_id)`, and `reset_circuit(endpoint_id=None)`.
`CircuitState` exposes `closed`, `open`, and `half_open`.

## SSRF protection

Webhook URLs are validated by `validate_webhook_url()`. By default
`allow_private_networks=False`, and the policy is enforced when endpoints are
created or updated, when events are dispatched, and immediately before each
delivery attempt. Validation requires:

- `http` or `https` scheme, no embedded credentials, and no URL fragment
- a valid host and optional port in `1..65535`
- no whitespace or control characters and a maximum URL length of 2048
- canonical host syntax; non-canonical numeric/hex forms such as `0x7f000001`
  and malformed all-numeric hosts are rejected
- rejection of `localhost`, `*.localhost`, `*.local`, `metadata`, and
  `metadata.google.internal`
- rejection of private, loopback, link-local, reserved, multicast, unspecified,
  and other non-global literal IP addresses

Setting `allow_private_networks=True` explicitly permits private and loopback
targets for internal deployments or tests. The package validates hostnames and
literal IPs without performing DNS resolution; production transports should
also apply their own network egress controls.

## Secret rotation

Signing secrets live in `InMemorySecretStore` or any supplied mapping. Endpoint
objects and exported state reference secrets by ID only. `InMemorySecretStore`
is thread-safe and its `repr` lists IDs without exposing values.

Rotate an endpoint secret with a dual-signing window:

```python
rotated = service.rotate_secret(
    "ep-orders",
    "new-signing-secret",
    rotation_window_seconds=3600,
)

# During the window the dispatcher signs with both secrets, producing
# t=<ts>,v1=<new>,v1=<old>. Receivers should verify with both current and
# previous secrets.

service.finish_secret_rotation("ep-orders")
```

The default rotation window is 86,400 seconds
(`DEFAULT_ROTATION_WINDOW_SECONDS`). Supply either
`rotation_window_seconds` or an absolute `rotation_until`, not both; an absolute
deadline must be in the future. `new_secret_id` optionally moves the new secret
to a different ID. The old secret remains referenced by `previous_secret_id`
and is emitted as an additional `v1` tag until `rotation_until`; after the
window only the current secret is emitted. `finish_secret_rotation()` (aliases
`complete_secret_rotation`, `end_secret_rotation`) clears the previous
reference immediately. `sign_with_rotation()` provides the same dual-signing
behavior for custom delivery code.

## Export and import

`service.export_state()` returns a JSON-compatible dictionary with format
`flowforge.webhooks.state`, version `1`, endpoints, events, deliveries,
referenced `secret_ids`, and the retry policy. Raw secrets are never included.
`service.export_state_json(indent=None)` returns compact, key-sorted JSON by
default, or pretty-printed JSON when `indent` is supplied.

```python
state_text = service.export_state_json(indent=2)

restored = WebhookService(
    transport=transport,
    secret_store={"whsec_primary": "replace-with-a-real-secret"},
)
restored.import_state(state_text, replace=True)
```

`import_state()` accepts a mapping, JSON text, `bytes`, or `bytearray` and
validates the format, schema version, unknown fields, duplicate IDs, event and
endpoint references, URLs under the target service's SSRF policy, and that every
referenced secret ID exists in the target secret store. Secret values must be
provisioned in the target store out of band. Validation completes before any
mutation, so a failed import leaves existing service state unchanged.

With `replace=True` (default), imported endpoints, events, and deliveries
replace the current collections. With `replace=False`, new endpoints/events/
deliveries are merged; re-importing an identical endpoint is idempotent, while a
conflicting endpoint ID or duplicate event/delivery in the input raises
`WebhookStateError`. Import also applies the exported retry policy and resets
circuit-breaker state.
