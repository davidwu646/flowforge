"""Standard-library tests for privacy PII detection and redaction."""

from __future__ import annotations

import hashlib
import unittest

from flowforge.privacy import (
    CYCLE_PLACEHOLDER,
    MAX_DEPTH_PLACEHOLDER,
    REDACTED_VALUE,
    Finding,
    PIICategory,
    PrivacyValidationError,
    RedactionStrategy,
    chinese_id_checksum,
    luhn_valid,
    mask_value,
    redact_mapping,
    redact_text,
    scan_text,
    validate_chinese_id,
    validate_iban,
    validate_ipv4,
    validate_ipv6,
    validate_us_ssn,
)

FAKE_EMAIL = "fake.user@example.com"
FAKE_PHONE = "+1 202-555-0100"
FAKE_CARD = "4111 1111 1111 1111"


def categories(text: str) -> list[PIICategory]:
    return [finding.category for finding in scan_text(text)]


def make_cn_id(prefix: str) -> str:
    return prefix + chinese_id_checksum(prefix)


class EmailDetectorTests(unittest.TestCase):
    def test_email_detects_simple_address(self) -> None:
        self.assertEqual(categories(FAKE_EMAIL), [PIICategory.EMAIL])

    def test_email_detects_subdomain_and_plus_tag(self) -> None:
        self.assertEqual(categories("bob+tag@sub.example.net"), [PIICategory.EMAIL])

    def test_email_detects_uppercase_domain(self) -> None:
        self.assertEqual(categories("alice@EXAMPLE.COM"), [PIICategory.EMAIL])

    def test_email_rejects_missing_at_sign(self) -> None:
        self.assertEqual(categories("fake.user.example.com"), [])

    def test_email_rejects_missing_tld(self) -> None:
        self.assertEqual(categories("user@example"), [])

    def test_email_rejects_single_letter_tld(self) -> None:
        self.assertEqual(categories("user@example.c"), [])

    def test_email_rejects_consecutive_local_dots(self) -> None:
        self.assertEqual(categories("user..name@example.com"), [])

    def test_email_rejects_leading_hyphen_domain_label(self) -> None:
        self.assertEqual(categories("user@-example.com"), [])

    def test_email_rejects_trailing_hyphen_domain_label(self) -> None:
        self.assertEqual(categories("user@example-.com"), [])

    def test_email_allows_sentence_punctuation_after_address(self) -> None:
        findings = scan_text("Contact fake.user@example.com.")
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0].category, PIICategory.EMAIL)


class PhoneDetectorTests(unittest.TestCase):
    def test_phone_detects_e164_us_number(self) -> None:
        self.assertEqual(categories(FAKE_PHONE), [PIICategory.PHONE])

    def test_phone_detects_e164_uk_number(self) -> None:
        self.assertEqual(categories("+44 20 7946 0958"), [PIICategory.PHONE])

    def test_phone_detects_local_dashed_number(self) -> None:
        self.assertEqual(categories("415-555-0100"), [PIICategory.PHONE])

    def test_phone_detects_parenthesized_number(self) -> None:
        self.assertEqual(categories("(202) 555-0100"), [PIICategory.PHONE])

    def test_phone_detects_dotted_number(self) -> None:
        self.assertEqual(categories("202.555.0100"), [PIICategory.PHONE])

    def test_phone_detects_four_group_national_number(self) -> None:
        self.assertEqual(categories("020 7946 0958"), [PIICategory.PHONE])

    def test_phone_rejects_too_short(self) -> None:
        self.assertEqual(categories("12345"), [])

    def test_phone_rejects_too_many_digits(self) -> None:
        self.assertEqual(categories("+1234567890123456"), [])

    def test_phone_rejects_zero_country_prefix(self) -> None:
        self.assertEqual(categories("+0 202 555 0100"), [])

    def test_phone_does_not_consume_ssn(self) -> None:
        self.assertEqual(categories("123-45-6789"), [PIICategory.US_SSN])

    def test_phone_does_not_consume_ipv4(self) -> None:
        self.assertEqual(categories("192.168.100.100"), [PIICategory.IPV4])

    def test_phone_does_not_consume_iso_date(self) -> None:
        self.assertEqual(categories("2024-12-31"), [])


