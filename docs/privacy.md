# Privacy & Compliance Toolkit (`flowforge.privacy`)

FlowForge v0.9 adds a standard-library-only privacy toolkit for detecting and
redacting PII, enforcing retention policies, handling data-subject exports and
erasure requests, and recording consent.

The package is intentionally in-memory and dependency-free. It provides domain
primitives that can be wired to a database, object store, or workflow node
without pulling in third-party packages.

## Modules

| Module | Responsibility |
| --- | --- |
| `flowforge.privacy.errors` | Structured privacy errors with `code`, `message`, and `details` |
| `flowforge.privacy.pii` | Heuristic PII detection, masking, hashing, removal, and recursive redaction |
| `flowforge.privacy.retention` | Per-category retention policies, grace periods, legal holds, and review timestamps |
| `flowforge.privacy.subjects` | Subject data sources, export manifests, erasure plans/certificates, and partial failure reporting |
| `flowforge.privacy.consent` | Purpose registry, append-only consent history, required-purpose checks, and receipts |
| `flowforge.privacy.service` | `PrivacyService` facade, audit trail, and non-source state export/import |

All public types and helpers are re-exported from `flowforge.privacy` with an
explicit `__all__`.

## Scanning and Redaction

`scan_text()` returns non-overlapping `Finding` values. A finding contains only
the category, span, and a masked preview; raw PII is not stored on the finding.

```python
from flowforge.privacy import PIICategory, RedactionStrategy, scan_text, redact_text

text = "Contact fake.user@example.com or +1 202-555-0100; card 4111 1111 1111 1111"

findings = scan_text(text)
for finding in findings:
    print(finding.category, finding.start, finding.end, finding.masked_preview)

print(redact_text(text, RedactionStrategy.REPLACE))
# Contact [EMAIL] or [PHONE]; card [CREDIT_CARD]

print(redact_text(text, RedactionStrategy.MASK))
print(redact_text(text, RedactionStrategy.HASH))
print(redact_text(text, RedactionStrategy.REMOVE))
```

Supported categories:

- `EMAIL`: address syntax plus local/domain label checks.
- `PHONE`: international-ish `+` numbers and separated local numbers (7–15 digits).
- `CREDIT_CARD`: 13–19 digits with a Luhn checksum.
- `IBAN`: 15–34 characters with the ISO 13616 mod-97 check.
- `IPV4` and `IPV6`: standard-library validation (`ipaddress` for IPv6).
- `URL_CREDENTIALS`: URLs with `user:password@host` userinfo.
- `API_KEY`: `sk-...`, `ghp_...`, and `AKIA...`-style tokens.
- `JWT`: three-part base64url-shaped JWT with an `eyJ` header segment.
- `CN_MOBILE`: 11-digit Chinese mobile numbers (`1[3-9]...`).
- `CN_ID_CARD`: 18-character Chinese resident ID with GB 11643 checksum and birth-date validation.
- `US_SSN`: `NNN-NN-NNNN` with invalid-range rejection (area `000`, `666`, `900+`; group `00`; serial `0000`).

### Redaction Strategies

- `MASK`: keep the first and last character, replacing the middle with `*`.
- `REPLACE`: replace the span with `[CATEGORY]` (for example `[EMAIL]`).
- `HASH`: replace the span with `[HASH:<first 12 hex of SHA-256>]`.
- `REMOVE`: delete the span.

### Mapping Redaction

`redact_mapping()` walks dicts/lists/tuples recursively. Keys containing
`password`, `passwd`, `secret`, `token`, `authorization`, `apikey`,
`credential`, or `privatekey` are always replaced with `[REDACTED]`, regardless
of the value type. Cycle protection uses active container IDs and returns
`[CYCLE]`; exceeding `max_depth` returns `[MAX_DEPTH]`.

```python
from flowforge.privacy import RedactionStrategy, redact_mapping

payload = {
    "email": "fake.user@example.com",
    "password": "never-returned",
    "profile": {"phone": "+1 202-555-0100"},
}

clean = redact_mapping(payload, RedactionStrategy.REPLACE)
# {
#   "email": "[EMAIL]",
#   "password": "[REDACTED]",
#   "profile": {"phone": "[PHONE]"},
# }
```

## Retention Policies

Each category has a `RetentionPolicy` with `max_age_days`, an action
(`DELETE`, `ANONYMIZE`, or `ARCHIVE`), optional `grace_period_days`, optional
`legal_hold`, and `review_interval_days`. Negative ages, non-positive review
intervals, empty categories, and invalid actions raise `InvalidPolicyError`.

