from __future__ import annotations

import unittest
from datetime import datetime, time, timedelta, timezone

from flowforge.notifications import (
    DeliveryResult,
    InMemoryChannel,
    Notification,
    NotificationService,
    Priority,
    QuietHours,
    SendSummary,
    render,
)


class FixedClock:
    def __init__(self, value: datetime):
        self.value = value

    def __call__(self) -> datetime:
        return self.value

    def advance(self, **kwargs) -> None:
        self.value += timedelta(**kwargs)


class FailingChannel:
    def __init__(self, name: str, *, raises: Exception | None = None):
        self.name = name
        self.raises = raises
        self.calls: list[Notification] = []

    def send(self, notification: Notification) -> DeliveryResult:
        self.calls.append(notification)
        if self.raises is not None:
            raise self.raises
        return DeliveryResult.failed(notification, self.name, "down")


class BadReturnChannel:
    def __init__(self, name: str):
        self.name = name
        self.calls = 0

    def send(self, notification: Notification):
        self.calls += 1
        return "not-a-result"


class RenderTests(unittest.TestCase):
    def test_replaces_simple_placeholder(self):
        self.assertEqual(render("Hello {{name}}", {"name": "Ada"}), "Hello Ada")

    def test_accepts_whitespace_inside_braces(self):
        self.assertEqual(render("Hi {{  name  }}!", {"name": "Ada"}), "Hi Ada!")

    def test_replaces_repeated_placeholder(self):
        self.assertEqual(render("{{x}}/{{x}}", {"x": 7}), "7/7")

    def test_replaces_multiple_placeholders(self):
        self.assertEqual(render("{{a}}-{{b}}", {"a": "A", "b": "B"}), "A-B")

    def test_replaces_nested_mapping_path(self):
        result = render("{{user.profile.name}}", {"user": {"profile": {"name": "Lin"}}})
        self.assertEqual(result, "Lin")

    def test_missing_variable_raises_key_error(self):
        with self.assertRaisesRegex(KeyError, "name"):
            render("Hello {{name}}", {})

    def test_missing_nested_variable_raises_key_error(self):
        with self.assertRaisesRegex(KeyError, "user.email"):
            render("{{user.email}}", {"user": {}})

    def test_non_string_template_raises_type_error(self):
        with self.assertRaisesRegex(TypeError, "template"):
            render(None, {})

    def test_non_mapping_context_raises_type_error(self):
        with self.assertRaisesRegex(TypeError, "context"):
            render("{{x}}", [("x", 1)])

    def test_template_without_placeholders_is_unchanged(self):
        self.assertEqual(render("plain {text}", {"x": 1}), "plain {text}")

    def test_numeric_values_are_stringified(self):
        self.assertEqual(render("{{count}}", {"count": 42}), "42")

    def test_none_value_is_stringified(self):
        self.assertEqual(render("{{value}}", {"value": None}), "None")

    def test_html_escape_disabled_by_default(self):
        result = render("{{value}}", {"value": "<b>&</b>"})
        self.assertEqual(result, "<b>&</b>")

    def test_html_escape_escapes_value(self):
        result = render("{{value}}", {"value": '<b>"x" & y</b>'}, html_escape=True)
        self.assertEqual(result, "&lt;b&gt;&quot;x&quot; &amp; y&lt;/b&gt;")

    def test_html_escape_does_not_escape_template_markup(self):
        result = render("<p>{{value}}</p>", {"value": "a < b"}, html_escape=True)
        self.assertEqual(result, "<p>a &lt; b</p>")

    def test_html_escape_still_reports_missing_variable(self):
        with self.assertRaises(KeyError):
            render("{{missing}}", {}, html_escape=True)


