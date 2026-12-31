import unittest

from flowforge.config import (
    AppSettings,
    DEV_PROFILE,
    PROD_PROFILE,
    PROFILES,
    PROFILE_PRESETS,
    TEST_PROFILE,
    apply_profile,
    prod_warnings,
)


class ProfilePresetTests(unittest.TestCase):
    def test_profiles_mapping_has_three_profiles(self):
        self.assertEqual(set(PROFILES), {"dev", "test", "prod"})

    def test_profile_presets_alias(self):
        self.assertIs(PROFILE_PRESETS, PROFILES)

    def test_dev_profile_values(self):
        self.assertEqual(DEV_PROFILE["profile"], "dev")
        self.assertEqual(DEV_PROFILE["log_level"], "DEBUG")
        self.assertEqual(DEV_PROFILE["workers"], 1)

    def test_test_profile_values(self):
        self.assertEqual(TEST_PROFILE["profile"], "test")
        self.assertEqual(TEST_PROFILE["database_url"], "sqlite:///:memory:")
        self.assertEqual(TEST_PROFILE["redis_url"], "")

    def test_prod_profile_values(self):
        self.assertEqual(PROD_PROFILE["profile"], "prod")
        self.assertEqual(PROD_PROFILE["host"], "0.0.0.0")
        self.assertEqual(PROD_PROFILE["workers"], 4)

    def test_all_presets_include_required_keys(self):
        required = set(AppSettings.__dataclass_fields__)
        for preset in PROFILES.values():
            self.assertTrue(required.issubset(preset))

    def test_all_presets_validate_after_secret_override(self):
        for name in ("dev", "test"):
            settings = AppSettings.from_dict(apply_profile({}, name))
            self.assertEqual(settings.validate(), (), name)
        prod = AppSettings.from_dict(apply_profile({"secret_key": "x" * 32}, "prod"))
        self.assertEqual(prod.validate(), ())


class ApplyProfileTests(unittest.TestCase):
    def test_apply_dev_profile(self):
        merged = apply_profile({}, "dev")
        self.assertEqual(merged, DEV_PROFILE)

    def test_apply_test_profile(self):
        merged = apply_profile({}, "test")
        self.assertEqual(merged, TEST_PROFILE)

    def test_apply_prod_profile(self):
        merged = apply_profile({}, "prod")
        self.assertEqual(merged, PROD_PROFILE)

    def test_apply_development_alias(self):
        self.assertEqual(apply_profile({}, "development")["profile"], "dev")

    def test_apply_testing_alias(self):
        self.assertEqual(apply_profile({}, "testing")["profile"], "test")

    def test_apply_production_alias(self):
        self.assertEqual(apply_profile({}, "production")["profile"], "prod")

    def test_profile_lookup_is_case_insensitive(self):
        self.assertEqual(apply_profile({}, " PROD ")["profile"], "prod")

    def test_explicit_value_overrides_preset(self):
        merged = apply_profile({"port": 9999}, "dev")
        self.assertEqual(merged["port"], 9999)

    def test_explicit_host_overrides_prod(self):
        merged = apply_profile({"host": "127.0.0.1"}, "prod")
        self.assertEqual(merged["host"], "127.0.0.1")

    def test_explicit_workers_overrides_preset(self):
        self.assertEqual(apply_profile({"workers": 8}, "prod")["workers"], 8)

    def test_explicit_log_level_overrides_preset(self):
        self.assertEqual(apply_profile({"log_level": "INFO"}, "dev")["log_level"], "INFO")

    def test_explicit_feature_flags_replace_preset_flags(self):
        merged = apply_profile({"feature_flags": {"beta": True}}, "prod")
        self.assertEqual(merged["feature_flags"], {"beta": True})

    def test_none_settings_uses_preset(self):
        self.assertEqual(apply_profile(None, "dev"), DEV_PROFILE)

    def test_none_explicit_value_is_preserved(self):
        merged = apply_profile({"secret_key": None}, "dev")
        self.assertIsNone(merged["secret_key"])

    def test_unknown_explicit_key_is_preserved_for_forward_compatibility(self):
        merged = apply_profile({"custom": 1}, "dev")
        self.assertEqual(merged["custom"], 1)

    def test_result_is_a_new_dict(self):
        merged = apply_profile({}, "dev")
        self.assertIsNot(merged, DEV_PROFILE)

    def test_preset_is_not_mutated(self):
        merged = apply_profile({"port": 9999}, "dev")
        merged["feature_flags"]["x"] = True  # type: ignore[index]
        self.assertEqual(DEV_PROFILE["port"], 8000)
        self.assertEqual(DEV_PROFILE["feature_flags"], {})

    def test_explicit_feature_flags_are_deep_copied(self):
        explicit_flags = {"nested": {"x": 1}}
        merged = apply_profile({"feature_flags": explicit_flags}, "dev")
        merged["feature_flags"]["nested"]["x"] = 2  # type: ignore[index]
        self.assertEqual(explicit_flags["nested"]["x"], 1)

    def test_profile_is_always_normalized_from_argument(self):
        merged = apply_profile({"profile": "prod"}, "test")
        self.assertEqual(merged["profile"], "test")

    def test_unknown_profile_raises(self):
        with self.assertRaisesRegex(ValueError, "unknown profile"):
            apply_profile({}, "staging")

    def test_empty_profile_raises(self):
        with self.assertRaisesRegex(ValueError, "unknown profile"):
            apply_profile({}, "")

    def test_non_string_profile_raises(self):
        with self.assertRaises(ValueError):
            apply_profile({}, 123)  # type: ignore[arg-type]

    def test_non_mapping_settings_raises(self):
        with self.assertRaises(TypeError):
            apply_profile([], "dev")  # type: ignore[arg-type]