```python
from datetime import datetime, timedelta, timezone
from flowforge.privacy import RetentionAction, RetentionEngine, RetentionPolicy

created = datetime(2026, 1, 1, tzinfo=timezone.utc)
now = datetime(2026, 2, 15, tzinfo=timezone.utc)

engine = RetentionEngine([
    RetentionPolicy("marketing", max_age_days=30, action=RetentionAction.ANONYMIZE, grace_period_days=7),
    RetentionPolicy("legal", max_age_days=365, action=RetentionAction.DELETE, legal_hold=True),
])

decisions = engine.evaluate(
    [
        ("record-1", "marketing", created, "subject-1"),
        ("record-2", "legal", created, "subject-2"),
    ],
    now=now,
)

for decision in decisions:
    print(decision.record_id, decision.due, decision.action, decision.reason, decision.next_review_at)
```

Boundary semantics:

- `now < created_at + max_age_days`: retained, `next_review_at` is the expiry time.
- `expires_at <= now < grace_until`: retained during grace, `next_review_at` is the grace end.
- `now >= grace_until`: due; `action` is the policy action and `next_review_at` is `None`.
- Legal hold overrides expiry: `due` is `False`, `action` is `None`, and
  `next_review_at` is `now + review_interval_days`.

Evaluating a record whose category has no policy raises `UnknownCategoryError`.
An injected clock is used when `evaluate()` is called without `now`.

## Subject Exports and Erasure

Register each data source with an exporter, eraser, and optional anonymizer.
Sources may also be placed under a source-level legal hold.

```python
from flowforge.privacy import ErasureMode, SubjectDataRegistry

registry = SubjectDataRegistry()
registry.register_source(
    "crm",
    "customer",
    exporter=lambda subject_id: [{"id": "c1", "email": "fake.user@example.com"}],
    eraser=lambda subject_id: delete_crm_rows(subject_id),
    anonymizer=lambda subject_id: anonymize_crm_rows(subject_id),
)
registry.register_source(
    "legal-archive",
    "legal",
    exporter=lambda subject_id: [],
    eraser=lambda subject_id: delete_archive_rows(subject_id),
    legal_hold=True,
)

# Dry run: count records without returning data.
counts = registry.export_subject("subject-001", dry_run=True)

# Full JSON-serializable bundle with per-source manifest digests.
bundle = registry.export_subject("subject-001")
print(bundle.to_dict()["manifest"])

# Dry run: plan erasure without invoking callables.
plan = registry.erase_subject("subject-001", ErasureMode.DELETE, dry_run=True)

# Execute: legal-hold sources are skipped; failures do not stop other sources.
certificate = registry.erase_subject("subject-001", ErasureMode.DELETE)
print(certificate.id, certificate.failed_sources, certificate.skipped_sources)
print(registry.get_certificate(certificate.id).to_dict())
```

Export behavior:

- Every source is exported in registration order.
- The manifest entry contains `source`, `category`, `record_count`,
  `exported_at`, and `sha256` of canonical JSON for that source.
- Lists/tuples/sets count by length; mappings and scalars count as one record;
  `None` counts as zero.
- Dry-run exports still call exporters to compute counts and hashes, but set
  `data=None` and never return raw records.
- Exporter exceptions and non-JSON-serializable payloads raise
  `PrivacyExportError` with `subject_id`, `source`, `reason`, and `error_type`.
- If every source returns zero records, `UnknownSubjectError` is raised.

Erasure behavior:

- `DELETE` calls each source's `eraser`.
- `ANONYMIZE` calls `anonymizer` when present and otherwise falls back to `eraser`.
- Legal-hold sources are skipped and reported as `SKIPPED_LEGAL_HOLD`.
- Source exceptions are collected as `FAILED` outcomes while remaining sources
  continue. `ErasureCertificate.partial_failure` is true when at least one
  source failed and another completed.
- Each non-dry-run erasure stores a queryable `ErasureCertificate` with `id`,
  `subject_id`, `mode`, per-source `outcomes`, and `completed_at`.
- `raise_on_blocked=True` raises `ErasureBlockedError` when every source is
  blocked by a legal hold; the certificate is still stored and its ID is
  attached to the error.

## Consent Management

`ConsentManager` stores a purpose registry and an append-only history of grant
and withdrawal events. Withdrawal updates the current state but never deletes
prior history.