class CreditCardDetectorTests(unittest.TestCase):
    def test_credit_card_detects_visa_test_number(self) -> None:
        self.assertEqual(categories(FAKE_CARD), [PIICategory.CREDIT_CARD])

    def test_credit_card_detects_mastercard_test_number(self) -> None:
        self.assertEqual(categories("5555 5555 5555 4444"), [PIICategory.CREDIT_CARD])

    def test_credit_card_detects_amex_test_number(self) -> None:
        self.assertEqual(categories("378282246310005"), [PIICategory.CREDIT_CARD])

    def test_credit_card_detects_contiguous_number(self) -> None:
        self.assertEqual(categories("4111111111111111"), [PIICategory.CREDIT_CARD])

    def test_credit_card_detects_hyphenated_number(self) -> None:
        self.assertEqual(categories("4111-1111-1111-1111"), [PIICategory.CREDIT_CARD])

    def test_credit_card_rejects_invalid_luhn(self) -> None:
        self.assertEqual(categories("4111 1111 1111 1112"), [])

    def test_credit_card_rejects_too_short_number(self) -> None:
        self.assertEqual(categories("411111111111"), [])

    def test_luhn_helper_accepts_and_rejects(self) -> None:
        self.assertTrue(luhn_valid("4111-1111-1111-1111"))
        self.assertFalse(luhn_valid("4111-1111-1111-1112"))
        self.assertFalse(luhn_valid("not-digits"))


class IbanDetectorTests(unittest.TestCase):
    def test_iban_detects_gb_example(self) -> None:
        self.assertEqual(categories("GB82WEST12345698765432"), [PIICategory.IBAN])

    def test_iban_detects_de_example(self) -> None:
        self.assertEqual(categories("DE89370400440532013000"), [PIICategory.IBAN])

    def test_iban_detects_lowercase_example(self) -> None:
        self.assertEqual(categories("gb82west12345698765432"), [PIICategory.IBAN])

    def test_iban_rejects_invalid_mod97(self) -> None:
        self.assertEqual(categories("GB82WEST12345698765433"), [])

    def test_iban_rejects_too_short_value(self) -> None:
        self.assertEqual(categories("GB82WEST1234"), [])

    def test_validate_iban_direct(self) -> None:
        self.assertTrue(validate_iban("FR1420041010050500013M02606"))
        self.assertTrue(validate_iban("NL91ABNA0417164300"))
        self.assertFalse(validate_iban("AB12"))
        self.assertFalse(validate_iban("GB82WEST12345698765433"))


class IpDetectorTests(unittest.TestCase):
    def test_ipv4_detects_documentation_range(self) -> None:
        self.assertEqual(categories("192.0.2.1"), [PIICategory.IPV4])

    def test_ipv4_detects_private_range(self) -> None:
        self.assertEqual(categories("10.0.0.1"), [PIICategory.IPV4])

    def test_ipv4_detects_loopback(self) -> None:
        self.assertEqual(categories("127.0.0.1"), [PIICategory.IPV4])

    def test_ipv4_rejects_octet_above_255(self) -> None:
        self.assertEqual(categories("256.0.0.1"), [])

    def test_ipv4_rejects_leading_zero_octet(self) -> None:
        self.assertEqual(categories("01.2.3.4"), [])

    def test_ipv4_rejects_wrong_octet_count(self) -> None:
        self.assertEqual(categories("1.2.3"), [])
        self.assertEqual(categories("1.2.3.4.5"), [])

    def test_validate_ipv4_direct(self) -> None:
        self.assertTrue(validate_ipv4("255.255.255.255"))
        self.assertTrue(validate_ipv4("0.0.0.0"))
        self.assertFalse(validate_ipv4("999.1.1.1"))
        self.assertFalse(validate_ipv4("1.2.3"))

    def test_ipv6_detects_compressed_address(self) -> None:
        self.assertEqual(categories("2001:db8::1"), [PIICategory.IPV6])

    def test_ipv6_detects_loopback(self) -> None:
        self.assertEqual(categories("::1"), [PIICategory.IPV6])

    def test_ipv6_detects_full_address(self) -> None:
        self.assertEqual(
            categories("2001:0db8:85a3:0000:0000:8a2e:0370:7334"),
            [PIICategory.IPV6],
        )

    def test_ipv6_detects_link_local(self) -> None:
        self.assertEqual(categories("fe80::1"), [PIICategory.IPV6])

    def test_ipv6_rejects_invalid_groups(self) -> None:
        self.assertEqual(categories("2001:db8:::1"), [])
        self.assertEqual(categories("1:2:3:4:5:6:7:8:9"), [])

    def test_ipv6_rejects_time_and_mac(self) -> None:
        self.assertEqual(categories("12:34:56"), [])
        self.assertEqual(categories("00:1A:2B:3C:4D:5E"), [])

    def test_validate_ipv6_direct(self) -> None:
        self.assertTrue(validate_ipv6("::1"))
        self.assertFalse(validate_ipv6("::"))
        self.assertFalse(validate_ipv6("not-ipv6"))


