from __future__ import annotations

import html
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, time, timedelta, timezone, tzinfo
from types import MappingProxyType
from typing import Any

from .channels import Channel, DeliveryResult, Notification, Priority


Clock = Callable[[], datetime]
_PLACEHOLDER_RE = re.compile(r"{{\s*([^{}\s]+)\s*}}")
_TIME_RE = re.compile(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?$")


def render(
    template: str,
    context: Mapping[str, Any],
    *,
    html_escape: bool = False,
) -> str:
    if not isinstance(template, str):
        raise TypeError("template must be a string")
    if not isinstance(context, Mapping):
        raise TypeError("context must be a mapping")

    def replace_placeholder(match: re.Match[str]) -> str:
        path = match.group(1)
        value: Any = context
        for part in path.split("."):
            if isinstance(value, Mapping) and part in value:
                value = value[part]
            else:
                raise KeyError(path)
        rendered = str(value)
        return html.escape(rendered, quote=True) if html_escape else rendered

    return _PLACEHOLDER_RE.sub(replace_placeholder, template)


def _parse_clock_time(value: time | str, field_name: str) -> time:
    if isinstance(value, time):
        return value.replace(tzinfo=None)
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a time or HH:MM string")
    match = _TIME_RE.fullmatch(value.strip())
    if match is None:
        raise ValueError(f"invalid {field_name} {value!r}; expected HH:MM or HH:MM:SS")
    hour, minute, second = (int(part or 0) for part in match.groups())
    try:
        return time(hour, minute, second)
    except ValueError as exc:
        raise ValueError(f"invalid {field_name} {value!r}") from exc


@dataclass(frozen=True)
class QuietHours:
    start: time | str
    end: time | str
    timezone: tzinfo | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "start", _parse_clock_time(self.start, "quiet hours start"))
        object.__setattr__(self, "end", _parse_clock_time(self.end, "quiet hours end"))
        if self.timezone is not None and not isinstance(self.timezone, tzinfo):
            raise TypeError("quiet hours timezone must be a tzinfo instance")

    def _clock_time(self, now: datetime) -> time:
        if self.timezone is not None and now.tzinfo is not None:
            now = now.astimezone(self.timezone)
        return now.timetz().replace(tzinfo=None)

    def contains(self, now: datetime) -> bool:
        if not isinstance(now, datetime):
            raise TypeError("now must be a datetime")
        current = self._clock_time(now)
        start = self.start
        end = self.end
        if start == end:
            return False
        if start < end:
            return start <= current < end
        return current >= start or current < end

    def is_quiet(self, now: datetime) -> bool:
        return self.contains(now)


@dataclass
class SendSummary:
    notification: Notification
    results: list[DeliveryResult] = field(default_factory=list)
    success: bool = False
    suppressed: bool = False
    reason: str | None = None
    completed_at: datetime | None = None

    @property
    def attempts(self) -> int:
        return len(self.results)

    @property
    def final(self) -> DeliveryResult | None:
        return self.results[-1] if self.results else None

    @property
    def channel(self) -> str | None:
        return self.final.channel if self.final is not None else None

    @property
    def error(self) -> str | None:
        if self.suppressed:
            return self.reason
        if self.success:
            return None
        if self.final is not None:
            return self.final.error
        if self.reason == "no_channels":
            return "no channels available"
        return self.reason or "no channels available"

    @property
    def delivered(self) -> bool:
        return self.success

    def to_dict(self) -> dict[str, Any]:
        return {
            "notification_id": self.notification.id,
            "success": self.success,
            "suppressed": self.suppressed,
            "reason": self.reason,
            "attempts": self.attempts,
            "channel": self.channel,
            "error": self.error,
            "results": [
                {
                    "success": result.success,
                    "channel": result.channel,
                    "recipient": result.recipient,
                    "notification_id": result.notification_id,
                    "message_id": result.message_id,
                    "error": result.error,
                    "retryable": result.retryable,
                    "metadata": dict(result.metadata),
                    "delivered_at": (
                        result.delivered_at.isoformat()
                        if result.delivered_at is not None
                        else None
                    ),
                }
                for result in self.results
            ],
            "completed_at": (
                self.completed_at.isoformat() if self.completed_at is not None else None
            ),
        }