class ProdWarningTests(unittest.TestCase):
    def test_hardened_prod_settings_have_no_warnings(self):
        settings = AppSettings(
            profile="prod",
            workers=4,
            log_level="INFO",
            secret_key="s" * 32,
            database_url="postgresql://u:p@db/app?sslmode=require",
            redis_url="rediss://cache:6379/0",
        )
        self.assertEqual(prod_warnings(settings), ())

    def test_weak_secret_warning(self):
        warnings = prod_warnings(AppSettings(workers=4, secret_key="short"))
        self.assertTrue(any("secret_key" in warning for warning in warnings))

    def test_missing_secret_warning_on_mapping(self):
        warnings = prod_warnings({"workers": 4, "database_url": "sqlite:///db"})
        self.assertTrue(any("secret_key" in warning for warning in warnings))

    def test_debug_warning(self):
        warnings = prod_warnings({"log_level": "debug", "secret_key": "s" * 32, "workers": 4})
        self.assertTrue(any("DEBUG" in warning for warning in warnings))

    def test_non_debug_log_level_has_no_debug_warning(self):
        warnings = prod_warnings({"log_level": "INFO", "secret_key": "s" * 32, "workers": 4})
        self.assertFalse(any("DEBUG" in warning for warning in warnings))

    def test_workers_one_warning(self):
        warnings = prod_warnings({"workers": 1, "secret_key": "s" * 32})
        self.assertTrue(any("workers=1" in warning for warning in warnings))

    def test_workers_more_than_one_has_no_worker_warning(self):
        warnings = prod_warnings({"workers": 2, "secret_key": "s" * 32})
        self.assertFalse(any("workers" in warning for warning in warnings))

    def test_insecure_postgres_warning(self):
        settings = AppSettings(
            secret_key="s" * 32,
            workers=4,
            database_url="postgresql://u:p@db/app",
        )
        warnings = prod_warnings(settings)
        self.assertTrue(any("SSL/TLS" in warning and "database" in warning for warning in warnings))

    def test_postgres_disable_ssl_warning(self):
        settings = AppSettings(
            secret_key="s" * 32,
            workers=4,
            database_url="postgresql://db/app?sslmode=disable",
        )
        self.assertTrue(any("SSL/TLS" in warning for warning in prod_warnings(settings)))

    def test_postgres_verify_full_is_secure(self):
        settings = AppSettings(
            secret_key="s" * 32,
            workers=4,
            database_url="postgresql://db/app?sslmode=verify-full",
        )
        self.assertFalse(any("database" in warning for warning in prod_warnings(settings)))

    def test_postgres_ssl_true_parameter_is_secure(self):
        settings = AppSettings(
            secret_key="s" * 32,
            workers=4,
            database_url="postgresql://db/app?ssl=true",
        )
        self.assertFalse(any("database" in warning for warning in prod_warnings(settings)))

    def test_mysql_ssl_mode_is_secure(self):
        settings = AppSettings(
            secret_key="s" * 32,
            workers=4,
            database_url="mysql://db/app?ssl-mode=REQUIRED",
        )
        self.assertFalse(any("database" in warning for warning in prod_warnings(settings)))

    def test_sqlite_does_not_trigger_ssl_warning(self):
        settings = AppSettings(
            secret_key="s" * 32,
            workers=4,
            database_url="sqlite:///flowforge.db",
        )
        self.assertFalse(any("SSL/TLS" in warning for warning in prod_warnings(settings)))

    def test_redis_without_tls_warning(self):
        settings = AppSettings(
            secret_key="s" * 32,
            workers=4,
            database_url="sqlite:///flowforge.db",
            redis_url="redis://cache:6379/0",
        )
        warnings = prod_warnings(settings)
        self.assertTrue(any("Redis" in warning for warning in warnings))

    def test_redis_tls_does_not_warn(self):
        settings = AppSettings(
            secret_key="s" * 32,
            workers=4,
            database_url="sqlite:///flowforge.db",
            redis_url="rediss://cache:6379/0",
        )
        self.assertFalse(any("Redis" in warning for warning in prod_warnings(settings)))

    def test_redis_ssl_query_enables_tls(self):
        settings = AppSettings(
            secret_key="s" * 32,
            workers=4,
            database_url="sqlite:///flowforge.db",
            redis_url="redis://cache:6379/0?ssl=true",
        )
        self.assertFalse(any("Redis" in warning for warning in prod_warnings(settings)))

    def test_empty_redis_does_not_warn(self):
        settings = AppSettings(
            secret_key="s" * 32,
            workers=4,
            database_url="sqlite:///flowforge.db",
            redis_url="",
        )
        self.assertFalse(any("Redis" in warning for warning in prod_warnings(settings)))

    def test_database_and_redis_ssl_warning_is_combined(self):
        settings = AppSettings(
            secret_key="s" * 32,
            workers=4,
            database_url="postgresql://db/app",
            redis_url="redis://cache:6379/0",
        )
        ssl_warnings = [warning for warning in prod_warnings(settings) if "SSL/TLS" in warning]
        self.assertEqual(len(ssl_warnings), 1)
        self.assertIn("database", ssl_warnings[0])
        self.assertIn("Redis", ssl_warnings[0])

    def test_mapping_and_dataclass_return_same_warning_types(self):
        mapping = {
            "log_level": "DEBUG",
            "secret_key": "short",
            "workers": 1,
            "database_url": "postgresql://db/app",
            "redis_url": "redis://cache:6379/0",
        }
        settings = AppSettings.from_dict(mapping)
        self.assertEqual(prod_warnings(mapping), prod_warnings(settings))

    def test_warnings_are_tuple_of_strings(self):
        warnings = prod_warnings(AppSettings(secret_key="short"))
        self.assertIsInstance(warnings, tuple)
        self.assertTrue(all(isinstance(warning, str) for warning in warnings))

    def test_empty_mapping_uses_safe_defaults_without_crashing(self):
        warnings = prod_warnings({})
        self.assertTrue(any("secret_key" in warning for warning in warnings))
        self.assertTrue(any("workers=1" in warning for warning in warnings))


if __name__ == "__main__":
    unittest.main()