class QuietHoursTests(unittest.TestCase):
    def test_parses_hh_mm_strings(self):
        quiet = QuietHours("22:30", "06:45")
        self.assertEqual(quiet.start, time(22, 30))
        self.assertEqual(quiet.end, time(6, 45))

    def test_parses_hh_mm_ss_strings(self):
        quiet = QuietHours("22:30:15", "06:45:20")
        self.assertEqual(quiet.start, time(22, 30, 15))
        self.assertEqual(quiet.end, time(6, 45, 20))

    def test_accepts_time_objects(self):
        quiet = QuietHours(time(22), time(7))
        self.assertEqual(quiet.start, time(22))
        self.assertEqual(quiet.end, time(7))

    def test_rejects_bad_string_format(self):
        with self.assertRaisesRegex(ValueError, "expected HH:MM"):
            QuietHours("22", "07:00")

    def test_rejects_out_of_range_time(self):
        with self.assertRaisesRegex(ValueError, "invalid quiet hours start"):
            QuietHours("25:00", "07:00")

    def test_rejects_non_time_start(self):
        with self.assertRaisesRegex(TypeError, "quiet hours start"):
            QuietHours(3, "07:00")

    def test_rejects_non_tzinfo_timezone(self):
        with self.assertRaisesRegex(TypeError, "tzinfo"):
            QuietHours("22:00", "07:00", timezone="UTC")

    def test_same_day_window_inside(self):
        quiet = QuietHours("09:00", "17:00")
        self.assertTrue(quiet.contains(datetime(2025, 1, 1, 12, tzinfo=timezone.utc)))

    def test_same_day_window_start_is_inclusive(self):
        quiet = QuietHours("09:00", "17:00")
        self.assertTrue(quiet.contains(datetime(2025, 1, 1, 9, tzinfo=timezone.utc)))

    def test_same_day_window_end_is_exclusive(self):
        quiet = QuietHours("09:00", "17:00")
        self.assertFalse(quiet.contains(datetime(2025, 1, 1, 17, tzinfo=timezone.utc)))

    def test_same_day_window_outside(self):
        quiet = QuietHours("09:00", "17:00")
        self.assertFalse(quiet.contains(datetime(2025, 1, 1, 8, tzinfo=timezone.utc)))

    def test_overnight_window_after_start(self):
        quiet = QuietHours("22:00", "07:00")
        self.assertTrue(quiet.contains(datetime(2025, 1, 1, 23, tzinfo=timezone.utc)))

    def test_overnight_window_before_end(self):
        quiet = QuietHours("22:00", "07:00")
        self.assertTrue(quiet.contains(datetime(2025, 1, 1, 6, 59, tzinfo=timezone.utc)))

    def test_overnight_window_during_day_is_outside(self):
        quiet = QuietHours("22:00", "07:00")
        self.assertFalse(quiet.contains(datetime(2025, 1, 1, 12, tzinfo=timezone.utc)))

    def test_overnight_end_is_exclusive(self):
        quiet = QuietHours("22:00", "07:00")
        self.assertFalse(quiet.contains(datetime(2025, 1, 1, 7, tzinfo=timezone.utc)))

    def test_equal_start_and_end_is_never_quiet(self):
        quiet = QuietHours("12:00", "12:00")
        self.assertFalse(quiet.contains(datetime(2025, 1, 1, 12, tzinfo=timezone.utc)))

    def test_uses_configured_timezone(self):
        quiet = QuietHours("22:00", "07:00", timezone(timedelta(hours=8)))
        instant = datetime(2025, 1, 1, 15, tzinfo=timezone.utc)
        self.assertTrue(quiet.contains(instant))

    def test_is_quiet_alias(self):
        quiet = QuietHours("22:00", "07:00")
        self.assertTrue(quiet.is_quiet(datetime(2025, 1, 1, 23, tzinfo=timezone.utc)))

    def test_contains_rejects_non_datetime(self):
        with self.assertRaisesRegex(TypeError, "datetime"):
            QuietHours("22:00", "07:00").contains("now")


