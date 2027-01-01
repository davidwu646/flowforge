# Identity Lifecycle

`flowforge.identity` provides the user identity lifecycle for multi-tenant
FlowForge workspaces. It covers registration, authentication, lockout,
password changes, sessions, invitations, TOTP MFA, backup codes, and JSON
state portability. The package depends only on the Python 3.12 standard
library and uses frozen dataclasses, explicit structured errors, and
injectable clocks and randomness.

## Quick start

```python
from datetime import datetime, timezone

from flowforge.identity import IdentityService, PasswordHasher

T0 = datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc)

service = IdentityService(
    clock=lambda: T0,
    password_hasher=PasswordHasher(iterations=1000),  # use the default in production
)

user = service.register_user(
    " Alice@Example.COM ",
    "CorrectHorse1!",
    display_name="Alice",
)
assert user.email == "alice@example.com"

result = service.authenticate(
    "alice@example.com",
    "CorrectHorse1!",
    ip="203.0.113.5",
    user_agent="my-client/1.0",
)
assert result.user.last_login_at == T0
assert result.session is not None and result.session.is_active(T0)

service.change_password(
    user.id,
    "CorrectHorse1!",
    "NewCorrectHorse2!",
    keep_session_id=result.session.id,
)
```

Use `PasswordHasher(iterations=1000)` in tests for speed. The production
default is 600,000 PBKDF2-HMAC-SHA256 iterations.

## Email normalization and policy

`normalize_email` trims surrounding whitespace, applies Unicode NFC
normalization, lower-cases the address, and validates pragmatic ASCII rules:

- exactly one `@`, a non-empty local part of at most 64 characters, and a
  domain of at most 253 characters;
- no control characters or inner whitespace;
- dot-separated domain labels that start and end with an alphanumeric
  character, with a final alphabetic TLD of at least two characters.

`PasswordPolicy` validates length and character classes and returns a list of
`PasswordViolation` objects with stable codes such as `too_short`,
`too_long`, `missing_uppercase`, `missing_lowercase`, `missing_digit`, and
`missing_symbol`.

```python
from flowforge.identity import PasswordPolicy, WeakPasswordError

policy = PasswordPolicy(min_length=12, history_size=5)
violations = policy.validate("alllowercase")
assert {violation.code for violation in violations} == {
    "missing_uppercase",
    "missing_digit",
    "missing_symbol",
}

try:
    policy.validate_or_raise("short")
except WeakPasswordError as exc:
    assert exc.codes == ("too_short", "missing_uppercase", "missing_digit", "missing_symbol")
```

## Password hashing and strength

`PasswordHasher` encodes hashes as
`pbkdf2_sha256$iterations$salt_b64$digest_b64` using a per-password random
salt. `verify` parses the encoded value and compares digests with
`hmac.compare_digest`. `needs_rehash` returns `True` for malformed hashes or
hashes below the current iteration, digest, or salt settings.

```python
from flowforge.identity import PasswordHasher, score_password

hasher = PasswordHasher(iterations=1000)
encoded = hasher.hash("CorrectHorse1!")
assert hasher.verify("CorrectHorse1!", encoded)
assert not hasher.verify("WrongPassword1!", encoded)
assert not hasher.needs_rehash(encoded)

strength = score_password("abcabcabcabc")
assert strength.score == 0
assert "repeated_pattern" in strength.feedback
```

`score_password` returns a frozen `StrengthResult(score, entropy_bits,
feedback)` with `score` in `0..4`. It estimates character-pool entropy,
applies penalties for repeated characters, sequential runs, and repeated
patterns, rejects a built-in common-password denylist, and returns feedback
codes such as `common_password`, `repeated_characters`,
`sequential_characters`, `repeated_pattern`, `add_length`, and
`add_uppercase`.

Password history is stored newest-first. `is_password_reused` checks a
candidate password against the last `history_size` hashes, and
`update_password_history` truncates history to the configured size.

## Sessions

