"""Heuristic PII detection, masking, and recursive redaction utilities."""

from __future__ import annotations

import hashlib
import ipaddress
import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from ._common import coerce_enum, require_int, require_text
from .errors import PrivacyValidationError

REDACTED_VALUE = "[REDACTED]"
MAX_DEPTH_PLACEHOLDER = "[MAX_DEPTH]"
CYCLE_PLACEHOLDER = "[CYCLE]"
HASH_DIGEST_LENGTH = 12

DEFAULT_SENSITIVE_KEY_FRAGMENTS = (
    "password",
    "passwd",
    "secret",
    "token",
    "authorization",
    "apikey",
    "credential",
    "privatekey",
)


class PIICategory(StrEnum):
    """Supported personally identifiable information categories."""

    EMAIL = "email"
    PHONE = "phone"
    CREDIT_CARD = "credit_card"
    IBAN = "iban"
    IPV4 = "ipv4"
    IPV6 = "ipv6"
    URL_CREDENTIALS = "url_credentials"
    API_KEY = "api_key"
    JWT = "jwt"
    CN_MOBILE = "cn_mobile"
    CN_ID_CARD = "cn_id_card"
    US_SSN = "us_ssn"


class RedactionStrategy(StrEnum):
    """Supported PII redaction strategies."""

    MASK = "mask"
    REPLACE = "replace"
    HASH = "hash"
    REMOVE = "remove"


_CATEGORY_PRIORITY = {
    PIICategory.URL_CREDENTIALS: 0,
    PIICategory.JWT: 1,
    PIICategory.API_KEY: 2,
    PIICategory.IBAN: 3,
    PIICategory.CN_ID_CARD: 4,
    PIICategory.CREDIT_CARD: 5,
    PIICategory.US_SSN: 6,
    PIICategory.CN_MOBILE: 7,
    PIICategory.EMAIL: 8,
    PIICategory.IPV6: 9,
    PIICategory.IPV4: 10,
    PIICategory.PHONE: 11,
}

_EMAIL_RE = re.compile(
    r"(?<![A-Za-z0-9._%+-])"
    r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}"
    r"(?![A-Za-z0-9-])"
)
_INTL_PHONE_RE = re.compile(
    r"(?<![\w+])\+[1-9]\d{0,2}(?:[ .-]?\(?\d{1,4}\)?){2,5}(?![\w-])"
)
_LOCAL_PHONE_RE = re.compile(
    r"(?<![\w+-])(?<!\d[ .-])"
    r"(?:\(\d{2,4}\)[ .-]?|\d{2,4}[ .-])\d{3,4}[ .-]\d{3,4}"
    r"(?![\w-])(?![ .-]?\d)"
)
_LOCAL_PHONE_FOUR_RE = re.compile(
    r"(?<![\w+-])(?<!\d[ .-])"
    r"\d{2,4}[ .-]\d{2,4}[ .-]\d{2,4}[ .-]\d{3,4}"
    r"(?![\w-])(?![ .-]?\d)"
)
_CREDIT_CARD_RE = re.compile(
    r"(?<![\dA-Za-z])(?:\d[ -]?){12,18}\d(?![\dA-Za-z])"
)
_IBAN_RE = re.compile(
    r"(?<![A-Za-z0-9])[A-Za-z]{2}\d{2}[A-Za-z0-9]{11,30}(?![A-Za-z0-9])"
)
_IPV4_RE = re.compile(r"(?<![\d.])(?:\d{1,3}\.){3}\d{1,3}(?![\d.])")
_IPV6_RE = re.compile(
    r"(?<![A-Za-z0-9:])(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}(?![A-Za-z0-9:])"
)
_URL_CREDENTIALS_RE = re.compile(
    r"\b[A-Za-z][A-Za-z0-9+.-]*://[^\s/@:]+:[^\s/@]+@[^\s<>\"']+",
    re.IGNORECASE,
)
_API_KEY_RE = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"(?:sk-[A-Za-z0-9_-]{6,}|ghp_[A-Za-z0-9]{8,}|AKIA[0-9A-Z]{16})"
    r"(?![A-Za-z0-9_-])"
)
_JWT_RE = re.compile(
    r"(?<![A-Za-z0-9_-])"
    r"eyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{2,}"
    r"(?![A-Za-z0-9_-])"
)
_CN_MOBILE_RE = re.compile(r"(?<![0-9A-Za-z])1[3-9]\d{9}(?![0-9A-Za-z])")
_CN_ID_RE = re.compile(
    r"(?<![0-9A-Za-z])"
    r"[1-9]\d{5}(?:18|19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])"
    r"\d{3}[\dXx]"
    r"(?![0-9A-Za-z])"
)
_US_SSN_RE = re.compile(r"(?<![\d-])\d{3}-\d{2}-\d{4}(?![\d-])")