```python
from flowforge.privacy import ConsentManager, LawfulBasis, Purpose

manager = ConsentManager([
    Purpose("marketing", "Send marketing email", LawfulBasis.CONSENT, required=True),
    Purpose("analytics", "Product analytics", LawfulBasis.LEGITIMATE_INTERESTS),
])

manager.grant("subject-001", "marketing", source="web-form")
print(manager.has_consent("subject-001"))  # required purposes default -> True

manager.withdraw("subject-001", "marketing", source="support")
print(manager.has_consent("subject-001", "marketing"))  # False
print(len(manager.history("subject-001")))              # 2 events retained

receipt = manager.export_receipt("subject-001")
print(receipt.to_json())
```

`has_consent(subject_id)` checks all `required=True` purposes when no purpose is
given. Pass `include_optional=True` to require every registered purpose, or pass
an explicit `purpose_id` to check one purpose. Unknown purposes raise
`UnknownPurposeError`.

## PrivacyService Facade

`PrivacyService` combines the scanner/redactor configuration, retention engine,
subject registry, and consent manager, and records every high-level operation in
an in-memory audit trail.

```python
from flowforge.privacy import PrivacyService, RedactionStrategy, RetentionAction, RetentionPolicy

service = PrivacyService(redaction_strategy=RedactionStrategy.REPLACE)
service.add_retention_policy(RetentionPolicy("customer", 30, RetentionAction.DELETE))

service.scan_text("fake.user@example.com", actor="alice")
service.redact_text("fake.user@example.com", actor="alice")

for entry in service.audit_trail:
    print(entry.operation, entry.subject, entry.actor, entry.at, entry.outcome)
```

### State Export and Import

`export_state()` / `import_state()` round-trip policies, consent purposes and
history, erasure certificates, redaction configuration, and audit entries. Source
registrations and callables are intentionally excluded, as are exported subject
payloads.

```python
state_json = service.export_state_json()

restored = PrivacyService()
restored.import_state_json(state_json)
assert restored.export_state() == service.export_state()
```

Import validates the entire payload before mutating the target service, so a
malformed state leaves existing in-memory state intact. Unsupported formats,
versions, duplicate policies/certificates, and malformed sections raise
`PrivacySerializationError`.

## Design Notes and Limitations

- **Heuristic detection is not a guarantee.** Detectors use regexes plus
  validators (Luhn, IBAN mod-97, GB 11643, IPv4/IPv6 parsing, SSN range checks)
  to reduce false positives, but they cannot prove that all PII has been found.
  Unstructured prose, OCR, images, binary formats, custom identifiers, and
  obfuscated values may evade detection. Treat scanning as defense in depth and
  combine it with data minimization, access controls, and review.
- **Overlap resolution is deterministic.** Longer spans win; ties prefer more
  specific categories. This prevents a URL with credentials from also emitting
  an embedded email finding, and keeps an invalid Chinese ID shape from falling
  through to a credit-card match.
- **Raw PII is not stored in findings.** `Finding.masked_preview` is masked at
  detection time. Exported subject bundles necessarily contain raw source data;
  protect them as sensitive artifacts.
- **Canonical hashing** uses `json.dumps(..., sort_keys=True,
  separators=(",", ":"), ensure_ascii=False, allow_nan=False)` and SHA-256.
  Hashes support integrity checks, not encryption.
- **Injectable clocks** are supported across retention, subject, consent, and
  service APIs. Naive datetimes are treated as UTC.
- **In-memory state** is process-local. Persist certificates, consent history,
  and audit entries in durable storage for production compliance obligations.
- **Legal holds** are enforced at the source level for erasure and at the policy
  level for retention. `PrivacyService` propagates a policy-level legal hold to
  matching registered sources.
- **Tests use only synthetic fake PII.** The test suite covers valid and invalid
  checksums, boundary timestamps, dry runs, partial failures, legal holds,
  cycles/depth limits, and JSON state round-trips.

## Errors

All privacy errors inherit from `PrivacyError` (which inherits
`FlowForgeError`) and expose structured `code` and `details` attributes. Key
types include:

- `InvalidPolicyError`, `PrivacyValidationError`, `PrivacySerializationError`
- `UnknownSubjectError`, `UnknownCategoryError`, `UnknownSourceError`
- `DuplicateSourceError`, `PrivacyExportError`
- `ErasureBlockedError`, `CertificateNotFoundError`
- `ConsentError`, `ConsentValidationError`, `UnknownPurposeError`,
  `ConsentRequiredError`
