"""Consent purpose registry, grant/withdraw history, checks, and receipts."""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Any

from ._common import (
    canonical_json,
    coerce_enum,
    ensure_utc,
    format_utc,
    parse_utc,
    utc_now,
)
from .errors import (
    ConsentValidationError,
    PrivacySerializationError,
    PrivacyValidationError,
    UnknownPurposeError,
)

ConsentClock = Callable[[], datetime]


class LawfulBasis(StrEnum):
    """Recognized lawful bases for processing personal data."""

    CONSENT = "consent"
    CONTRACT = "contract"
    LEGAL_OBLIGATION = "legal_obligation"
    VITAL_INTERESTS = "vital_interests"
    PUBLIC_TASK = "public_task"
    LEGITIMATE_INTERESTS = "legitimate_interests"


class ConsentAction(StrEnum):
    """Actions recorded in consent history."""

    GRANT = "grant"
    WITHDRAW = "withdraw"


def _consent_text(value: object, *, field_name: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConsentValidationError(
            f"{field_name} must be a non-empty string",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _consent_bool(value: object, *, field_name: str) -> bool:
    if not isinstance(value, bool):
        raise ConsentValidationError(
            f"{field_name} must be a boolean",
            details={"field": field_name, "value_type": type(value).__name__},
        )
    return value


def _consent_utc(value: object, *, field_name: str) -> datetime:
    try:
        return ensure_utc(value, field_name=field_name)  # type: ignore[arg-type]
    except PrivacyValidationError as exc:
        raise ConsentValidationError(
            f"{field_name} must be a datetime",
            details={"field": field_name, "value_type": type(value).__name__},
        ) from exc


@dataclass(frozen=True, slots=True)
class Purpose:
    """A registered consent purpose."""

    id: str
    description: str
    lawful_basis: LawfulBasis
    required: bool = False

    def __post_init__(self) -> None:
        _consent_text(self.id, field_name="id")
        _consent_text(self.description, field_name="description")
        basis = coerce_enum(
            LawfulBasis,
            self.lawful_basis,
            field_name="lawful_basis",
            error_type=ConsentValidationError,
        )
        object.__setattr__(self, "lawful_basis", basis)
        _consent_bool(self.required, field_name="required")

    def to_dict(self) -> dict[str, Any]:
        """Serialize the purpose to JSON-compatible primitives."""

        return {
            "id": self.id,
            "description": self.description,
            "lawful_basis": self.lawful_basis.value,
            "required": self.required,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> Purpose:
        """Deserialize a purpose from state data."""

        if not isinstance(data, Mapping):
            raise PrivacySerializationError(
                "Consent purpose must be a mapping",
                field="purposes",
                value=type(data).__name__,
            )
        try:
            return cls(
                id=data["id"],
                description=data["description"],
                lawful_basis=data["lawful_basis"],
                required=data.get("required", False),
            )
        except KeyError as exc:
            raise PrivacySerializationError(
                f"Consent purpose is missing field {exc.args[0]!r}",
                field="purposes",
            ) from exc
        except ConsentValidationError as exc:
            raise PrivacySerializationError(
                "Invalid consent purpose in state",
                field="purposes",
                details={"reason": str(exc)},
            ) from exc


@dataclass(frozen=True, slots=True)
class ConsentEvent:
    """One immutable grant or withdrawal event."""

    subject_id: str
    purpose_id: str
    action: ConsentAction
    at: datetime
    source: str

    def __post_init__(self) -> None:
        _consent_text(self.subject_id, field_name="subject_id")
        _consent_text(self.purpose_id, field_name="purpose_id")
        _consent_text(self.source, field_name="source")
        action = coerce_enum(
            ConsentAction,
            self.action,
            field_name="action",
            error_type=ConsentValidationError,
        )
        object.__setattr__(self, "action", action)
        object.__setattr__(self, "at", _consent_utc(self.at, field_name="at"))

    @property
    def granted(self) -> bool:
        """Whether this event grants consent."""

        return self.action is ConsentAction.GRANT

    def to_dict(self) -> dict[str, Any]:
        """Serialize the event to JSON-compatible primitives."""

        return {
            "subject_id": self.subject_id,
            "purpose_id": self.purpose_id,
            "action": self.action.value,
            "granted": self.granted,
            "at": format_utc(self.at, field_name="at"),
            "source": self.source,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> ConsentEvent:
        """Deserialize a consent event from state data."""

        if not isinstance(data, Mapping):
            raise PrivacySerializationError(
                "Consent event must be a mapping",
                field="history",
                value=type(data).__name__,
            )
        try:
            if "action" in data:
                action: Any = data["action"]
            elif "granted" in data:
                action = ConsentAction.GRANT if data["granted"] else ConsentAction.WITHDRAW
            else:
                raise PrivacySerializationError(
                    "Consent event is missing action",
                    field="history",
                )
            return cls(
                subject_id=data["subject_id"],
                purpose_id=data["purpose_id"],
                action=action,
                at=parse_utc(data["at"], field_name="at"),
                source=data["source"],
            )
        except KeyError as exc:
            raise PrivacySerializationError(
                f"Consent event is missing field {exc.args[0]!r}",
                field="history",
            ) from exc
        except (ConsentValidationError, PrivacyValidationError) as exc:
            if isinstance(exc, PrivacySerializationError):
                raise
            raise PrivacySerializationError(
                "Invalid consent event in state",
                field="history",
                details={"reason": str(exc)},
            ) from exc


@dataclass(frozen=True, slots=True)
class ConsentState:
    """Current consent state for one subject and purpose."""

    subject_id: str
    purpose_id: str
    granted: bool
    updated_at: datetime | None
    source: str | None
    required: bool
    lawful_basis: LawfulBasis
    description: str

    def __post_init__(self) -> None:
        _consent_text(self.subject_id, field_name="subject_id")
        _consent_text(self.purpose_id, field_name="purpose_id")
        _consent_bool(self.granted, field_name="granted")
        _consent_bool(self.required, field_name="required")
        if self.updated_at is not None:
            object.__setattr__(
                self,
                "updated_at",
                _consent_utc(self.updated_at, field_name="updated_at"),
            )
        basis = coerce_enum(
            LawfulBasis,
            self.lawful_basis,
            field_name="lawful_basis",
            error_type=ConsentValidationError,
        )
        object.__setattr__(self, "lawful_basis", basis)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the current state to JSON-compatible primitives."""

        return {
            "subject_id": self.subject_id,
            "purpose_id": self.purpose_id,
            "granted": self.granted,
            "updated_at": (
                None
                if self.updated_at is None
                else format_utc(self.updated_at, field_name="updated_at")
            ),
            "source": self.source,
            "required": self.required,
            "lawful_basis": self.lawful_basis.value,
            "description": self.description,
        }


@dataclass(frozen=True, slots=True)
class ConsentReceipt:
    """Exportable consent receipt for one subject."""

    id: str
    subject_id: str
    generated_at: datetime
    states: tuple[ConsentState, ...]
    history: tuple[ConsentEvent, ...]

    def __post_init__(self) -> None:
        _consent_text(self.id, field_name="id")
        _consent_text(self.subject_id, field_name="subject_id")
        object.__setattr__(self, "generated_at", _consent_utc(self.generated_at, field_name="generated_at"))
        object.__setattr__(self, "states", tuple(self.states))
        object.__setattr__(self, "history", tuple(self.history))

    @property
    def current_states(self) -> tuple[ConsentState, ...]:
        """Alias for :attr:`states`."""

        return self.states

    def to_dict(self) -> dict[str, Any]:
        """Serialize the receipt to JSON-compatible primitives."""

        return {
            "id": self.id,
            "subject_id": self.subject_id,
            "generated_at": format_utc(self.generated_at, field_name="generated_at"),
            "purposes": [state.to_dict() for state in self.states],
            "history": [event.to_dict() for event in self.history],
        }

    def to_json(self) -> str:
        """Serialize the receipt as deterministic JSON."""

        return canonical_json(self.to_dict())


class ConsentManager:
    """In-memory consent registry with append-only history."""

    def __init__(
        self,
        purposes: Iterable[Purpose] | Purpose = (),
        *,
        clock: ConsentClock | None = None,
    ) -> None:
        if clock is not None and not callable(clock):
            raise ConsentValidationError(
                "clock must be callable",
                details={"field": "clock", "value_type": type(clock).__name__},
            )
        self._clock: ConsentClock = clock or utc_now
        self._purposes: dict[str, Purpose] = {}
        self._history: list[ConsentEvent] = []
        self._current: dict[tuple[str, str], ConsentEvent] = {}
        if isinstance(purposes, Purpose):
            self.register_purpose(purposes)
        else:
            for purpose in purposes:
                self.register_purpose(purpose)

    @property
    def purposes(self) -> tuple[Purpose, ...]:
        """Return registered purposes in registration order."""

        return tuple(self._purposes.values())

    def register_purpose(self, purpose: Purpose) -> Purpose:
        """Register a consent purpose under a unique ID."""

        if not isinstance(purpose, Purpose):
            raise ConsentValidationError(
                "purpose must be a Purpose",
                details={"field": "purpose", "value_type": type(purpose).__name__},
            )
        if purpose.id in self._purposes:
            raise ConsentValidationError(
                f"Consent purpose {purpose.id!r} is already registered",
                details={"field": "id", "purpose_id": purpose.id, "reason": "duplicate_purpose"},
            )
        self._purposes[purpose.id] = purpose
        return purpose

    def get_purpose(self, purpose_id: str) -> Purpose:
        """Return a registered purpose or raise :class:`UnknownPurposeError`."""

        _consent_text(purpose_id, field_name="purpose_id")
        purpose = self._purposes.get(purpose_id)
        if purpose is None:
            raise UnknownPurposeError(purpose_id, operation="get_purpose")
        return purpose

    def _resolve_at(self, at: datetime | None) -> datetime:
        if at is None:
            return _consent_utc(self._clock(), field_name="clock")
        return _consent_utc(at, field_name="at")

    def _append(self, event: ConsentEvent) -> ConsentEvent:
        self._history.append(event)
        self._current[(event.subject_id, event.purpose_id)] = event
        return event

    def grant(
        self,
        subject_id: str,
        purpose_id: str,
        *,
        source: str = "api",
        at: datetime | None = None,
    ) -> ConsentEvent:
        """Record consent grant for a subject and purpose."""

        _consent_text(subject_id, field_name="subject_id")
        _consent_text(source, field_name="source")
        purpose = self.get_purpose(purpose_id)
        event = ConsentEvent(
            subject_id=subject_id,
            purpose_id=purpose.id,
            action=ConsentAction.GRANT,
            at=self._resolve_at(at),
            source=source,
        )
        return self._append(event)

    def withdraw(
        self,
        subject_id: str,
        purpose_id: str,
        *,
        source: str = "api",
        at: datetime | None = None,
    ) -> ConsentEvent:
        """Record consent withdrawal without deleting prior history."""

        _consent_text(subject_id, field_name="subject_id")
        _consent_text(source, field_name="source")
        purpose = self.get_purpose(purpose_id)
        event = ConsentEvent(
            subject_id=subject_id,
            purpose_id=purpose.id,
            action=ConsentAction.WITHDRAW,
            at=self._resolve_at(at),
            source=source,
        )
        return self._append(event)

    def current_state(self, subject_id: str, purpose_id: str) -> ConsentState:
        """Return current consent state, defaulting to not granted."""

        _consent_text(subject_id, field_name="subject_id")
        purpose = self.get_purpose(purpose_id)
        event = self._current.get((subject_id, purpose.id))
        return ConsentState(
            subject_id=subject_id,
            purpose_id=purpose.id,
            granted=False if event is None else event.granted,
            updated_at=None if event is None else event.at,
            source=None if event is None else event.source,
            required=purpose.required,
            lawful_basis=purpose.lawful_basis,
            description=purpose.description,
        )

    def current_states(self, subject_id: str) -> tuple[ConsentState, ...]:
        """Return current state for every registered purpose."""

        _consent_text(subject_id, field_name="subject_id")
        return tuple(
            self.current_state(subject_id, purpose.id)
            for purpose in self._purposes.values()
        )

    def has_consent(
        self,
        subject_id: str,
        purpose_id: str | None = None,
        *,
        include_optional: bool = False,
    ) -> bool:
        """Check one purpose, or all required purposes when omitted."""

        _consent_text(subject_id, field_name="subject_id")
        _consent_bool(include_optional, field_name="include_optional")
        if purpose_id is not None:
            return self.current_state(subject_id, purpose_id).granted
        targets = (
            tuple(self._purposes.values())
            if include_optional
            else tuple(purpose for purpose in self._purposes.values() if purpose.required)
        )
        return all(
            self.current_state(subject_id, purpose.id).granted
            for purpose in targets
        )

    def history(
        self,
        subject_id: str | None = None,
        purpose_id: str | None = None,
    ) -> tuple[ConsentEvent, ...]:
        """Return matching consent events in chronological order."""

        if subject_id is not None:
            _consent_text(subject_id, field_name="subject_id")
        if purpose_id is not None:
            self.get_purpose(purpose_id)
        events = [
            event
            for event in self._history
            if (subject_id is None or event.subject_id == subject_id)
            and (purpose_id is None or event.purpose_id == purpose_id)
        ]
        return tuple(sorted(events, key=lambda event: event.at))

    def export_receipt(self, subject_id: str) -> ConsentReceipt:
        """Build a JSON-serializable consent receipt for *subject_id*."""

        _consent_text(subject_id, field_name="subject_id")
        return ConsentReceipt(
            id=uuid.uuid4().hex,
            subject_id=subject_id,
            generated_at=self._resolve_at(None),
            states=self.current_states(subject_id),
            history=self.history(subject_id),
        )

    def export_state(self) -> dict[str, Any]:
        """Export purposes and append-only history for state round-trips."""

        return {
            "purposes": [purpose.to_dict() for purpose in self._purposes.values()],
            "history": [event.to_dict() for event in self._history],
        }

    def import_state(self, state: Mapping[str, Any] | str) -> None:
        """Atomically replace purposes and history from exported state."""

        if isinstance(state, str):
            try:
                payload: Any = json.loads(state)
            except json.JSONDecodeError as exc:
                raise PrivacySerializationError(
                    "Consent state is not valid JSON",
                    field="consents",
                ) from exc
        else:
            payload = state
        if not isinstance(payload, Mapping):
            raise PrivacySerializationError(
                "Consent state must be a mapping",
                field="consents",
                value=type(payload).__name__,
            )
        raw_purposes = payload.get("purposes", [])
        raw_history = payload.get("history", [])
        if not isinstance(raw_purposes, list) or not isinstance(raw_history, list):
            raise PrivacySerializationError(
                "Consent state purposes and history must be lists",
                field="consents",
            )
        purposes: dict[str, Purpose] = {}
        for raw_purpose in raw_purposes:
            purpose = Purpose.from_dict(raw_purpose)
            if purpose.id in purposes:
                raise PrivacySerializationError(
                    f"Duplicate consent purpose id {purpose.id!r}",
                    field="purposes",
                    value=purpose.id,
                )
            purposes[purpose.id] = purpose
        history: list[ConsentEvent] = []
        current: dict[tuple[str, str], ConsentEvent] = {}
        for raw_event in raw_history:
            event = ConsentEvent.from_dict(raw_event)
            if event.purpose_id not in purposes:
                raise PrivacySerializationError(
                    f"Consent event references unknown purpose {event.purpose_id!r}",
                    field="history",
                    value=event.purpose_id,
                )
            history.append(event)
            current[(event.subject_id, event.purpose_id)] = event
        self._purposes = purposes
        self._history = history
        self._current = current