class UrlCredentialDetectorTests(unittest.TestCase):
    def test_url_detects_https_credentials(self) -> None:
        self.assertEqual(
            categories("https://fakeuser:fakepass@example.com/path"),
            [PIICategory.URL_CREDENTIALS],
        )

    def test_url_detects_ftp_credentials(self) -> None:
        self.assertEqual(
            categories("ftp://user:pass@example.org/file"),
            [PIICategory.URL_CREDENTIALS],
        )

    def test_url_detects_database_credentials(self) -> None:
        self.assertEqual(
            categories("postgres://dbuser:dbpass@db.example.com/app"),
            [PIICategory.URL_CREDENTIALS],
        )

    def test_url_without_credentials_not_detected(self) -> None:
        self.assertEqual(categories("https://example.com/path"), [])

    def test_url_with_only_username_not_detected(self) -> None:
        self.assertNotIn(PIICategory.URL_CREDENTIALS, categories("https://user@example.com/path"))

    def test_url_credentials_suppress_embedded_email(self) -> None:
        findings = scan_text("https://fakeuser:fakepass@example.com/path")
        self.assertEqual([finding.category for finding in findings], [PIICategory.URL_CREDENTIALS])
        self.assertEqual(len(findings), 1)


class ApiKeyAndJwtDetectorTests(unittest.TestCase):
    def test_api_key_detects_sk_pattern(self) -> None:
        self.assertEqual(categories("sk-test_abcdefghijklmnop"), [PIICategory.API_KEY])

    def test_api_key_detects_sk_proj_pattern(self) -> None:
        self.assertEqual(categories("sk-proj-1234567890abcdef"), [PIICategory.API_KEY])

    def test_api_key_detects_ghp_pattern(self) -> None:
        self.assertEqual(categories("ghp_abcdefghijklmnopqrstuvwxyz"), [PIICategory.API_KEY])

    def test_api_key_detects_akia_pattern(self) -> None:
        self.assertEqual(categories("AKIAIOSFODNN7EXAMPLE"), [PIICategory.API_KEY])

    def test_api_key_rejects_short_tokens(self) -> None:
        self.assertEqual(categories("sk-short"), [])
        self.assertEqual(categories("ghp_short"), [])
        self.assertEqual(categories("AKIA123"), [])

    def test_api_key_rejects_embedded_pattern(self) -> None:
        self.assertEqual(categories("xsk-abcdefghijklmnop"), [])

    def test_jwt_detects_three_part_token(self) -> None:
        token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0.fakesig"
        self.assertEqual(categories(token), [PIICategory.JWT])

    def test_jwt_rejects_two_segments(self) -> None:
        self.assertEqual(categories("eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ0ZXN0In0"), [])

    def test_jwt_rejects_short_or_non_header_segments(self) -> None:
        self.assertEqual(categories("eyJx.eyJy.s"), [])
        self.assertEqual(categories("notajwt.eyJzdWIiOiJ0ZXN0In0.fakesig"), [])


class ChineseMobileDetectorTests(unittest.TestCase):
    def test_cn_mobile_detects_valid_number(self) -> None:
        self.assertEqual(categories("13800138000"), [PIICategory.CN_MOBILE])

    def test_cn_mobile_detects_other_prefixes(self) -> None:
        self.assertEqual(categories("15000000000"), [PIICategory.CN_MOBILE])
        self.assertEqual(categories("19999999999"), [PIICategory.CN_MOBILE])

    def test_cn_mobile_rejects_invalid_prefix(self) -> None:
        self.assertEqual(categories("12800138000"), [])
        self.assertEqual(categories("23800138000"), [])

    def test_cn_mobile_rejects_wrong_length(self) -> None:
        self.assertEqual(categories("1380013800"), [])
        self.assertEqual(categories("138001380001"), [])