class NotificationServiceRegistrationTests(unittest.TestCase):
    def test_initializes_from_iterable(self):
        email = InMemoryChannel("email")
        service = NotificationService([email])
        self.assertIs(service.channels["email"], email)

    def test_initializes_from_mapping(self):
        channel = InMemoryChannel("internal")
        service = NotificationService({"alias": channel})
        self.assertIs(service.channels["alias"], channel)

    def test_register_channel_returns_service(self):
        service = NotificationService()
        channel = InMemoryChannel("email")
        self.assertIs(service.register_channel(channel), service)
        self.assertIs(service.get_channel("email"), channel)

    def test_register_channel_explicit_name(self):
        service = NotificationService()
        service.register_channel(InMemoryChannel("original"), name="override")
        self.assertIn("override", service.channels)
        self.assertNotIn("original", service.channels)

    def test_duplicate_channel_registration_raises(self):
        service = NotificationService()
        service.register_channel(InMemoryChannel("email"))
        with self.assertRaisesRegex(ValueError, "already registered"):
            service.register_channel(InMemoryChannel("email"))

    def test_replace_channel(self):
        service = NotificationService()
        first = InMemoryChannel("email")
        second = InMemoryChannel("email")
        service.register_channel(first)
        service.register_channel(second, replace=True)
        self.assertIs(service.get_channel("email"), second)

    def test_register_channels_variadic(self):
        service = NotificationService()
        service.register_channels(InMemoryChannel("a"), InMemoryChannel("b"))
        self.assertEqual(set(service.channels), {"a", "b"})

    def test_add_channel_alias(self):
        service = NotificationService()
        service.add_channel(InMemoryChannel("a"))
        self.assertIn("a", service.channels)

    def test_rejects_channel_without_callable_send(self):
        service = NotificationService()
        with self.assertRaisesRegex(TypeError, "send"):
            service.register_channel(object())

    def test_rejects_empty_channel_name(self):
        service = NotificationService()
        with self.assertRaisesRegex(ValueError, "channel name"):
            service.register_channel(InMemoryChannel("ok"), name=" ")

    def test_channels_view_is_read_only(self):
        service = NotificationService([InMemoryChannel("a")])
        with self.assertRaises(TypeError):
            service.channels["b"] = InMemoryChannel("b")

    def test_unregister_channel(self):
        service = NotificationService([InMemoryChannel("a")])
        removed = service.unregister_channel("a")
        self.assertEqual(removed.name, "a")
        self.assertNotIn("a", service.channels)

    def test_unregister_missing_returns_none(self):
        self.assertIsNone(NotificationService().unregister_channel("missing"))

    def test_get_missing_channel_raises_key_error(self):
        with self.assertRaises(KeyError):
            NotificationService().get_channel("missing")


class PreferenceTests(unittest.TestCase):
    def test_set_preferences_deduplicates_order(self):
        service = NotificationService()
        service.set_preferences("u", ["email", "sms", "email"])
        self.assertEqual(service.get_preferences("u"), ["email", "sms"])

    def test_set_preferences_accepts_single_string(self):
        service = NotificationService()
        service.set_preferences("u", "email")
        self.assertEqual(service.get_preferences("u"), ["email"])

    def test_set_preferences_rejects_empty_recipient(self):
        with self.assertRaisesRegex(ValueError, "recipient"):
            NotificationService().set_preferences("", ["email"])

    def test_set_preferences_rejects_empty_channel_entry(self):
        with self.assertRaisesRegex(ValueError, "non-empty"):
            NotificationService().set_preferences("u", ["email", ""])

    def test_preferences_property_returns_tuples(self):
        service = NotificationService(preferences={"u": ["email"]})
        self.assertEqual(service.preferences, {"u": ("email",)})

    def test_get_preferences_returns_copy(self):
        service = NotificationService(preferences={"u": ["email"]})
        result = service.get_preferences("u")
        result.append("sms")
        self.assertEqual(service.get_preferences("u"), ["email"])

    def test_default_channel_order_used_for_unknown_recipient(self):
        service = NotificationService(default_channel_order=["sms", "email"])
        self.assertEqual(service.get_preferences("new"), ["sms", "email"])

    def test_clear_single_preference(self):
        service = NotificationService(preferences={"u": ["email"], "v": ["sms"]})
        service.clear_preferences("u")
        self.assertEqual(service.preferences, {"v": ("sms",)})

    def test_clear_all_preferences(self):
        service = NotificationService(preferences={"u": ["email"], "v": ["sms"]})
        service.clear_preferences()
        self.assertEqual(service.preferences, {})

    def test_init_rejects_bad_preferences_mapping_value(self):
        with self.assertRaises(TypeError):
            NotificationService(preferences={"u": 123})