`SessionManager` creates sessions with secure random identifiers by default
and accepts an injectable `token_factory`. Sessions have both a sliding idle
expiry (`session_ttl`) and an absolute lifetime cap (`absolute_ttl`).

```python
from datetime import timedelta

from flowforge.identity import FingerprintPolicy, SessionManager

manager = SessionManager(
    session_ttl=timedelta(minutes=30),
    absolute_ttl=timedelta(days=7),
    max_sessions_per_user=3,
    evict_oldest=True,
    fingerprint_policy=FingerprintPolicy.WARN,
)

session = manager.create_session("user-1", ip="203.0.113.5", user_agent="client")
touched = manager.touch(session.id, ip="203.0.113.5", user_agent="client")
assert touched.expires_at <= touched.absolute_expires_at

manager.revoke(session.id)
assert not manager.is_active(session.id)
```

Behavior:

- `touch` / `refresh` extends `expires_at` to
  `min(now + session_ttl, absolute_expires_at)` and updates `last_seen_at`.
- Expiry is half-open: a session is inactive at `now >= expires_at` or
  `now >= absolute_expires_at`.
- When the concurrent-session limit is reached, `evict_oldest=True` revokes
  the oldest active sessions first; otherwise `SessionLimitError` is raised.
- `revoke_all_for_user(user_id, except_session_id=...)` supports keeping the
  current session while revoking the rest.
- `list_active_sessions` excludes expired and revoked sessions.
  `prune_expired` removes expired and revoked records.
- `check_fingerprint` compares IP and user agent. `ALLOW` and `WARN` report
  mismatches without blocking; `REJECT` raises
  `SessionFingerprintMismatchError`. Missing stored or request values do not
  count as mismatches.

## Invitations

`InvitationService` returns the raw token once from `create_invitation` and
stores only its SHA-256 hash in `Invitation.token_hash`. The raw token is
hidden from `repr` and is never included in exported state.

```python
from datetime import timedelta

from flowforge.identity import InvitationService

invitations = InvitationService(resend_cooldown=timedelta(0))
issued = invitations.create_invitation(
    "bob@example.com",
    tenant_id="tenant-1",
    role="editor",
    invited_by="user-1",
)
resent = invitations.resend(issued.invitation.id)
assert resent.token != issued.token

accepted = invitations.accept(resent.token, email="bob@example.com")
assert accepted.status.value == "accepted"
```

Behavior:

- Acceptance verifies the token hash with `hmac.compare_digest`, checks
  status and expiry, enforces the normalized email when `email` is supplied,
  and marks the invitation accepted exactly once.
- Expired invitations are transitioned to `EXPIRED` and raise
  `InvitationExpiredError`; revoked invitations raise
  `InvitationRevokedError`; reuse raises `InvitationAlreadyAcceptedError`.
- `resend` rotates the token (invalidating the old token), extends expiry to
  `max(existing_expires_at, now + invitation_ttl)`, enforces a cooldown measured
  from creation or the last resend, and enforces `max_resends`.
- `list_pending(tenant_id)` returns only unexpired pending invitations for a
  tenant. `sweep_expired()` marks pending invitations past expiry as
  `EXPIRED`.

## TOTP MFA and backup codes

TOTP follows RFC 6238 with RFC 4226 dynamic truncation, implemented using
`hmac`, `hashlib`, and `base64`. SHA-1, SHA-256, and SHA-512 are supported.

```python
from flowforge.identity import MfaManager, totp_code

mfa = MfaManager()
setup = mfa.enroll("user-1", account_name="alice@example.com")

# Show setup.provisioning_uri and setup.backup_codes to the user once.
code = totp_code(setup.enrollment.secret)
mfa.confirm_enrollment("user-1", code)

assert mfa.verify_backup_code("user-1", setup.backup_codes[0])
```

Behavior:

- `generate_totp_secret` returns a base32 secret; `decode_totp_secret`
  accepts common spacing, hyphenation, case, and padding variations.