_CN_ID_WEIGHTS = (7, 9, 10, 5, 8, 4, 2, 1, 6, 3, 7, 9, 10, 5, 8, 4, 2)
_CN_ID_CHECK_MAP = "10X98765432"


@dataclass(frozen=True, slots=True)
class Finding:
    """One detected PII span with a masked preview instead of the raw value."""

    category: PIICategory
    start: int
    end: int
    masked_preview: str

    def __post_init__(self) -> None:
        if not isinstance(self.category, PIICategory):
            try:
                object.__setattr__(self, "category", PIICategory(self.category))
            except (TypeError, ValueError) as exc:
                raise PrivacyValidationError(
                    "Finding.category must be a PIICategory",
                    details={"field": "category", "value": repr(self.category)},
                ) from exc
        require_int(self.start, field_name="start", minimum=0)
        require_int(self.end, field_name="end", minimum=0)
        if self.end < self.start:
            raise PrivacyValidationError(
                "Finding.end must be >= Finding.start",
                details={"field": "end", "start": self.start, "end": self.end},
            )
        if not isinstance(self.masked_preview, str):
            raise PrivacyValidationError(
                "Finding.masked_preview must be a string",
                details={"field": "masked_preview", "value_type": type(self.masked_preview).__name__},
            )

    @property
    def length(self) -> int:
        """Length of the matched span in characters."""

        return self.end - self.start

    def to_dict(self) -> dict[str, Any]:
        """Serialize the finding without exposing raw PII."""

        return {
            "category": self.category.value,
            "start": self.start,
            "end": self.end,
            "masked_preview": self.masked_preview,
        }


def mask_value(value: str) -> str:
    """Keep the first and last character, masking the middle with ``*``."""

    if not isinstance(value, str):
        raise PrivacyValidationError(
            "value must be a string",
            details={"field": "value", "value_type": type(value).__name__},
        )
    length = len(value)
    if length == 0:
        return ""
    if length <= 2:
        return "*" * length
    return value[0] + ("*" * (length - 2)) + value[-1]


def _luhn_total(digits: str) -> int:
    total = 0
    parity = len(digits) % 2
    for index, char in enumerate(digits):
        value = int(char)
        if index % 2 == parity:
            value *= 2
            if value > 9:
                value -= 9
        total += value
    return total


def luhn_valid(value: str) -> bool:
    """Validate a payment card number with the Luhn checksum."""

    if not isinstance(value, str):
        return False
    digits = value.replace(" ", "").replace("-", "")
    if not digits or not digits.isdigit():
        return False
    return _luhn_total(digits) % 10 == 0


def _valid_credit_card(value: str) -> bool:
    digits = value.replace(" ", "").replace("-", "")
    return 13 <= len(digits) <= 19 and digits.isdigit() and _luhn_total(digits) % 10 == 0


def validate_iban(value: str) -> bool:
    """Validate an IBAN using the ISO 13616 mod-97 check."""

    if not isinstance(value, str):
        return False
    upper = value.upper()
    if not 15 <= len(upper) <= 34:
        return False
    if re.fullmatch(r"[A-Z]{2}\d{2}[A-Z0-9]+", upper) is None:
        return False
    rearranged = upper[4:] + upper[:4]
    digits = "".join(
        str(ord(char) - 55) if char.isalpha() else char for char in rearranged
    )
    return int(digits) % 97 == 1