class NotificationService:
    def __init__(
        self,
        channels: Mapping[str, Channel] | Iterable[Channel] | None = None,
        *,
        preferences: Mapping[str, Sequence[str]] | None = None,
        quiet_hours: QuietHours | None = None,
        clock: Clock | None = None,
        dedupe_window: timedelta | int | float | None = timedelta(minutes=5),
        bypass_priorities: Iterable[Priority | str] = (Priority.HIGH, Priority.URGENT),
        default_channel_order: Sequence[str] | None = None,
    ) -> None:
        self._channels: dict[str, Channel] = {}
        if channels is not None:
            if isinstance(channels, Mapping):
                for name, channel in channels.items():
                    self.register_channel(channel, name=name)
            else:
                for channel in channels:
                    self.register_channel(channel)

        self._preferences: dict[str, list[str]] = {}
        if preferences is not None:
            for recipient, order in preferences.items():
                self.set_preferences(recipient, order)

        self._quiet_hours: QuietHours | None = quiet_hours
        if quiet_hours is not None and not isinstance(quiet_hours, QuietHours):
            raise TypeError("quiet_hours must be a QuietHours instance")
        self._recipient_quiet_hours: dict[str, QuietHours | None] = {}
        self._clock: Clock = clock or (lambda: datetime.now(timezone.utc))
        self._dedupe_window = self._normalize_window(dedupe_window)
        self._dedupe: dict[str, datetime] = {}
        self._bypass_priorities = frozenset(Priority.coerce(item) for item in bypass_priorities)
        self._default_channel_order = (
            list(default_channel_order) if default_channel_order is not None else None
        )

    @staticmethod
    def _normalize_window(value: timedelta | int | float | None) -> timedelta | None:
        if value is None:
            return None
        if isinstance(value, timedelta):
            window = value
        elif isinstance(value, bool) or not isinstance(value, (int, float)):
            raise TypeError("dedupe_window must be a timedelta, number of seconds, or None")
        else:
            window = timedelta(seconds=value)
        if window.total_seconds() < 0:
            raise ValueError("dedupe_window must not be negative")
        return window

    @property
    def channels(self) -> Mapping[str, Channel]:
        return MappingProxyType(self._channels)

    @property
    def preferences(self) -> Mapping[str, tuple[str, ...]]:
        return {recipient: tuple(order) for recipient, order in self._preferences.items()}

    @property
    def quiet_hours(self) -> QuietHours | None:
        return self._quiet_hours

    @property
    def dedupe_window(self) -> timedelta | None:
        return self._dedupe_window

    def register_channel(self, channel: Channel, *, name: str | None = None, replace: bool = False) -> NotificationService:
        if not hasattr(channel, "send") or not callable(channel.send):
            raise TypeError("channel must provide a callable send(notification) method")
        channel_name = name if name is not None else getattr(channel, "name", None)
        if channel_name is None:
            channel_name = getattr(channel, "channel", None)
        if not isinstance(channel_name, str) or not channel_name.strip():
            raise ValueError("channel name must not be empty")
        channel_name = channel_name.strip()
        if channel_name in self._channels and not replace:
            raise ValueError(f"channel {channel_name!r} is already registered")
        self._channels[channel_name] = channel
        return self

    add_channel = register_channel

    def register_channels(self, *channels: Channel, replace: bool = False) -> NotificationService:
        for channel in channels:
            self.register_channel(channel, replace=replace)
        return self

    def unregister_channel(self, name: str) -> Channel | None:
        return self._channels.pop(name, None)

    def get_channel(self, name: str) -> Channel:
        return self._channels[name]

    def set_preferences(self, recipient: str, channels: Sequence[str] | str) -> NotificationService:
        if not isinstance(recipient, str) or not recipient:
            raise ValueError("recipient must not be empty")
        if isinstance(channels, str):
            order = [channels]
        else:
            order = list(channels)
        for channel in order:
            if not isinstance(channel, str) or not channel.strip():
                raise ValueError("preference channel names must be non-empty strings")
        deduped: list[str] = []
        for channel_name in order:
            channel_name = channel_name.strip()
            if channel_name not in deduped:
                deduped.append(channel_name)
        self._preferences[recipient] = deduped
        return self

    set_preference = set_preferences

    def get_preferences(self, recipient: str) -> list[str]:
        if recipient in self._preferences:
            return list(self._preferences[recipient])
        if self._default_channel_order is not None:
            return list(self._default_channel_order)
        return []

    def clear_preferences(self, recipient: str | None = None) -> None:
        if recipient is None:
            self._preferences.clear()
        else:
            self._preferences.pop(recipient, None)

    def set_quiet_hours(
        self,
        quiet_hours: QuietHours | None,
        *,
        recipient: str | None = None,
    ) -> NotificationService:
        if quiet_hours is not None and not isinstance(quiet_hours, QuietHours):
            raise TypeError("quiet_hours must be a QuietHours instance or None")
        if recipient is None:
            self._quiet_hours = quiet_hours
        else:
            self._recipient_quiet_hours[recipient] = quiet_hours
        return self

    def clear_quiet_hours(self, recipient: str | None = None) -> None:
        if recipient is None:
            self._quiet_hours = None
            self._recipient_quiet_hours.clear()
        else:
            self._recipient_quiet_hours.pop(recipient, None)

    def _quiet_hours_for(self, recipient: str) -> QuietHours | None:
        if recipient in self._recipient_quiet_hours:
            return self._recipient_quiet_hours[recipient]
        return self._quiet_hours

    def _now(self) -> datetime:
        now = self._clock()
        if not isinstance(now, datetime):
            raise TypeError("clock must return a datetime")
        if now.tzinfo is None:
            return now.replace(tzinfo=timezone.utc)
        return now.astimezone(timezone.utc)

    def _route(self, notification: Notification, override: Sequence[str] | None) -> list[str]:
        if override is not None:
            route = list(override)
        else:
            preferred = self._preferences.get(notification.recipient)
            if preferred is not None:
                route = list(preferred)
            elif notification.channel:
                route = [notification.channel]
            else:
                route = list(self._default_channel_order or ())
        deduped: list[str] = []
        for name in route:
            if name not in deduped:
                deduped.append(name)
        return deduped

    def _is_duplicate(self, dedupe_key: str, now: datetime, window: timedelta) -> bool:
        expired = [
            key
            for key, sent_at in self._dedupe.items()
            if window.total_seconds() == 0 or now - sent_at >= window
        ]
        for key in expired:
            self._dedupe.pop(key, None)
        sent_at = self._dedupe.get(dedupe_key)
        if sent_at is None:
            return False
        return window.total_seconds() > 0 and now - sent_at < window

    def clear_dedupe(self) -> None:
        self._dedupe.clear()

    def render(
        self,
        template: str,
        context: Mapping[str, Any],
        *,
        html_escape: bool = False,
    ) -> str:
        return render(template, context, html_escape=html_escape)

    def send(
        self,
        notification: Notification | None = None,
        *,
        channel: str | None = None,
        recipient: str | None = None,
        subject: str | None = None,
        body: str | None = None,
        priority: Priority | str | None = None,
        metadata: Mapping[str, Any] | None = None,
        context: Mapping[str, Any] | None = None,
        subject_template: str | None = None,
        body_template: str | None = None,
        html_escape: bool = False,
        dedupe_key: str | None = None,
        dedupe_window: timedelta | int | float | None = None,
        channels: Sequence[str] | None = None,
        force: bool = False,
    ) -> SendSummary:
        if notification is None:
            notification = Notification(
                channel=channel or "",
                recipient=recipient or "",
                subject=subject or "",
                body=body or "",
                priority=priority if priority is not None else Priority.NORMAL,
                metadata=dict(metadata or {}),
            )
        else:
            updates: dict[str, Any] = {}
            if channel is not None:
                updates["channel"] = channel
            if recipient is not None:
                updates["recipient"] = recipient
            if subject is not None:
                updates["subject"] = subject
            if body is not None:
                updates["body"] = body
            if priority is not None:
                updates["priority"] = priority
            if metadata is not None:
                updates["metadata"] = dict(metadata)
            if updates:
                notification = replace(notification, **updates)

        if subject_template is not None or body_template is not None:
            template_context = context or {}
            rendered_subject = (
                render(subject_template, template_context, html_escape=html_escape)
                if subject_template is not None
                else notification.subject
            )
            rendered_body = (
                render(body_template, template_context, html_escape=html_escape)
                if body_template is not None
                else notification.body
            )
            notification = replace(
                notification,
                subject=rendered_subject,
                body=rendered_body,
            )
        elif context is not None:
            notification = replace(
                notification,
                subject=render(notification.subject, context, html_escape=html_escape),
                body=render(notification.body, context, html_escape=html_escape),
            )

        now = self._now()
        route = self._route(notification, channels)

        quiet_hours = self._quiet_hours_for(notification.recipient)
        if (
            not force
            and quiet_hours is not None
            and quiet_hours.is_quiet(now)
            and notification.priority not in self._bypass_priorities
        ):
            return SendSummary(
                notification=notification,
                success=False,
                suppressed=True,
                reason="quiet_hours",
                completed_at=now,
            )

        if not route:
            return SendSummary(
                notification=notification,
                success=False,
                reason="no_channels",
                completed_at=now,
            )

        key = dedupe_key
        if key is None:
            key = notification.metadata.get("dedupe_key")
        window = self._dedupe_window
        if dedupe_window is not None:
            window = self._normalize_window(dedupe_window)
        if key is not None:
            if not isinstance(key, str):
                raise TypeError("dedupe_key must be a string or None")
            if key and window is not None and window.total_seconds() > 0:
                if self._is_duplicate(key, now, window):
                    return SendSummary(
                        notification=notification,
                        success=False,
                        suppressed=True,
                        reason="dedupe",
                        completed_at=now,
                    )
                self._dedupe[key] = now

        results: list[DeliveryResult] = []
        for channel_name in route:
            provider = self._channels.get(channel_name)
            if provider is None:
                result = DeliveryResult.failed(
                    notification,
                    channel_name,
                    f"channel {channel_name!r} is not registered",
                    retryable=False,
                )
            else:
                try:
                    result = provider.send(notification)
                except Exception as exc:
                    result = DeliveryResult.failed(
                        notification,
                        channel_name,
                        f"{type(exc).__name__}: {exc}",
                        retryable=True,
                    )
                if not isinstance(result, DeliveryResult):
                    result = DeliveryResult.failed(
                        notification,
                        channel_name,
                        f"channel returned {type(result).__name__}, expected DeliveryResult",
                        retryable=False,
                    )
            results.append(result)
            if result.success:
                return SendSummary(
                    notification=notification,
                    results=results,
                    success=True,
                    completed_at=now,
                )

        return SendSummary(
            notification=notification,
            results=results,
            success=False,
            reason="delivery_failed",
            completed_at=now,
        )


__all__ = [
    "Clock",
    "NotificationService",
    "QuietHours",
    "SendSummary",
    "render",
]
