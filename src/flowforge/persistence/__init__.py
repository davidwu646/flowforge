"""Persistence ports and adapters for FlowForge."""

from .errors import (
    DuplicateRecordError,
    PersistenceError,
    RecordNotFoundError,
    SecretNotFoundError,
    SecretResolutionError,
    SecretVaultError,
    VersionConflictError,
)
from .memory import (
    InMemoryOutbox,
    InMemoryOutboxStore,
    InMemoryRunRepository,
    InMemoryWorkflowRepository,
)
from .models import OutboxEvent
from .protocols import OutboxStore, RunRepository, SecretVault, WorkflowRepository
from .sqlite import (
    SQLiteDatabase,
    SQLiteOutbox,
    SQLiteOutboxStore,
    SQLiteRunRepository,
    SQLiteStore,
    SQLiteWorkflowRepository,
)
from .vault import (
    SECRET_REFERENCE_PREFIX,
    EnvSecretVault,
    InMemorySecretVault,
    resolve_config_secrets,
    resolve_secret_reference,
    resolve_secret_refs,
)

__all__ = [
    "DuplicateRecordError",
    "EnvSecretVault",
    "InMemoryOutbox",
    "InMemoryOutboxStore",
    "InMemoryRunRepository",
    "InMemorySecretVault",
    "InMemoryWorkflowRepository",
    "OutboxEvent",
    "OutboxStore",
    "PersistenceError",
    "RecordNotFoundError",
    "RunRepository",
    "SECRET_REFERENCE_PREFIX",
    "SQLiteDatabase",
    "SQLiteOutbox",
    "SQLiteOutboxStore",
    "SQLiteRunRepository",
    "SQLiteStore",
    "SQLiteWorkflowRepository",
    "SecretNotFoundError",
    "SecretResolutionError",
    "SecretVault",
    "SecretVaultError",
    "VersionConflictError",
    "WorkflowRepository",
    "resolve_config_secrets",
    "resolve_secret_reference",
    "resolve_secret_refs",
]