def validate_ipv4(value: str) -> bool:
    """Validate a dotted-quad IPv4 address without leading-zero octets."""

    if not isinstance(value, str):
        return False
    parts = value.split(".")
    if len(parts) != 4:
        return False
    for part in parts:
        if not part or not part.isdigit():
            return False
        if len(part) > 1 and part.startswith("0"):
            return False
        if int(part) > 255:
            return False
    return True


def validate_ipv6(value: str) -> bool:
    """Validate an IPv6 address using the standard library parser."""

    if not isinstance(value, str) or ":" not in value:
        return False
    if not any(char in "0123456789abcdefABCDEF" for char in value):
        return False
    try:
        address = ipaddress.IPv6Address(value)
    except ValueError:
        return False
    return address.version == 6


def validate_us_ssn(value: str) -> bool:
    """Validate US SSN format and reject unissued number ranges."""

    if not isinstance(value, str):
        return False
    if re.fullmatch(r"\d{3}-\d{2}-\d{4}", value) is None:
        return False
    area, group, serial = value.split("-")
    if area in {"000", "666"} or int(area) >= 900:
        return False
    if group == "00" or serial == "0000":
        return False
    return True


def chinese_id_checksum(first_seventeen: str) -> str:
    """Compute the GB 11643 check character for the first 17 ID digits."""

    if not isinstance(first_seventeen, str) or re.fullmatch(r"\d{17}", first_seventeen) is None:
        raise PrivacyValidationError(
            "Chinese ID prefix must contain exactly 17 digits",
            details={"field": "first_seventeen", "value_type": type(first_seventeen).__name__},
        )
    total = sum(int(char) * weight for char, weight in zip(first_seventeen, _CN_ID_WEIGHTS))
    return _CN_ID_CHECK_MAP[total % 11]


def validate_chinese_id(value: str) -> bool:
    """Validate an 18-character Chinese resident ID card number (GB 11643)."""

    if not isinstance(value, str):
        return False
    if _CN_ID_RE.fullmatch(value) is None:
        return False
    try:
        datetime.strptime(value[6:14], "%Y%m%d")
    except ValueError:
        return False
    return chinese_id_checksum(value[:17]) == value[17].upper()


def _valid_email(value: str) -> bool:
    if len(value) > 254:
        return False
    local, domain = value.rsplit("@", 1)
    if not local or len(local) > 64:
        return False
    if local.startswith(".") or local.endswith(".") or ".." in local:
        return False
    if domain.startswith(".") or domain.endswith(".") or ".." in domain:
        return False
    labels = domain.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not label or len(label) > 63 or label.startswith("-") or label.endswith("-"):
            return False
    return labels[-1].isalpha() and len(labels[-1]) >= 2


def _valid_phone(value: str) -> bool:
    digits = "".join(char for char in value if char.isdigit())
    return 7 <= len(digits) <= 15


def _make_finding(
    text: str,
    category: PIICategory,
    start: int,
    end: int,
) -> Finding:
    return Finding(
        category=category,
        start=start,
        end=end,
        masked_preview=mask_value(text[start:end]),
    )


def _iter_matches(pattern: re.Pattern[str], text: str, validator: Any) -> Iterable[tuple[int, int]]:
    for match in pattern.finditer(text):
        value = match.group(0)
        if validator(value):
            yield match.start(), match.end()


def _overlaps(start: int, end: int, other_start: int, other_end: int) -> bool:
    return start < other_end and other_start < end


def _strip_url_trailing_punctuation(value: str) -> str:
    return value.rstrip(".,;:!?")


