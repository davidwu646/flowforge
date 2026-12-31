# Notifications

`flowforge.notifications` provides channel abstractions and a routing service for
application notifications.

## Channels

- `WebhookChannel(name, url, poster, secret=None)` builds a JSON notification
  payload, signs its canonical JSON bytes with HMAC-SHA256, and passes
  `(url, payload, headers)` to the injected poster. When configured, the
  signature is sent in `X-FlowForge-Signature` as `sha256=<hex>`. Exception and
  retry decisions belong to the caller.
- `SlackChannel` is a webhook channel whose payload contains `text` and
  `blocks`. It accepts the same signed webhook setup.
- `EmailChannel(sender, name="email", from_address=None)` builds a text
  `email.message.EmailMessage` and passes it to the injected sender.
- `InMemoryChannel` records sent notifications and deliveries for tests and
  local development.

All channel calls return a `DeliveryResult`; injected callables may return a
`DeliveryResult`, a mapping, an object with `status_code`/`error`, a boolean,
or `None` to signal success.

## Routing and templates

```python
from flowforge.notifications import InMemoryChannel, NotificationService
from flowforge.notifications import Notification, Priority

primary = InMemoryChannel("email")
fallback = InMemoryChannel("sms")
service = NotificationService(
    [primary, fallback],
    preferences={"alice@example.com": ["email", "sms"]},
)
summary = service.send(
    Notification(recipient="alice@example.com", subject="Hello", body="Hi"),
)
```

Preference order controls delivery. If a channel returns a failed result or
raises, the service tries the next channel and aggregates all attempts in a
`SendSummary`.

`service.render(template, context, html_escape=False)` replaces `{{name}}` and
nested `{{user.name}}` placeholders. Missing variables raise `KeyError`.
Subject and body templates can also be passed directly to `send()`.

## Quiet hours and deduplication

`QuietHours("22:00", "07:00")` suppresses normal-priority notifications during
the configured window; `HIGH` and `URGENT` priorities bypass it by default.
Use `service.set_quiet_hours(..., recipient=...)` for recipient overrides.

Pass `dedupe_key` to `send()` to suppress repeat sends inside `dedupe_window`
(default five minutes). Both quiet hours and deduplication use the injected
`clock` callable, making behavior deterministic in tests.