class RoutingAndDeliveryTests(unittest.TestCase):
    def test_routes_through_user_preference_order(self):
        first = InMemoryChannel("email")
        second = InMemoryChannel("sms")
        service = NotificationService([first, second], preferences={"u": ["sms", "email"]})
        result = service.send(Notification(recipient="u", body="x"))
        self.assertTrue(result.success)
        self.assertEqual(result.channel, "sms")
        self.assertEqual(len(first.sent), 0)
        self.assertEqual(len(second.sent), 1)

    def test_falls_back_after_failed_result(self):
        primary = FailingChannel("email")
        fallback = InMemoryChannel("sms")
        service = NotificationService(
            [primary, fallback],
            preferences={"u": ["email", "sms"]},
        )
        summary = service.send(Notification(recipient="u", body="x"))
        self.assertTrue(summary.success)
        self.assertEqual(summary.attempts, 2)
        self.assertEqual([item.channel for item in summary.results], ["email", "sms"])
        self.assertEqual(len(primary.calls), 1)
        self.assertEqual(len(fallback.sent), 1)

    def test_falls_back_after_channel_exception(self):
        primary = FailingChannel("email", raises=RuntimeError("boom"))
        fallback = InMemoryChannel("sms")
        service = NotificationService(
            [primary, fallback],
            preferences={"u": ["email", "sms"]},
        )
        summary = service.send(Notification(recipient="u", body="x"))
        self.assertTrue(summary.success)
        self.assertEqual(summary.results[0].error, "RuntimeError: boom")
        self.assertTrue(summary.results[0].retryable)

    def test_fallback_through_unregistered_channel(self):
        fallback = InMemoryChannel("sms")
        service = NotificationService(
            [fallback],
            preferences={"u": ["missing", "sms"]},
        )
        summary = service.send(Notification(recipient="u", body="x"))
        self.assertTrue(summary.success)
        self.assertIn("not registered", summary.results[0].error)
        self.assertEqual(len(fallback.sent), 1)

    def test_fallback_after_bad_channel_return_type(self):
        bad = BadReturnChannel("bad")
        fallback = InMemoryChannel("sms")
        service = NotificationService([bad, fallback], preferences={"u": ["bad", "sms"]})
        summary = service.send(Notification(recipient="u", body="x"))
        self.assertTrue(summary.success)
        self.assertIn("expected DeliveryResult", summary.results[0].error)

    def test_all_channels_failing_returns_summary(self):
        first = FailingChannel("email")
        second = FailingChannel("sms")
        service = NotificationService([first, second], preferences={"u": ["email", "sms"]})
        summary = service.send(Notification(recipient="u", body="x"))
        self.assertFalse(summary.success)
        self.assertFalse(summary.suppressed)
        self.assertEqual(summary.reason, "delivery_failed")
        self.assertEqual(summary.attempts, 2)
        self.assertEqual(summary.error, "down")

    def test_no_route_returns_no_channels_summary(self):
        service = NotificationService()
        summary = service.send(Notification(recipient="u", body="x"))
        self.assertFalse(summary.success)
        self.assertEqual(summary.reason, "no_channels")
        self.assertEqual(summary.attempts, 0)
        self.assertEqual(summary.error, "no channels available")

    def test_notification_channel_used_when_no_preference(self):
        memory = InMemoryChannel("email")
        service = NotificationService([memory])
        summary = service.send(Notification(channel="email", recipient="u", body="x"))
        self.assertTrue(summary.success)
        self.assertEqual(len(memory.sent), 1)

    def test_explicit_channels_override_preferences(self):
        email = InMemoryChannel("email")
        sms = InMemoryChannel("sms")
        service = NotificationService([email, sms], preferences={"u": ["email"]})
        summary = service.send(Notification(recipient="u", body="x"), channels=["sms"])
        self.assertTrue(summary.success)
        self.assertEqual(summary.channel, "sms")
        self.assertEqual(len(email.sent), 0)

    def test_duplicate_channel_names_are_attempted_once(self):
        memory = InMemoryChannel("email")
        service = NotificationService([memory])
        summary = service.send(
            Notification(recipient="u", body="x"),
            channels=["email", "email"],
        )
        self.assertEqual(summary.attempts, 1)

    def test_send_creates_notification_from_keyword_fields(self):
        memory = InMemoryChannel("email")
        service = NotificationService([memory])
        summary = service.send(
            channel="email",
            recipient="u",
            subject="S",
            body="B",
            priority="high",
            metadata={"k": 1},
        )
        self.assertTrue(summary.success)
        sent = memory.sent[0]
        self.assertEqual(sent.recipient, "u")
        self.assertEqual(sent.subject, "S")
        self.assertEqual(sent.body, "B")
        self.assertIs(sent.priority, Priority.HIGH)
        self.assertEqual(sent.metadata, {"k": 1})

    def test_send_overrides_existing_notification_fields(self):
        memory = InMemoryChannel("email")
        service = NotificationService([memory])
        original = Notification(
            channel="email",
            recipient="old",
            subject="Old",
            body="Old body",
        )
        summary = service.send(
            original,
            recipient="new",
            subject="New",
            body="New body",
            metadata={"replaced": True},
        )
        sent = memory.sent[0]
        self.assertEqual(summary.notification.recipient, "new")
        self.assertEqual(sent.subject, "New")
        self.assertEqual(sent.body, "New body")
        self.assertEqual(sent.metadata, {"replaced": True})

    def test_send_with_subject_and_body_templates(self):
        memory = InMemoryChannel("email")
        service = NotificationService([memory])
        service.send(
            Notification(channel="email", recipient="u"),
            subject_template="Run {{run.id}}",
            body_template="{{run.status}} for {{run.id}}",
            context={"run": {"id": "r1", "status": "failed"}},
        )
        self.assertEqual(memory.sent[0].subject, "Run r1")
        self.assertEqual(memory.sent[0].body, "failed for r1")

    def test_send_renders_existing_subject_and_body_with_context(self):
        memory = InMemoryChannel("email")
        service = NotificationService([memory])
        service.send(
            Notification(
                channel="email",
                recipient="u",
                subject="Hi {{name}}",
                body="{{message}}",
            ),
            context={"name": "Ada", "message": "Done"},
        )
        self.assertEqual(memory.sent[0].subject, "Hi Ada")
        self.assertEqual(memory.sent[0].body, "Done")

    def test_send_template_html_escape(self):
        memory = InMemoryChannel("email")
        service = NotificationService([memory])
        service.send(
            Notification(channel="email", recipient="u"),
            body_template="{{value}}",
            context={"value": "<script>"},
            html_escape=True,
        )
        self.assertEqual(memory.sent[0].body, "&lt;script&gt;")

    def test_missing_template_variable_raises_before_delivery(self):
        memory = InMemoryChannel("email")
        service = NotificationService([memory])
        with self.assertRaises(KeyError):
            service.send(
                Notification(channel="email", recipient="u"),
                body_template="{{missing}}",
                context={},
            )
        self.assertEqual(memory.sent, [])

    def test_service_render_delegates(self):
        service = NotificationService()
        self.assertEqual(service.render("Hi {{name}}", {"name": "Ada"}), "Hi Ada")

    def test_summary_delivered_and_final_properties(self):
        memory = InMemoryChannel("email")
        service = NotificationService([memory])
        summary = service.send(Notification(recipient="u", body="x"), channels=["email"])
        self.assertTrue(summary.delivered)
        self.assertIs(summary.final, summary.results[-1])
        self.assertIsNone(summary.error)

    def test_summary_to_dict_serializes_results(self):
        memory = InMemoryChannel("email")
        service = NotificationService([memory])
        summary = service.send(Notification(recipient="u", body="x"), channels=["email"])
        payload = summary.to_dict()
        self.assertEqual(payload["notification_id"], summary.notification.id)
        self.assertTrue(payload["success"])
        self.assertEqual(payload["attempts"], 1)
        self.assertEqual(payload["results"][0]["channel"], "email")
        self.assertIn("T", payload["results"][0]["delivered_at"])


