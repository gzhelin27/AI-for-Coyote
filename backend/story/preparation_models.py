"""Intent-only preparation records and a shared, cancellable request budget."""

import asyncio
import time
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import TYPE_CHECKING, Literal

from backend.timeline.models import DirectiveMode

if TYPE_CHECKING:
    from .planner import ValidatedChapterPlan


@dataclass(frozen=True, slots=True)
class ChannelIntent:
    mode: DirectiveMode
    base_strength: int | None = None


@dataclass(frozen=True, slots=True)
class SceneIntent:
    scene_id: str
    channels: Mapping[str, ChannelIntent]
    event_type: Literal["combat", "attacked"] | None = None

    def __post_init__(self):
        object.__setattr__(self, "channels", MappingProxyType(dict(self.channels)))


@dataclass(frozen=True, slots=True)
class PreparedBatch:
    start: int
    end: int
    request_sha256: str
    intents: tuple[SceneIntent, ...]


@dataclass(frozen=True, slots=True)
class BatchRequest:
    content: str
    request_sha256: str


@dataclass(frozen=True, slots=True)
class BatchPhase:
    start: int
    end: int
    phase: Literal["requesting", "retrying", "splitting"]
    attempt: int


class PreparationError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class PreparationBudget:
    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
                 max_requests: int = 200, max_seconds: float = 3600,
                 request_timeout_s: float = 120):
        self.clock = clock
        self.sleep = sleep
        self.max_requests = max_requests
        self.request_timeout_s = request_timeout_s
        self.started_at = clock()
        self.deadline = self.started_at + max_seconds
        self.requests = 0

    def remaining(self) -> float:
        return max(0.0, self.deadline - self.clock())

    def before_request(self) -> float:
        remaining = self.remaining()
        if self.requests >= self.max_requests or remaining <= 0:
            raise PreparationError("preparation_budget_exhausted") from None
        self.requests += 1
        return min(self.request_timeout_s, remaining)

    async def wait_retry(self, attempt: int, retry_after_s: float | None) -> None:
        delay = (1.0, 3.0)[attempt - 1] if retry_after_s is None else retry_after_s
        if retry_after_s is not None and (delay > 30 or delay >= self.remaining()):
            raise PreparationError("preparation_retry_later") from None
        if delay >= self.remaining():
            raise PreparationError("preparation_budget_exhausted") from None
        await self.sleep(delay)


@dataclass(frozen=True, slots=True)
class PreparationProgress:
    task_id: str | None
    source_id: str | None
    generation: int
    start_revision: int
    status: Literal['missing', 'preparing', 'validating', 'cancelling', 'cancelled', 'failed', 'ready']
    total_chapters: int
    completed_chapters: int
    total_units: int
    saved_units: int
    current_chapter_index: int | None
    batch_start: int | None
    batch_end: int | None
    phase: Literal['idle', 'requesting', 'retrying', 'splitting', 'validating']
    attempt: int
    error_code: str | None
    adjustments_path: str | None = None
    adjustments_error: str | None = None
    adjusted_units: int = 0


@dataclass(frozen=True, slots=True)
class PreparedBook:
    fingerprint: str
    plans: Mapping[str, 'ValidatedChapterPlan']
    local_identities: Mapping[str, str]
    file_hashes: Mapping[str, str]
    original_plans: Mapping[str, 'ValidatedChapterPlan'] | None = None
    adjusted_units: int = 0

    def __post_init__(self):
        if self.original_plans is not None:
            object.__setattr__(self, 'original_plans', MappingProxyType(dict(self.original_plans)))
        for name in ('plans', 'local_identities', 'file_hashes'):
            object.__setattr__(self, name, MappingProxyType(dict(getattr(self, name))))