- `build_provisioning_uri` produces an `otpauth://totp/...` URI with
  `secret`, `issuer`, `algorithm`, `digits`, and `period` parameters.
- `verify_code` checks a configurable drift window and records the accepted
  time counter per user. Any code whose counter is less than or equal to the
  last accepted counter raises `InvalidMfaCodeError(reason="replayed")`.
- Backup codes are generated from an unambiguous alphabet, stored only as
  SHA-256 hashes, normalized on entry (case, spaces, hyphens), compared in
  constant time, and removed after a successful use.
- `disable` clears backup codes and replay state and disables MFA;
  `regenerate_backup_codes` replaces codes for an enabled enrollment.

## Lockout and authentication

`IdentityService.authenticate`:

- normalizes the email and runs a full PBKDF2 verification against a cached
  dummy hash for unknown users so timing does not reveal account existence;
- raises `UnknownUserError` (a subclass of `InvalidCredentialsError` with a
  generic message) for unknown users;
- increments `failed_login_count` on bad passwords and locks the account once
  `max_failed_logins` is reached;
- computes exponential lock duration
  `min(lockout_base * 2 ** (failures - max_failed_logins), lockout_max)`;
- treats the lock as expired at `now == locked_until`;
- resets failures on a successful login and opportunistically rehashes
  passwords that fail `needs_rehash`;
- rejects `DISABLED` and `PENDING` accounts with `AccountDisabledError`;
- requires a valid TOTP code when MFA is enabled (`MfaRequiredError` when
  omitted).

`change_password` verifies the current password, applies policy and history
checks, hashes the new password, and revokes all sessions except an optional
`keep_session_id`. `disable_user` revokes all sessions; `enable_user` restores
`ACTIVE` status and clears failure/lockout state.

## State export and import

`export_state()` returns JSON-serializable data with `schema_version: 1` and
`export_state_json()` returns a sorted JSON string.

```python
import json

state = service.export_state()
payload = json.dumps(state)

restored = IdentityService(clock=lambda: T0)
restored.import_state(payload)
assert restored.export_state() == state
```

`import_state` accepts a mapping, JSON string, or JSON bytes and validates
everything before mutating any store:

- schema version, required lists, duplicate users/emails, duplicate
  credentials, duplicate sessions, duplicate invitation ids and hashes, and
  duplicate MFA enrollments;
- password hash and password-history encodings, plus a credential for every
  user;
- references from sessions, MFA enrollments, and login attempts to existing
  users;
- invitation token hashes, MFA secrets, backup-code hashes, and timestamps.

Any failure raises `StateImportError` and leaves existing state unchanged.
`replace=False` merges imported state after checking conflicts for users,
credentials, sessions, invitations, and MFA enrollments.

Exported state contains password hashes, invitation token hashes, and backup
code hashes, never raw passwords, invitation tokens, or recovery codes. The
TOTP shared secret is necessarily present in MFA enrollment state because it
is required to verify future codes; protect exported state as sensitive
material and encrypt it at rest in production.

## Security notes

- Use the default PBKDF2 iteration count in production and raise it over
  time; `needs_rehash` plus login-time rehashing upgrades old hashes.
- Hash comparisons use `hmac.compare_digest`.
- Tokens and secrets come from `secrets` by default; inject deterministic
  factories only in tests.
- Lockout uses a half-open boundary and an exponential backoff capped at
  `lockout_max`. Consider adding IP-level rate limiting in front of
  authentication.
- Sessions enforce both idle and absolute lifetimes; use `REJECT` fingerprint
  binding only when clients have stable IPs and user agents.
- Invitations are single-use, hash-only at rest, rotate on resend, and are
  rate-limited per invitation.
- TOTP replay protection is monotonic per user; accepting a future-window code
  prevents that same code from being used again later.
- The built-in stores are in-memory, thread-safe with `RLock`, and intended
  for a single process. Production deployments should persist the exported
  structures behind transactional storage and encrypt TOTP secrets and
  session identifiers at rest.