class ChineseIdDetectorTests(unittest.TestCase):
    def test_cn_id_detects_valid_synthetic_id(self) -> None:
        self.assertEqual(categories(make_cn_id("11010519900101001")), [PIICategory.CN_ID_CARD])

    def test_cn_id_detects_valid_x_check_digit(self) -> None:
        value = make_cn_id("11010519900101007")
        self.assertTrue(value.endswith("X"))
        self.assertEqual(categories(value), [PIICategory.CN_ID_CARD])
        self.assertEqual(categories(value[:-1] + "x"), [PIICategory.CN_ID_CARD])

    def test_cn_id_rejects_invalid_checksum(self) -> None:
        value = make_cn_id("11010519900101001")
        wrong = value[:-1] + ("1" if value[-1] != "1" else "2")
        self.assertEqual(categories(wrong), [])

    def test_cn_id_rejects_invalid_birth_date(self) -> None:
        self.assertEqual(categories(make_cn_id("11010519900230001")), [])

    def test_cn_id_rejects_zero_region(self) -> None:
        self.assertEqual(categories(make_cn_id("01010519900101001")), [])

    def test_chinese_id_checksum_helper(self) -> None:
        self.assertEqual(chinese_id_checksum("11010519900101001"), "0")
        self.assertEqual(chinese_id_checksum("11010519900101007"), "X")
        self.assertTrue(validate_chinese_id(make_cn_id("31010119851231002")))
        self.assertFalse(validate_chinese_id("not-an-id"))

    def test_invalid_cn_id_shape_suppressed_from_card_detector(self) -> None:
        value = make_cn_id("11010519900101001")
        wrong = value[:-1] + ("1" if value[-1] != "1" else "2")
        self.assertEqual(categories(wrong), [])


class UsSsnDetectorTests(unittest.TestCase):
    def test_us_ssn_detects_synthetic_valid(self) -> None:
        self.assertEqual(categories("123-45-6789"), [PIICategory.US_SSN])

    def test_us_ssn_detects_boundary_ranges(self) -> None:
        self.assertEqual(categories("001-01-0001"), [PIICategory.US_SSN])
        self.assertEqual(categories("899-99-9999"), [PIICategory.US_SSN])

    def test_us_ssn_rejects_zero_area(self) -> None:
        self.assertEqual(categories("000-12-3456"), [])

    def test_us_ssn_rejects_666_area(self) -> None:
        self.assertEqual(categories("666-12-3456"), [])

    def test_us_ssn_rejects_900_and_above_area(self) -> None:
        self.assertEqual(categories("900-12-3456"), [])
        self.assertEqual(categories("999-12-3456"), [])

    def test_us_ssn_rejects_zero_group(self) -> None:
        self.assertEqual(categories("123-00-4567"), [])

    def test_us_ssn_rejects_zero_serial(self) -> None:
        self.assertEqual(categories("123-45-0000"), [])

    def test_us_ssn_rejects_missing_hyphens(self) -> None:
        self.assertEqual(categories("123456789"), [])

    def test_validate_us_ssn_direct(self) -> None:
        self.assertTrue(validate_us_ssn("123-45-6789"))
        self.assertFalse(validate_us_ssn("666-12-3456"))
        self.assertFalse(validate_us_ssn("123-4-5678"))

    def test_invalid_ssn_does_not_fall_back_to_phone(self) -> None:
        self.assertEqual(categories("000-12-3456"), [])