def scan_text(text: str) -> tuple[Finding, ...]:
    """Scan *text* and return non-overlapping PII findings ordered by position."""

    if not isinstance(text, str):
        raise PrivacyValidationError(
            "text must be a string",
            details={"field": "text", "value_type": type(text).__name__},
        )
    if not text:
        return ()

    findings: list[Finding] = []
    suppressions: list[tuple[int, int]] = []

    for match in _CN_ID_RE.finditer(text):
        value = match.group(0)
        if validate_chinese_id(value):
            findings.append(_make_finding(text, PIICategory.CN_ID_CARD, match.start(), match.end()))
        else:
            suppressions.append((match.start(), match.end()))

    for match in _US_SSN_RE.finditer(text):
        value = match.group(0)
        if validate_us_ssn(value):
            findings.append(_make_finding(text, PIICategory.US_SSN, match.start(), match.end()))
        else:
            suppressions.append((match.start(), match.end()))

    for match in _URL_CREDENTIALS_RE.finditer(text):
        cleaned = _strip_url_trailing_punctuation(match.group(0))
        if cleaned and "@" in cleaned:
            findings.append(
                _make_finding(
                    text,
                    PIICategory.URL_CREDENTIALS,
                    match.start(),
                    match.start() + len(cleaned),
                )
            )

    detectors: tuple[tuple[PIICategory, re.Pattern[str], Any], ...] = (
        (PIICategory.JWT, _JWT_RE, lambda value: True),
        (PIICategory.API_KEY, _API_KEY_RE, lambda value: True),
        (PIICategory.IBAN, _IBAN_RE, validate_iban),
        (PIICategory.CREDIT_CARD, _CREDIT_CARD_RE, _valid_credit_card),
        (PIICategory.CN_MOBILE, _CN_MOBILE_RE, lambda value: True),
        (PIICategory.EMAIL, _EMAIL_RE, _valid_email),
        (PIICategory.IPV6, _IPV6_RE, validate_ipv6),
        (PIICategory.IPV4, _IPV4_RE, validate_ipv4),
        (PIICategory.PHONE, _INTL_PHONE_RE, _valid_phone),
        (PIICategory.PHONE, _LOCAL_PHONE_RE, _valid_phone),
        (PIICategory.PHONE, _LOCAL_PHONE_FOUR_RE, _valid_phone),
    )
    for category, pattern, validator in detectors:
        for start, end in _iter_matches(pattern, text, validator):
            findings.append(_make_finding(text, category, start, end))

    unique: dict[tuple[PIICategory, int, int], Finding] = {}
    for finding in findings:
        if finding.category not in (PIICategory.CN_ID_CARD, PIICategory.US_SSN):
            if any(
                _overlaps(finding.start, finding.end, start, end)
                for start, end in suppressions
            ):
                continue
        unique[(finding.category, finding.start, finding.end)] = finding

    accepted: list[Finding] = []
    ordered = sorted(
        unique.values(),
        key=lambda item: (
            -item.length,
            _CATEGORY_PRIORITY[item.category],
            item.start,
        ),
    )
    for finding in ordered:
        if not any(
            _overlaps(finding.start, finding.end, other.start, other.end)
            for other in accepted
        ):
            accepted.append(finding)

    return tuple(sorted(accepted, key=lambda item: (item.start, item.end)))


def coerce_redaction_strategy(value: object) -> RedactionStrategy:
    """Coerce a string or enum into a :class:`RedactionStrategy`."""

    return coerce_enum(RedactionStrategy, value, field_name="strategy")


def _replacement(value: str, category: PIICategory, strategy: RedactionStrategy) -> str:
    if strategy is RedactionStrategy.MASK:
        return mask_value(value)
    if strategy is RedactionStrategy.REPLACE:
        return f"[{category.value.upper()}]"
    if strategy is RedactionStrategy.HASH:
        digest = hashlib.sha256(value.encode("utf-8")).hexdigest()[:HASH_DIGEST_LENGTH]
        return f"[HASH:{digest}]"
    return ""


