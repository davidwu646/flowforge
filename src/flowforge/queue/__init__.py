"""Unified task queue abstraction with in-memory and Redis Streams adapters."""

from .errors import (
    DeadLetterNotFoundError,
    QueueBackendError,
    QueueError,
    QueueValidationError,
)
from .memory import InMemoryQueue
from .models import (
    DEFAULT_BASE_BACKOFF,
    DEFAULT_CONSUMER_GROUP,
    DEFAULT_IDEMPOTENCY_WINDOW,
    DEFAULT_MAX_ATTEMPTS,
    DEFAULT_MAX_BACKOFF,
    DEFAULT_QUEUE_NAME,
    DEFAULT_REDIS_STREAM,
    DEFAULT_VISIBILITY_TIMEOUT,
    MAX_ERROR_LENGTH,
    VISIBILITY_TIMEOUT_ERROR,
    ClaimedTask,
    ClockLike,
    DeadLetter,
    Duration,
    EnqueueResult,
    QueueTask,
)
from .protocol import RedisStreamsClient, TaskQueue
from .redis_adapter import RedisStreamsQueue, redis_streams_queue_from_url

__all__ = [
    "DEFAULT_BASE_BACKOFF",
    "DEFAULT_CONSUMER_GROUP",
    "DEFAULT_IDEMPOTENCY_WINDOW",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_MAX_BACKOFF",
    "DEFAULT_QUEUE_NAME",
    "DEFAULT_REDIS_STREAM",
    "DEFAULT_VISIBILITY_TIMEOUT",
    "MAX_ERROR_LENGTH",
    "VISIBILITY_TIMEOUT_ERROR",
    "ClaimedTask",
    "ClockLike",
    "DeadLetter",
    "DeadLetterNotFoundError",
    "Duration",
    "EnqueueResult",
    "InMemoryQueue",
    "QueueBackendError",
    "QueueError",
    "QueueTask",
    "QueueValidationError",
    "RedisStreamsClient",
    "RedisStreamsQueue",
    "TaskQueue",
    "redis_streams_queue_from_url",
]