class QuietHoursServiceTests(unittest.TestCase):
    def setUp(self):
        self.clock = FixedClock(datetime(2025, 1, 1, 23, tzinfo=timezone.utc))
        self.memory = InMemoryChannel("email")

    def service(self, **kwargs):
        kwargs.setdefault("quiet_hours", QuietHours("22:00", "07:00"))
        return NotificationService([self.memory], clock=self.clock, **kwargs)

    def test_quiet_hours_suppresses_normal_notification(self):
        summary = self.service().send(Notification(recipient="u", body="x", channel="email"))
        self.assertFalse(summary.success)
        self.assertTrue(summary.suppressed)
        self.assertEqual(summary.reason, "quiet_hours")
        self.assertEqual(self.memory.sent, [])

    def test_quiet_hours_start_boundary_is_suppressed(self):
        self.clock.value = datetime(2025, 1, 1, 22, tzinfo=timezone.utc)
        summary = self.service().send(Notification(recipient="u", body="x", channel="email"))
        self.assertTrue(summary.suppressed)

    def test_quiet_hours_end_boundary_delivers(self):
        self.clock.value = datetime(2025, 1, 2, 7, tzinfo=timezone.utc)
        summary = self.service().send(Notification(recipient="u", body="x", channel="email"))
        self.assertTrue(summary.success)

    def test_high_priority_bypasses_quiet_hours(self):
        summary = self.service().send(
            Notification(recipient="u", body="x", channel="email", priority=Priority.HIGH)
        )
        self.assertTrue(summary.success)
        self.assertEqual(len(self.memory.sent), 1)

    def test_urgent_priority_bypasses_quiet_hours(self):
        summary = self.service().send(
            Notification(recipient="u", body="x", channel="email", priority="urgent")
        )
        self.assertTrue(summary.success)

    def test_low_priority_does_not_bypass_quiet_hours(self):
        summary = self.service().send(
            Notification(recipient="u", body="x", channel="email", priority="low")
        )
        self.assertTrue(summary.suppressed)

    def test_custom_bypass_priorities(self):
        service = self.service(bypass_priorities=[Priority.URGENT])
        high = service.send(
            Notification(recipient="u", body="x", channel="email", priority="high")
        )
        urgent = service.send(
            Notification(recipient="u", body="x", channel="email", priority="urgent")
        )
        self.assertTrue(high.suppressed)
        self.assertTrue(urgent.success)

    def test_force_ignores_quiet_hours(self):
        summary = self.service().send(
            Notification(recipient="u", body="x", channel="email"),
            force=True,
        )
        self.assertTrue(summary.success)

    def test_recipient_override_can_customize_quiet_hours(self):
        service = self.service()
        service.set_quiet_hours(QuietHours("23:00", "01:00"), recipient="u")
        summary = service.send(Notification(recipient="u", body="x", channel="email"))
        self.assertTrue(summary.suppressed)

    def test_recipient_none_override_disables_global_quiet_hours(self):
        service = self.service()
        service.set_quiet_hours(None, recipient="u")
        summary = service.send(Notification(recipient="u", body="x", channel="email"))
        self.assertTrue(summary.success)

    def test_clear_recipient_quiet_hours_restores_global(self):
        service = self.service()
        service.set_quiet_hours(None, recipient="u")
        service.clear_quiet_hours("u")
        self.assertTrue(service.send(Notification(recipient="u", body="x", channel="email")).suppressed)

    def test_clear_global_quiet_hours(self):
        service = self.service()
        service.clear_quiet_hours()
        self.assertIsNone(service.quiet_hours)
        self.assertTrue(service.send(Notification(recipient="u", body="x", channel="email")).success)

    def test_set_quiet_hours_rejects_wrong_type(self):
        with self.assertRaisesRegex(TypeError, "QuietHours"):
            self.service().set_quiet_hours((22, 7))

    def test_notification_without_suppression_still_uses_timezone_clock(self):
        quiet = QuietHours("22:00", "07:00", timezone(timedelta(hours=8)))
        service = self.service(quiet_hours=quiet)
        self.clock.value = datetime(2025, 1, 1, 15, tzinfo=timezone.utc)
        self.assertTrue(service.send(Notification(recipient="u", body="x", channel="email")).suppressed)

    def test_naive_clock_is_treated_as_utc(self):
        self.clock.value = datetime(2025, 1, 1, 23)
        summary = self.service().send(Notification(recipient="u", body="x", channel="email"))
        self.assertTrue(summary.suppressed)

    def test_non_datetime_clock_raises_type_error(self):
        service = NotificationService([self.memory], clock=lambda: "now")
        with self.assertRaisesRegex(TypeError, "clock"):
            service.send(Notification(recipient="u", body="x", channel="email"))