class ScanAndFindingTests(unittest.TestCase):
    def test_scan_multiple_findings_in_position_order(self) -> None:
        text = "Email fake.user@example.com phone +1 202-555-0100 card 4111 1111 1111 1111"
        self.assertEqual(
            categories(text),
            [PIICategory.EMAIL, PIICategory.PHONE, PIICategory.CREDIT_CARD],
        )

    def test_scan_returns_empty_for_plain_text(self) -> None:
        self.assertEqual(scan_text("nothing sensitive here"), ())
        self.assertEqual(scan_text(""), ())

    def test_scan_does_not_leak_raw_value_in_preview(self) -> None:
        finding = scan_text(FAKE_EMAIL)[0]
        self.assertNotIn("fake.user", finding.masked_preview)
        self.assertTrue(finding.masked_preview.startswith("f"))
        self.assertTrue(finding.masked_preview.endswith("m"))

    def test_finding_to_dict_and_length(self) -> None:
        finding = Finding(PIICategory.EMAIL, 2, 6, "f**m")
        self.assertEqual(finding.length, 4)
        self.assertEqual(
            finding.to_dict(),
            {"category": "email", "start": 2, "end": 6, "masked_preview": "f**m"},
        )

    def test_finding_coerces_category_string(self) -> None:
        finding = Finding("email", 0, 4, "f**m")
        self.assertIs(finding.category, PIICategory.EMAIL)

    def test_finding_validates_span_and_category(self) -> None:
        with self.assertRaises(PrivacyValidationError):
            Finding(PIICategory.EMAIL, -1, 4, "x")
        with self.assertRaises(PrivacyValidationError):
            Finding(PIICategory.EMAIL, 5, 4, "x")
        with self.assertRaises(PrivacyValidationError):
            Finding("not-a-category", 0, 4, "x")

    def test_scan_validates_text_type(self) -> None:
        with self.assertRaises(PrivacyValidationError):
            scan_text(None)  # type: ignore[arg-type]


class RedactTextTests(unittest.TestCase):
    def test_redact_mask_keeps_first_and_last_chars(self) -> None:
        result = redact_text(f"mail {FAKE_EMAIL}", RedactionStrategy.MASK)
        self.assertTrue(result.startswith("mail f"))
        self.assertTrue(result.endswith("m"))
        self.assertNotIn("fake", result)
        self.assertNotIn("example", result)

    def test_redact_replace_uses_category_tag(self) -> None:
        self.assertEqual(
            redact_text(f"mail {FAKE_EMAIL}", RedactionStrategy.REPLACE),
            "mail [EMAIL]",
        )

    def test_redact_hash_uses_truncated_sha256(self) -> None:
        digest = hashlib.sha256(FAKE_EMAIL.encode("utf-8")).hexdigest()[:12]
        self.assertEqual(
            redact_text(f"mail {FAKE_EMAIL}", RedactionStrategy.HASH),
            f"mail [HASH:{digest}]",
        )

    def test_redact_remove_deletes_match(self) -> None:
        self.assertEqual(
            redact_text(f"mail {FAKE_EMAIL} now", RedactionStrategy.REMOVE),
            "mail  now",
        )

    def test_redact_multiple_findings(self) -> None:
        text = f"{FAKE_EMAIL} {FAKE_PHONE}"
        self.assertEqual(redact_text(text, RedactionStrategy.REPLACE), "[EMAIL] [PHONE]")

    def test_redact_accepts_strategy_string(self) -> None:
        self.assertEqual(redact_text(FAKE_EMAIL, "replace"), "[EMAIL]")

    def test_redact_uses_explicit_findings(self) -> None:
        findings = scan_text(f"x {FAKE_EMAIL}")
        self.assertEqual(
            redact_text(f"x {FAKE_EMAIL}", RedactionStrategy.REPLACE, findings=findings),
            "x [EMAIL]",
        )

    def test_redact_validates_findings(self) -> None:
        with self.assertRaises(PrivacyValidationError):
            redact_text("short", findings=[Finding(PIICategory.EMAIL, 0, 99, "x")])
        with self.assertRaises(PrivacyValidationError):
            redact_text("short", findings=["bad"])  # type: ignore[list-item]

    def test_redact_invalid_strategy_raises(self) -> None:
        with self.assertRaises(PrivacyValidationError):
            redact_text(FAKE_EMAIL, "sideways")

    def test_redact_validates_text_type(self) -> None:
        with self.assertRaises(PrivacyValidationError):
            redact_text(None)  # type: ignore[arg-type]

    def test_mask_value_short_strings(self) -> None:
        self.assertEqual(mask_value(""), "")
        self.assertEqual(mask_value("a"), "*")
        self.assertEqual(mask_value("ab"), "**")
        self.assertEqual(mask_value("abc"), "a*c")