def _validate_findings(text: str, findings: Iterable[Finding]) -> tuple[Finding, ...]:
    validated: list[Finding] = []
    for finding in findings:
        if not isinstance(finding, Finding):
            raise PrivacyValidationError(
                "findings must contain only Finding instances",
                details={"field": "findings", "value_type": type(finding).__name__},
            )
        if finding.start < 0 or finding.end > len(text) or finding.end < finding.start:
            raise PrivacyValidationError(
                "Finding span is outside the supplied text",
                details={
                    "field": "findings",
                    "start": finding.start,
                    "end": finding.end,
                    "text_length": len(text),
                },
            )
        validated.append(finding)
    return tuple(sorted(validated, key=lambda item: (item.start, item.end)))


def redact_text(
    text: str,
    strategy: RedactionStrategy | str = RedactionStrategy.MASK,
    *,
    findings: Iterable[Finding] | None = None,
) -> str:
    """Redact all detected PII in *text* using the selected strategy."""

    if not isinstance(text, str):
        raise PrivacyValidationError(
            "text must be a string",
            details={"field": "text", "value_type": type(text).__name__},
        )
    normalized_strategy = coerce_redaction_strategy(strategy)
    detected = scan_text(text) if findings is None else _validate_findings(text, findings)
    if not detected:
        return text
    pieces: list[str] = []
    cursor = 0
    for finding in detected:
        if finding.start < cursor:
            continue
        pieces.append(text[cursor:finding.start])
        pieces.append(
            _replacement(
                text[finding.start:finding.end],
                finding.category,
                normalized_strategy,
            )
        )
        cursor = finding.end
    pieces.append(text[cursor:])
    return "".join(pieces)


def _compact_key(value: str) -> str:
    return "".join(char for char in value.lower() if char.isalnum())


def _normalize_fragments(fragments: Sequence[str]) -> tuple[str, ...]:
    normalized: list[str] = []
    for fragment in fragments:
        if not isinstance(fragment, str) or not fragment.strip():
            raise PrivacyValidationError(
                "sensitive key fragments must be non-empty strings",
                details={"field": "sensitive_keys", "value_type": type(fragment).__name__},
            )
        normalized.append(_compact_key(fragment))
    return tuple(normalized)


def _is_sensitive_key(key: str, fragments: tuple[str, ...]) -> bool:
    compact = _compact_key(key)
    return any(fragment in compact for fragment in fragments)


def redact_mapping(
    value: Any,
    strategy: RedactionStrategy | str = RedactionStrategy.MASK,
    *,
    max_depth: int = 32,
    sensitive_keys: Sequence[str] | None = None,
) -> Any:
    """Recursively redact strings and secret-named keys in nested containers."""

    normalized_strategy = coerce_redaction_strategy(strategy)
    depth_limit = require_int(max_depth, field_name="max_depth", minimum=0)
    fragments = _normalize_fragments(
        DEFAULT_SENSITIVE_KEY_FRAGMENTS if sensitive_keys is None else sensitive_keys
    )
    visited: set[int] = set()

    def walk(node: Any, depth: int) -> Any:
        if depth > depth_limit:
            return MAX_DEPTH_PLACEHOLDER
        if isinstance(node, Mapping):
            node_id = id(node)
            if node_id in visited:
                return CYCLE_PLACEHOLDER
            visited.add(node_id)
            try:
                redacted: dict[Any, Any] = {}
                for key, nested in node.items():
                    if isinstance(key, str) and _is_sensitive_key(key, fragments):
                        redacted[key] = REDACTED_VALUE
                    else:
                        redacted[key] = walk(nested, depth + 1)
                return redacted
            finally:
                visited.remove(node_id)
        if isinstance(node, (list, tuple)):
            node_id = id(node)
            if node_id in visited:
                return CYCLE_PLACEHOLDER
            visited.add(node_id)
            try:
                return [walk(item, depth + 1) for item in node]
            finally:
                visited.remove(node_id)
        if isinstance(node, str):
            return redact_text(node, normalized_strategy)
        return node

    return walk(value, 0)