class DeduplicationTests(unittest.TestCase):
    def setUp(self):
        self.clock = FixedClock(datetime(2025, 1, 1, 12, tzinfo=timezone.utc))
        self.memory = InMemoryChannel("email")
        self.service = NotificationService([self.memory], clock=self.clock, dedupe_window=300)

    def test_same_key_within_window_is_suppressed(self):
        first = self.service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        second = self.service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        self.assertTrue(first.success)
        self.assertTrue(second.suppressed)
        self.assertEqual(second.reason, "dedupe")
        self.assertEqual(len(self.memory.sent), 1)

    def test_same_key_after_window_delivers_again(self):
        self.service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        self.clock.advance(seconds=301)
        second = self.service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        self.assertTrue(second.success)
        self.assertEqual(len(self.memory.sent), 2)

    def test_exact_window_boundary_is_expired(self):
        self.service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        self.clock.advance(seconds=300)
        second = self.service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        self.assertTrue(second.success)

    def test_distinct_keys_deliver_independently(self):
        self.service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="a")
        second = self.service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="b")
        self.assertTrue(second.success)
        self.assertEqual(len(self.memory.sent), 2)

    def test_dedupe_key_from_metadata(self):
        notification = Notification(recipient="u", body="x", channel="email", metadata={"dedupe_key": "k"})
        self.assertTrue(self.service.send(notification).success)
        self.assertTrue(self.service.send(notification).suppressed)

    def test_dedupe_window_override_zero_disables(self):
        self.service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k", dedupe_window=0)
        second = self.service.send(
            Notification(recipient="u", body="x", channel="email"),
            dedupe_key="k",
            dedupe_window=0,
        )
        self.assertTrue(second.success)

    def test_dedupe_window_override_per_send(self):
        self.service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        self.clock.advance(seconds=60)
        second = self.service.send(
            Notification(recipient="u", body="x", channel="email"),
            dedupe_key="k",
            dedupe_window=30,
        )
        self.assertTrue(second.success)

    def test_none_window_disables_deduplication(self):
        service = NotificationService([self.memory], clock=self.clock, dedupe_window=None)
        service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        second = service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        self.assertTrue(second.success)

    def test_clear_dedupe_allows_resend(self):
        self.service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        self.service.clear_dedupe()
        second = self.service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        self.assertTrue(second.success)

    def test_failed_delivery_still_reserves_dedupe_key_within_window(self):
        failing = FailingChannel("email")
        service = NotificationService([failing], clock=self.clock, dedupe_window=300)
        first = service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        second = service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        self.assertFalse(first.success)
        self.assertTrue(second.suppressed)
        self.assertEqual(len(failing.calls), 1)

    def test_quiet_hours_suppression_does_not_mark_dedupe_key(self):
        service = NotificationService(
            [self.memory],
            clock=self.clock,
            quiet_hours=QuietHours("12:00", "13:00"),
            dedupe_window=300,
        )
        quiet = service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        self.clock.advance(minutes=61)
        delivered = service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key="k")
        self.assertTrue(quiet.suppressed)
        self.assertTrue(delivered.success)

    def test_negative_window_raises_value_error(self):
        with self.assertRaisesRegex(ValueError, "negative"):
            NotificationService(dedupe_window=-1)

    def test_invalid_window_type_raises_type_error(self):
        with self.assertRaisesRegex(TypeError, "dedupe_window"):
            NotificationService(dedupe_window="300")

    def test_non_string_key_raises_type_error(self):
        with self.assertRaisesRegex(TypeError, "dedupe_key"):
            self.service.send(Notification(recipient="u", body="x", channel="email"), dedupe_key=42)

    def test_dedupe_window_property(self):
        self.assertEqual(self.service.dedupe_window, timedelta(seconds=300))


if __name__ == "__main__":
    unittest.main()