class RedactMappingTests(unittest.TestCase):
    def test_redact_mapping_nested_dict_and_list(self) -> None:
        data = {
            "email": FAKE_EMAIL,
            "nested": [{"phone": FAKE_PHONE}, "plain"],
        }
        self.assertEqual(
            redact_mapping(data, RedactionStrategy.REPLACE),
            {"email": "[EMAIL]", "nested": [{"phone": "[PHONE]"}, "plain"]},
        )

    def test_redact_mapping_tuple_becomes_list(self) -> None:
        data = {"items": (FAKE_EMAIL, 42)}
        self.assertEqual(
            redact_mapping(data, RedactionStrategy.REPLACE),
            {"items": ["[EMAIL]", 42]},
        )

    def test_redact_mapping_secret_keys_always_fully_redacted(self) -> None:
        data = {
            "password": "plain",
            "client_secret": "plain",
            "access_token": "plain",
            "api_key": "plain",
            "note": "ok",
        }
        result = redact_mapping(data, RedactionStrategy.MASK)
        self.assertEqual(result["password"], REDACTED_VALUE)
        self.assertEqual(result["client_secret"], REDACTED_VALUE)
        self.assertEqual(result["access_token"], REDACTED_VALUE)
        self.assertEqual(result["api_key"], REDACTED_VALUE)
        self.assertEqual(result["note"], "ok")

    def test_redact_mapping_secret_key_redacts_any_value_type(self) -> None:
        data = {
            "password": {"nested": FAKE_EMAIL},
            "token": [FAKE_EMAIL, FAKE_PHONE],
        }
        result = redact_mapping(data, RedactionStrategy.REPLACE)
        self.assertEqual(result, {"password": REDACTED_VALUE, "token": REDACTED_VALUE})

    def test_redact_mapping_cycle_in_dict(self) -> None:
        data: dict[str, object] = {"email": FAKE_EMAIL}
        data["self"] = data
        result = redact_mapping(data, RedactionStrategy.REPLACE)
        self.assertEqual(result, {"email": "[EMAIL]", "self": CYCLE_PLACEHOLDER})

    def test_redact_mapping_cycle_in_list(self) -> None:
        data: list[object] = [FAKE_EMAIL]
        data.append(data)
        result = redact_mapping(data, RedactionStrategy.REPLACE)
        self.assertEqual(result, ["[EMAIL]", CYCLE_PLACEHOLDER])

    def test_redact_mapping_shared_reference_is_not_cycle(self) -> None:
        shared = {"email": FAKE_EMAIL}
        data = {"a": shared, "b": shared}
        result = redact_mapping(data, RedactionStrategy.REPLACE)
        self.assertEqual(result, {"a": {"email": "[EMAIL]"}, "b": {"email": "[EMAIL]"}})

    def test_redact_mapping_depth_limit(self) -> None:
        data = {"a": {"b": {"c": FAKE_EMAIL}}}
        self.assertEqual(
            redact_mapping(data, RedactionStrategy.REPLACE, max_depth=1),
            {"a": {"b": MAX_DEPTH_PLACEHOLDER}},
        )
        self.assertEqual(
            redact_mapping(data, RedactionStrategy.REPLACE, max_depth=0),
            {"a": MAX_DEPTH_PLACEHOLDER},
        )

    def test_redact_mapping_custom_sensitive_keys(self) -> None:
        data = {"note": FAKE_EMAIL, "password": "plain"}
        result = redact_mapping(
            data,
            RedactionStrategy.REPLACE,
            sensitive_keys=("note",),
        )
        self.assertEqual(result, {"note": REDACTED_VALUE, "password": "plain"})

    def test_redact_mapping_does_not_mutate_input(self) -> None:
        data = {"email": FAKE_EMAIL, "nested": {"phone": FAKE_PHONE}}
        redact_mapping(data, RedactionStrategy.REPLACE)
        self.assertEqual(data, {"email": FAKE_EMAIL, "nested": {"phone": FAKE_PHONE}})

    def test_redact_mapping_validates_depth(self) -> None:
        with self.assertRaises(PrivacyValidationError):
            redact_mapping({}, max_depth=-1)
        with self.assertRaises(PrivacyValidationError):
            redact_mapping({}, max_depth=True)  # type: ignore[arg-type]

    def test_redact_mapping_validates_sensitive_key_fragments(self) -> None:
        with self.assertRaises(PrivacyValidationError):
            redact_mapping({}, sensitive_keys=("",))


if __name__ == "__main__":
    unittest.main()
