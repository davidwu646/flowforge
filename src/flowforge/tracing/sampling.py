"""Deterministic trace samplers."""

from __future__ import annotations

import math
from abc import ABC, abstractmethod
from collections.abc import Mapping
from typing import Any

from .errors import SamplingError
from .models import TraceId


class Sampler(ABC):
    """Interface implemented by all trace samplers."""

    @abstractmethod
    def should_sample(
        self,
        trace_id: TraceId,
        *,
        parent_sampled: bool | None = None,
        name: str | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> bool:
        """Decide whether a span with the supplied trace ID should be sampled."""


class AlwaysOnSampler(Sampler):
    """Sample every span."""

    def should_sample(
        self,
        trace_id: TraceId,
        *,
        parent_sampled: bool | None = None,
        name: str | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> bool:
        return True

    def __repr__(self) -> str:
        return "AlwaysOnSampler()"


class AlwaysOffSampler(Sampler):
    """Drop every span."""

    def should_sample(
        self,
        trace_id: TraceId,
        *,
        parent_sampled: bool | None = None,
        name: str | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> bool:
        return False

    def __repr__(self) -> str:
        return "AlwaysOffSampler()"


class ParentBasedSampler(Sampler):
    """Honor an upstream parent decision and delegate root spans to a sampler."""

    def __init__(
        self,
        root: Sampler | None = None,
        *,
        sampled_parent: bool | None = None,
        unsampled_parent: bool | None = None,
    ) -> None:
        if root is None:
            root = AlwaysOnSampler()
        if not isinstance(root, Sampler):
            raise SamplingError(
                "ParentBasedSampler.root must implement Sampler",
                details={"field": "root", "value_type": type(root).__name__},
            )
        if sampled_parent is not None and not isinstance(sampled_parent, bool):
            raise SamplingError("sampled_parent must be a boolean or None")
        if unsampled_parent is not None and not isinstance(unsampled_parent, bool):
            raise SamplingError("unsampled_parent must be a boolean or None")
        self._root = root
        self._sampled_parent = sampled_parent
        self._unsampled_parent = unsampled_parent

    @property
    def root(self) -> Sampler:
        return self._root

    def should_sample(
        self,
        trace_id: TraceId,
        *,
        parent_sampled: bool | None = None,
        name: str | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> bool:
        trace_id = TraceId(trace_id)
        if parent_sampled is True:
            return True if self._sampled_parent is None else self._sampled_parent
        if parent_sampled is False:
            return False if self._unsampled_parent is None else self._unsampled_parent
        return self._root.should_sample(
            trace_id,
            parent_sampled=parent_sampled,
            name=name,
            attributes=attributes,
        )

    def __repr__(self) -> str:
        return f"ParentBasedSampler(root={self._root!r})"


class TraceIdRatioSampler(Sampler):
    """Deterministically sample a fraction of trace IDs.

    Sampling compares the 128-bit trace ID integer against a fixed threshold,
    so the same trace ID always receives the same decision regardless of call
    order, process, or worker.
    """

    def __init__(self, ratio: float) -> None:
        if isinstance(ratio, bool) or not isinstance(ratio, (int, float)):
            raise SamplingError(
                "TraceIdRatioSampler.ratio must be a number",
                details={"field": "ratio", "value_type": type(ratio).__name__},
            )
        numeric_ratio = float(ratio)
        if not math.isfinite(numeric_ratio) or not 0.0 <= numeric_ratio <= 1.0:
            raise SamplingError(
                "TraceIdRatioSampler.ratio must be between 0.0 and 1.0",
                details={"field": "ratio", "value": repr(ratio)},
            )
        self._ratio = numeric_ratio
        self._threshold = int(numeric_ratio * (1 << 128))

    @property
    def ratio(self) -> float:
        return self._ratio

    @property
    def threshold(self) -> int:
        return self._threshold

    def should_sample(
        self,
        trace_id: TraceId,
        *,
        parent_sampled: bool | None = None,
        name: str | None = None,
        attributes: Mapping[str, Any] | None = None,
    ) -> bool:
        normalized_trace_id = TraceId(trace_id)
        if self._ratio <= 0.0:
            return False
        if self._ratio >= 1.0:
            return True
        return int(normalized_trace_id, 16) < self._threshold

    def __repr__(self) -> str:
        return f"TraceIdRatioSampler(ratio={self._ratio!r})"


AlwaysOn = AlwaysOnSampler
AlwaysOff = AlwaysOffSampler
ParentBased = ParentBasedSampler
TraceIdRatio = TraceIdRatioSampler


__all__ = [
    "AlwaysOff",
    "AlwaysOffSampler",
    "AlwaysOn",
    "AlwaysOnSampler",
    "ParentBased",
    "ParentBasedSampler",
    "Sampler",
    "TraceIdRatio",
    "TraceIdRatioSampler",
]
