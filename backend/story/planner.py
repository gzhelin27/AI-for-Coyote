"""Pure, all-or-nothing planning for one faithful story chapter."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, replace
import hashlib
import json
import math
import random
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, Literal

from backend.timeline.models import CycleGapPolicy, DirectiveMode, PlotEvent
from backend.timeline.randomizer import TimelineResolver
from backend.llm import StructuredResponseError

from . import intent_identity as identity
from .models import ImportedStory, StoryChapter, StoryMap, StoryScene
from .preparation_models import (
    BatchPhase, BatchRequest, ChannelIntent as _ChannelIntent,
    SceneIntent as _SceneIntent, PreparedBatch, PreparationBudget, PreparationError,
)


_CHANNELS = ("A", "B")
_SPEEDS = ("slow", "standard", "fast")
_MAX_CANONICAL_REQUEST_BYTES = 128 * 1024 * 1024
_PLANNER_BATCH_SIZE = 20
_EVENT_TARGET_FLOORS = {"combat": 10, "attacked": 20}
_SYSTEM_PROMPT = """\
You are a faithful chapter device-intent planner. Use only the supplied selected
chapter text and its ordered scene metadata. Return exactly one JSON object whose
`scenes` array has exactly one entry per supplied scene in the same order. Each
entry must use exactly this nested shape (with the appropriate directives):
{"scene_id":"SUPPLIED_ID","channels":{"A":{"mode":"set","base_strength":20},"B":{"mode":"stop"}}}.
请求中 `capabilities.A.location` 和 `capabilities.B.location` 的位置字符串具有权威性，必须遵守。
左胸仅使用 A。右胸仅使用 B。双侧或未区分左右的胸部使用 A 和 B。
其他 NSFW 情节默认同时使用 A 和 B。除下述通用战斗事件外，非 NSFW 情节停止两个通道。
波形选择和强度抖动仅由 seeded runtime resolver 决定；模型不得选择或决定它们。
A directive is exactly one of: {"mode":"keep"}, {"mode":"stop"}, or
{"mode":"set","base_strength":INTEGER}. Do not choose a waveform; waveform
selection and strength jitter belong exclusively to the seeded runtime resolver.
Both channels start stopped unless preceding_scene supplies their effective state.
keep only preserves a channel's existing output; it never activates a stopped
channel. stop clears that channel. set is the only operation that activates or
changes output. When a scene calls for an active channel, use set with a positive
integer base_strength no greater than that channel's capabilities effective_cap;
keep is permitted only when that channel is already active at the desired level.
If its effective_cap is zero, stop that channel. Stop channels excluded by the
scene's routing. Except for the generic combat events below, non-NSFW scenes stop both channels; an entirely non-NSFW chapter
may correctly contain only stops. The shape example is not a scene classification.
Its strength 20 is illustrative, not a fixed target: choose strength according to
the scene's intensity within each channel's effective cap, including caps below 20.
Preserve the source plot, scene coverage, and scene order without invention.
Generic combat feedback is also supported independently of other scene categories.
When the protagonist is actively fighting, include "event_type":"combat" at the
scene-entry level. When the protagonist is being attacked or struck, include
"event_type":"attacked" instead; attacked takes precedence over combat.
Do not tag threats, hypothetical attacks, recollections, or attacks involving only
other characters. For all other scenes omit event_type entirely.
For these two event types, use set for A and B with positive effective caps, and
stop for a zero cap. Local rules enforce combat target >=10 and attacked target
>=20, limited by the effective cap; preserve stronger scene-appropriate targets.
The local rules never override an explicit stop or bypass device safety checks.
"""


class ChapterPlanError(RuntimeError):
    """A chapter could not be completely planned and dry-validated."""


class ChapterPlanSafetyError(ChapterPlanError):
    """Current safety settings rejected a resolved chapter action."""

    public_code = "chapter_plan_safety_rejected"


@dataclass(frozen=True, slots=True)
class ChapterTimelineRequest:
    """A frame-free request ready for the existing timeline/session adapter."""

    plot_events: tuple[PlotEvent, ...]
    chapter_duration_ms: int
    cycle_gap_policy: CycleGapPolicy

    def __post_init__(self) -> None:
        if not isinstance(self.plot_events, tuple) or not self.plot_events:
            raise ValueError("plot_events must be a non-empty tuple")
        if not all(isinstance(event, PlotEvent) for event in self.plot_events):
            raise ValueError("plot_events must contain PlotEvent values")
        if (
            isinstance(self.chapter_duration_ms, bool)
            or not isinstance(self.chapter_duration_ms, int)
            or self.chapter_duration_ms <= 0
        ):
            raise ValueError("chapter_duration_ms must be positive")
        if not isinstance(self.cycle_gap_policy, CycleGapPolicy):
            raise TypeError("cycle_gap_policy must be a CycleGapPolicy")

    @property
    def duration_ms(self) -> int:
        return self.chapter_duration_ms


@dataclass(frozen=True, slots=True)
class ValidatedChapterPlan:
    """Complete chapter identity, resolved events, timing, and dry request."""

    source_hash: str
    chapter_id: str
    speed: Literal["slow", "standard", "fast"]
    seed: int
    plot_events: tuple[PlotEvent, ...]
    chapter_duration_ms: int
    timeline_request: ChapterTimelineRequest

    def __post_init__(self) -> None:
        if not isinstance(self.source_hash, str) or not self.source_hash:
            raise ValueError("source_hash must be non-empty")
        if not isinstance(self.chapter_id, str) or not self.chapter_id:
            raise ValueError("chapter_id must be non-empty")
        if self.speed not in _SPEEDS:
            raise ValueError("speed must be slow, standard, or fast")
        if isinstance(self.seed, bool) or not isinstance(self.seed, int):
            raise ValueError("seed must be an integer")
        if self.plot_events != self.timeline_request.plot_events:
            raise ValueError("timeline request must contain the resolved plot events")
        if self.chapter_duration_ms != self.timeline_request.chapter_duration_ms:
            raise ValueError("timeline request must contain the chapter duration")

    @property
    def duration_ms(self) -> int:
        return self.chapter_duration_ms

    @property
    def timeline(self) -> ChapterTimelineRequest:
        return self.timeline_request


@dataclass(frozen=True, slots=True)
class _IntentCacheKey:
    source_hash: str
    chapter_id: str
    request_fingerprint: str
    model_identity: str
    prompt_version: str
    dlc_version: str
    waveform_capabilities: tuple[str, ...]
    caps: tuple[tuple[str, int], ...]


class ChapterPlanner:
    """Plan one selected chapter without creating playback or device objects."""

    def __init__(
        self,
        client: Any,
        *,
        waveform_registry: Mapping[str, object],
        effective_caps: Mapping[str, int],
        channel_locations: Mapping[str, str],
        reading_speed_cpm: Mapping[str, int | float],
        cycle_gap_policy: CycleGapPolicy,
        safety_adapter: Any,
        model_identity: str,
        prompt_version: str,
        dlc_version: str,
        strength_jitter: int = 4,
    ) -> None:
        if not hasattr(client, "complete_json"):
            raise TypeError("client must provide complete_json")
        if not isinstance(waveform_registry, Mapping):
            raise TypeError("waveform_registry must be a mapping")
        waveforms = tuple(sorted(waveform_registry))
        if not waveforms or not all(
            isinstance(name, str) and name.strip() for name in waveforms
        ):
            raise ValueError("waveform_registry must contain named waveforms")
        if not isinstance(effective_caps, Mapping) or set(effective_caps) != set(_CHANNELS):
            raise ValueError("effective_caps must provide exactly A and B")
        caps: dict[str, int] = {}
        for channel in _CHANNELS:
            cap = effective_caps[channel]
            if isinstance(cap, bool) or not isinstance(cap, int) or not 0 <= cap <= 200:
                raise ValueError("effective caps must be integer strengths in 0..200")
            caps[channel] = cap
        if not isinstance(channel_locations, Mapping) or set(channel_locations) != set(_CHANNELS):
            raise ValueError("channel_locations must provide exactly A and B")
        locations: dict[str, str] = {}
        for channel in _CHANNELS:
            location = channel_locations[channel]
            if not isinstance(location, str) or not location.strip():
                raise ValueError("channel locations must be non-empty strings")
            locations[channel] = location.strip()
        if not isinstance(reading_speed_cpm, Mapping) or set(reading_speed_cpm) != set(_SPEEDS):
            raise ValueError("reading_speed_cpm must provide slow, standard, and fast")
        speeds: dict[str, float] = {}
        for speed in _SPEEDS:
            value = reading_speed_cpm[speed]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(value)
                or value <= 0
            ):
                raise ValueError("reading speeds must be positive finite numbers")
            speeds[speed] = float(value)
        if not speeds["slow"] < speeds["standard"] < speeds["fast"]:
            raise ValueError("reading speeds must increase from slow to fast")
        if not isinstance(cycle_gap_policy, CycleGapPolicy):
            raise TypeError("cycle_gap_policy must be a CycleGapPolicy")
        if not hasattr(safety_adapter, "validate"):
            raise TypeError("safety_adapter must provide validate(action)")
        identities = {
            "model_identity": model_identity,
            "prompt_version": prompt_version,
            "dlc_version": dlc_version,
        }
        for name, value in identities.items():
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")
        client_model = getattr(client, "model", model_identity)
        if (
            not isinstance(client_model, str)
            or client_model.strip() != model_identity.strip()
        ):
            raise ValueError("model identity does not match the structured client")
        if (
            isinstance(strength_jitter, bool)
            or not isinstance(strength_jitter, int)
            or strength_jitter != 4
        ):
            raise ValueError("strength_jitter must remain 4")

        self._client = client
        self._waveforms = waveforms
        self._waveform_registry = waveform_registry
        self._caps = caps
        self._locations = locations
        self._speeds = speeds
        self._policy = cycle_gap_policy
        self._safety = safety_adapter
        self._model_identity = model_identity.strip()
        self._prompt_version = prompt_version.strip()
        self._dlc_version = dlc_version.strip()
        self._strength_jitter = strength_jitter
        self._intent_cache: dict[_IntentCacheKey, tuple[_SceneIntent, ...]] = {}
        self._intent_flights: dict[
            _IntentCacheKey, asyncio.Task[tuple[_SceneIntent, ...]]
        ] = {}
        self._intent_lock = asyncio.Lock()

    def _capability_document(self) -> dict[str, object]:
        return {channel: {"modes": ["keep", "set", "stop"],
                          "set_fields": ["base_strength"],
                          "effective_cap": self._caps[channel],
                          "location": self._locations[channel]}
                for channel in _CHANNELS}

    def intent_identity_inputs(self, *, legacy_waveforms: bool = False) -> dict[str, object]:
        inputs = {
            "system_prompt_sha256": hashlib.sha256(_SYSTEM_PROMPT.encode("utf-8")).hexdigest(),
            "planning_prompt_version": identity.PLANNING_PROMPT_VERSION,
            "prompt_version": self._prompt_version,
            "request_schema_version": identity.REQUEST_SCHEMA_VERSION,
            "response_schema_version": identity.RESPONSE_SCHEMA_VERSION,
            "routing_version": identity.ROUTING_VERSION,
            "preceding_state_version": identity.PRECEDING_STATE_VERSION,
            "batch_policy_version": identity.BATCH_POLICY_VERSION,
            "client": self._client.structured_identity(max_tokens=12000),
            "capabilities": self._capability_document(),
            "dlc_version": self._dlc_version,
            "waveform_capability_version": identity.WAVEFORM_CAPABILITY_VERSION,
        }
        if legacy_waveforms:
            inputs["waveforms_sha256"] = identity.canonical_sha256(dict(self._waveform_registry))
        return inputs

    def local_identity(self, *, seed: int, speed: str) -> str:
        if type(seed) is not int or speed not in _SPEEDS:
            raise ValueError("preparation local settings are invalid")
        return identity.canonical_sha256({
            "seed": seed, "speed": speed, "reading_speed_cpm": self._speeds,
            "resolver_version": identity.RESOLVER_VERSION,
            "strength_jitter": self._strength_jitter,
            "cycle_gap_policy": self._policy.to_dict(),
            "waveforms": dict(self._waveform_registry),
        })

    async def plan(
        self,
        story: ImportedStory,
        story_map: StoryMap,
        chapter_id: str,
        *,
        speed: Literal["slow", "standard", "fast"],
        seed: int,
    ) -> ValidatedChapterPlan:
        chapter = self._select_chapter(story, story_map, chapter_id, speed, seed)
        intents = await self._cached_intents(story, story_map, chapter)
        return self.resolve_intents(story, story_map, chapter_id, intents, speed=speed, seed=seed)

    def resolve_intents(
        self, story: ImportedStory, story_map: StoryMap, chapter_id: str,
        intents: tuple[_SceneIntent, ...], *,
        speed: Literal["slow", "standard", "fast"], seed: int,
    ) -> ValidatedChapterPlan:
        chapter = self._select_chapter(story, story_map, chapter_id, speed, seed)
        offsets, duration_ms = self._scene_timing(chapter, story.text, speed)
        if len(intents) != len(chapter.scenes) or len(offsets) != len(chapter.scenes):
            raise ChapterPlanError("chapter plan internal scene count mismatch")
        self._validate_intent_records(intents, chapter.scenes)
        resolver = TimelineResolver(
            strength_jitter=self._strength_jitter,
            session_seed=seed,
        )
        events: list[PlotEvent] = []
        effective = {ch: _ChannelIntent(DirectiveMode.STOP) for ch in _CHANNELS}
        for index, scene in enumerate(chapter.scenes):
            intent = self._apply_event_targets(intents[index], effective)
            offset_ms = offsets[index]
            actions = self._resolver_actions(intent)
            try:
                event = resolver.resolve_plot_event(
                    actions=actions,
                    current={"A": 0, "B": 0},
                    caps=self._caps,
                    enabled={"A": True, "B": True},
                    presets=self._waveforms,
                    event_id=f"{chapter.id}-evt-{index + 1:04d}",
                    scene_id=scene.id,
                    offset_ms=offset_ms,
                )
            except Exception as exc:
                raise ChapterPlanError(
                    f"chapter plan resolution failed for {scene.id}"
                ) from exc
            # Jitter must not move a tagged target below its cap-limited floor.
            floor = _EVENT_TARGET_FLOORS.get(intent.event_type, 0)
            event = replace(event, channels={ch: (
                replace(directive, resolved_strength=max(
                    directive.resolved_strength, min(floor, self._caps[ch])))
                if directive.mode is DirectiveMode.SET else directive
            ) for ch, directive in event.channels.items()})
            self._dry_validate_event(event)
            events.append(event)
            for ch, directive in event.channels.items():
                if directive.mode is not DirectiveMode.KEEP:
                    effective[ch] = _ChannelIntent(directive.mode, directive.resolved_strength)

        resolved_events = tuple(events)
        timeline_request = ChapterTimelineRequest(
            plot_events=resolved_events,
            chapter_duration_ms=duration_ms,
            cycle_gap_policy=self._policy,
        )
        return ValidatedChapterPlan(
            source_hash=story.source_sha256,
            chapter_id=chapter.id,
            speed=speed,
            seed=seed,
            plot_events=resolved_events,
            chapter_duration_ms=duration_ms,
            timeline_request=timeline_request,
        )

    def cancel_pending(self) -> tuple[asyncio.Task[tuple[_SceneIntent, ...]], ...]:
        """Cancel model flights owned by this planner without awaiting them."""

        pending = tuple(
            task for task in self._intent_flights.values() if not task.done()
        )
        for task in pending:
            task.cancel()
        return pending

    async def _cached_intents(
        self,
        story: ImportedStory,
        story_map: StoryMap,
        chapter: StoryChapter,
    ) -> tuple[_SceneIntent, ...]:
        client_model = getattr(self._client, "model", self._model_identity)
        if (
            not isinstance(client_model, str)
            or client_model.strip() != self._model_identity
        ):
            raise ChapterPlanError("chapter planner model identity changed")
        # This legacy in-memory key must not enforce the transport size limit:
        # prepare_intents owns splitting. Stream single-scene documents into it.
        fingerprint = hashlib.sha256()
        encoder = json.JSONEncoder(ensure_ascii=False, sort_keys=True,
                                   separators=(",", ":"), allow_nan=False)
        try:
            for scene in chapter.scenes:
                document = self._request_document(chapter, story.text, scenes=(scene,),
                                                  include_batch_text_range=True)
                for piece in encoder.iterencode(document):
                    fingerprint.update(piece.encode("utf-8", "strict"))
        except (TypeError, ValueError, OverflowError, UnicodeError, RecursionError):
            raise ChapterPlanError("chapter plan request serialization failed") from None
        request_fingerprint = fingerprint.hexdigest()
        key = _IntentCacheKey(
            source_hash=story.source_sha256,
            chapter_id=chapter.id,
            request_fingerprint=request_fingerprint,
            model_identity=self._model_identity,
            prompt_version=self._prompt_version,
            dlc_version=self._dlc_version,
            waveform_capabilities=self._waveforms,
            caps=tuple((channel, self._caps[channel]) for channel in _CHANNELS),
        )
        async with self._intent_lock:
            cached = self._intent_cache.get(key)
            if cached is not None:
                return cached
            flight = self._intent_flights.get(key)
            if flight is None:
                flight = asyncio.create_task(
                    self._request_and_cache_intents(key, story, story_map, chapter),
                    name=f"chapter-intent-{chapter.id}",
                )
                flight.add_done_callback(
                    lambda completed: (
                        None if completed.cancelled() else completed.exception()
                    )
                )
                self._intent_flights[key] = flight
        return await asyncio.shield(flight)

    async def _request_and_cache_intents(
        self,
        key: _IntentCacheKey,
        story: ImportedStory,
        story_map: StoryMap,
        chapter: StoryChapter,
    ) -> tuple[_SceneIntent, ...]:
        try:
            async def noop(*args):
                pass
            try:
                intents = await self.prepare_intents(story, story_map, chapter.id,
                    prefix=(), budget=PreparationBudget(), checkpoint=noop,
                    commit=noop, report=noop)
            except ChapterPlanError:
                raise
            except Exception:
                raise ChapterPlanError("chapter plan model request failed") from None
            async with self._intent_lock:
                self._intent_cache[key] = intents
            return intents
        finally:
            async with self._intent_lock:
                if self._intent_flights.get(key) is asyncio.current_task():
                    self._intent_flights.pop(key, None)

    def default_adjustment_pattern(self, *, seed: int, scene_id: str, channel: str) -> str:
        """Independent, repeatable fallback; does not consume any playback RNG."""
        derived = identity.canonical_sha256({"domain": "csv-waveform-fallback-v1",
            "seed": seed, "scene_id": scene_id, "channel": channel})
        return random.Random(int(derived, 16)).choice(sorted(self._waveforms))

    def validate_plan(self, plan: ValidatedChapterPlan) -> None:
        for event in plan.plot_events:
            self._dry_validate_event(event)

    def _validate_intent_records(self, intents, scenes):
        if not isinstance(intents, tuple) or any(not isinstance(i, _SceneIntent) for i in intents):
            raise ChapterPlanError("chapter plan intents are invalid")
        try:
            document = {"scenes": [self._intent_document(i) for i in intents]}
        except (AttributeError, TypeError):
            raise ChapterPlanError("chapter plan intents are invalid") from None
        # Reject malformed records as strictly as model JSON, including extra fields.
        for intent in intents:
            for directive in intent.channels.values():
                if not isinstance(directive, _ChannelIntent) or not isinstance(directive.mode, DirectiveMode):
                    raise ChapterPlanError("chapter plan intents are invalid")
                if directive.mode is not DirectiveMode.SET and directive.base_strength is not None:
                    raise ChapterPlanError("chapter plan intents are invalid")
        self.validate_batch(document, scenes)

    def build_batch_request(
        self, story: ImportedStory, chapter: StoryChapter, start: int, end: int,
        prefix: tuple[_SceneIntent, ...],
    ) -> BatchRequest:
        if (isinstance(start, bool) or isinstance(end, bool)
                or not isinstance(start, int) or not isinstance(end, int)
                or not 0 <= start < end <= len(chapter.scenes)):
            raise ChapterPlanError("chapter plan batch range is invalid")
        preceding = None
        if prefix:
            self._validate_intent_records(prefix, chapter.scenes[:start])
            effective = self._effective_channels(
                {channel: _ChannelIntent(DirectiveMode.STOP) for channel in _CHANNELS}, prefix)
            preceding = _SceneIntent(prefix[-1].scene_id, effective)
        request = self._request_document(chapter, story.text, scenes=chapter.scenes[start:end],
                                         preceding=preceding, include_batch_text_range=True)
        content, digest = self._canonical_request(request)
        return BatchRequest(content, digest)

    def validate_batch(self, response: object, scenes: tuple[StoryScene, ...]) -> tuple[_SceneIntent, ...]:
        return self._parse_response(response, scenes)

    async def prepare_intents(
        self, story: ImportedStory, story_map: StoryMap, chapter_id: str, *,
        prefix: tuple[PreparedBatch, ...], budget: PreparationBudget,
        checkpoint: Callable[[], Awaitable[None]],
        commit: Callable[[tuple[PreparedBatch, ...]], Awaitable[None]],
        report: Callable[[BatchPhase], Awaitable[None]],
    ) -> tuple[_SceneIntent, ...]:
        chapter = self._select_chapter(story, story_map, chapter_id, "standard", 0)
        if getattr(self._client, "model", self._model_identity) != self._model_identity:
            raise ChapterPlanError("chapter planner model identity changed")
        merged: list[PreparedBatch] = []
        position = 0
        if not isinstance(prefix, tuple):
            raise ChapterPlanError("chapter plan prefix is invalid")
        for batch in prefix:
            if (not isinstance(batch, PreparedBatch) or type(batch.start) is not int
                    or type(batch.end) is not int or batch.start != position
                    or not batch.start < batch.end <= len(chapter.scenes)):
                raise ChapterPlanError("chapter plan prefix range is invalid")
            self._validate_intent_records(batch.intents, chapter.scenes[batch.start:batch.end])
            prior = tuple(i for b in merged for i in b.intents)
            request = self.build_batch_request(story, chapter, batch.start, batch.end, prior)
            if batch.request_sha256 != request.request_sha256:
                raise ChapterPlanError("chapter plan prefix request identity is invalid")
            merged.append(batch)
            position = batch.end

        async def check():
            await checkpoint()
            if budget.remaining() <= 0:
                raise PreparationError("preparation_budget_exhausted") from None

        async def visit(start, end):
            await check()
            prefix_intents = tuple(i for b in merged for i in b.intents)
            try:
                request = self.build_batch_request(story, chapter, start, end, prefix_intents)
                for attempt in (1, 2, 3):
                    await check()
                    await report(BatchPhase(start, end, "requesting", attempt))
                    timeout = budget.before_request()
                    try:
                        async with asyncio.timeout(timeout):
                            response = await self._client.complete_json(_SYSTEM_PROMPT, request.content,
                                "chapter_plan", max_tokens=12000, timeout_s=timeout)
                        break
                    except (StructuredResponseError, TimeoutError) as exc:
                        error = exc if isinstance(exc, StructuredResponseError) else StructuredResponseError(code="transient")
                        if budget.remaining() <= 0:
                            raise PreparationError("preparation_budget_exhausted") from None
                        if not error.retryable or attempt == 3:
                            raise error from None
                        await report(BatchPhase(start, end, "retrying", attempt))
                        await budget.wait_retry(attempt, error.retry_after_s)
                batch = PreparedBatch(start, end, request.request_sha256,
                                      self.validate_batch(response, chapter.scenes[start:end]))
            except StructuredResponseError as exc:
                if not exc.splittable:
                    raise
                if end - start == 1:
                    raise PreparationError("preparation_scene_too_large") from None
                await report(BatchPhase(start, end, "splitting", 0))
                middle = start + (end - start) // 2
                await visit(start, middle)
                await visit(middle, end)
                return
            await check()
            candidate = (*merged, batch)
            await commit(candidate)
            merged.append(batch)

        for start in range(position, len(chapter.scenes), _PLANNER_BATCH_SIZE):
            await visit(start, min(start + _PLANNER_BATCH_SIZE, len(chapter.scenes)))
        await check()
        return self._validate_complete_intents([i for b in merged for i in b.intents], chapter)

    def _select_chapter(
        self,
        story: object,
        story_map: object,
        chapter_id: object,
        speed: object,
        seed: object,
    ) -> StoryChapter:
        if not isinstance(story, ImportedStory):
            raise ChapterPlanError("story must be an ImportedStory")
        if not isinstance(story_map, StoryMap):
            raise ChapterPlanError("story_map must be a StoryMap")
        if speed not in _SPEEDS:
            raise ChapterPlanError("chapter plan speed must be slow, standard, or fast")
        if isinstance(seed, bool) or not isinstance(seed, int):
            raise ChapterPlanError("chapter plan seed must be an integer")
        if story.source_sha256 != story_map.source_hash:
            raise ChapterPlanError("story source does not match the story map")
        if len(story.text) != story_map.text_length:
            raise ChapterPlanError("story length does not match the story map")
        if not isinstance(chapter_id, str) or not chapter_id:
            raise ChapterPlanError("chapter id must be non-empty")
        chapter = next(
            (item for item in story_map.chapters if item.id == chapter_id), None
        )
        if chapter is None:
            raise ChapterPlanError("chapter id is not present in the story map")
        return chapter

    def _scene_timing(
        self,
        chapter: StoryChapter,
        story_text: str,
        speed: str,
    ) -> tuple[tuple[int, ...], int]:
        cpm = self._speeds[speed]
        offsets: list[int] = []
        elapsed_ms = 0
        for scene in chapter.scenes:
            offsets.append(elapsed_ms)
            character_count = len(story_text[scene.start_offset : scene.end_offset])
            duration = character_count / cpm * 60_000 * scene.pace
            if not math.isfinite(duration) or duration <= 0:
                raise ChapterPlanError(
                    f"chapter plan timing failed for {scene.id}"
                )
            elapsed_ms += math.ceil(duration)
        if elapsed_ms <= 0:
            raise ChapterPlanError("chapter plan timing produced an empty chapter")
        return tuple(offsets), elapsed_ms

    @staticmethod
    def _scene_batches(
        scenes: tuple[StoryScene, ...],
    ) -> tuple[tuple[StoryScene, ...], ...]:
        return tuple(
            scenes[index : index + _PLANNER_BATCH_SIZE]
            for index in range(0, len(scenes), _PLANNER_BATCH_SIZE)
        )

    def _request_document(
        self,
        chapter: StoryChapter,
        story_text: str,
        *,
        scenes: tuple[StoryScene, ...] | None = None,
        preceding: _SceneIntent | None = None,
        include_batch_text_range: bool = False,
    ) -> dict[str, object]:
        selected_scenes = chapter.scenes if scenes is None else scenes
        if not selected_scenes:
            raise ChapterPlanError("chapter plan batch must not be empty")
        request: dict[str, object] = {
            "chapter": {
                "id": chapter.id,
                "index": chapter.index,
                "start_offset": chapter.start_offset,
                "end_offset": chapter.end_offset,
                "title": chapter.title,
                "summary": chapter.summary,
            },
            "chapter_text": story_text[
                selected_scenes[0].start_offset : selected_scenes[-1].end_offset
            ],
            "scenes": [
                {
                    "scene_id": scene.id,
                    "index": scene.index,
                    "start_offset": scene.start_offset,
                    "end_offset": scene.end_offset,
                    "summary": scene.summary,
                }
                for scene in selected_scenes
            ],
            "capabilities": self._capability_document(),
            "constraints": {
                "faithful_mode": True,
                "preserve_scene_order": True,
                "one_entry_per_scene": True,
                "waveform_source": "seeded_resolver",
            },
        }
        if preceding is not None:
            request["preceding_scene"] = {
                "scene_id": preceding.scene_id,
                "channels": {
                    channel: self._directive_document(preceding.channels[channel])
                    for channel in _CHANNELS
                },
            }
        if include_batch_text_range:
            request["batch_text_range"] = {
                "start_offset": selected_scenes[0].start_offset,
                "end_offset": selected_scenes[-1].end_offset,
            }
        return request

    @staticmethod
    def _directive_document(intent: _ChannelIntent) -> dict[str, object]:
        if intent.mode is DirectiveMode.SET:
            return {"mode": intent.mode.value, "base_strength": intent.base_strength}
        return {"mode": intent.mode.value}

    def _canonical_request(
        self, request: Mapping[str, object]
    ) -> tuple[str, str]:
        try:
            content = json.dumps(
                request,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
                allow_nan=False,
            )
            encoded = content.encode("utf-8", "strict")
        except (TypeError, ValueError, OverflowError, UnicodeError, RecursionError) as exc:
            raise ChapterPlanError("chapter plan request serialization failed") from exc
        if len(encoded) > _MAX_CANONICAL_REQUEST_BYTES:
            raise StructuredResponseError(code="request_too_large") from None
        return content, hashlib.sha256(encoded).hexdigest()

    def _parse_response(
        self, response: object, scenes: tuple[StoryScene, ...]
    ) -> tuple[_SceneIntent, ...]:
        if not isinstance(response, dict) or set(response) != {"scenes"}:
            raise ChapterPlanError("chapter plan response schema is invalid")
        raw_scenes = response["scenes"]
        if not isinstance(raw_scenes, list) or len(raw_scenes) != len(scenes):
            raise ChapterPlanError("chapter plan must contain exactly one entry per scene")

        parsed: list[_SceneIntent] = []
        for scene, raw_scene in zip(scenes, raw_scenes, strict=True):
            if not isinstance(raw_scene, dict) or set(raw_scene) not in (
                {"scene_id", "channels"}, {"scene_id", "channels", "event_type"}
            ):
                raise ChapterPlanError(
                    f"chapter plan response schema is invalid for {scene.id}"
                )
            if raw_scene["scene_id"] != scene.id:
                raise ChapterPlanError(
                    f"chapter plan scene order is invalid at {scene.id}"
                )
            raw_channels = raw_scene["channels"]
            if not isinstance(raw_channels, dict) or set(raw_channels) != set(_CHANNELS):
                raise ChapterPlanError(
                    f"chapter plan must provide exactly A and B for {scene.id}"
                )
            channels = {
                channel: self._parse_directive(
                    raw_channels[channel], channel, scene, self._caps[channel]
                )
                for channel in _CHANNELS
            }
            event_type = raw_scene.get("event_type")
            if "event_type" in raw_scene and (
                not isinstance(event_type, str) or event_type not in _EVENT_TARGET_FLOORS
            ):
                raise ChapterPlanError("chapter plan event type is invalid")
            parsed.append(_SceneIntent(scene_id=scene.id, channels=channels, event_type=event_type))
        return tuple(parsed)

    @staticmethod
    def _validate_complete_intents(
        intents: list[_SceneIntent], chapter: StoryChapter
    ) -> tuple[_SceneIntent, ...]:
        if len(intents) != len(chapter.scenes):
            raise ChapterPlanError("chapter plan must cover every scene exactly once")
        if any(
            intent.scene_id != scene.id
            for intent, scene in zip(intents, chapter.scenes, strict=True)
        ):
            raise ChapterPlanError("chapter plan merged scene order is invalid")
        return tuple(intents)

    def _effective_channels(
        self,
        current: Mapping[str, _ChannelIntent],
        intents: tuple[_SceneIntent, ...],
    ) -> dict[str, _ChannelIntent]:
        effective = dict(current)
        for intent in intents:
            intent = self._apply_event_targets(intent, effective)
            for channel in _CHANNELS:
                directive = intent.channels[channel]
                if directive.mode is not DirectiveMode.KEEP:
                    effective[channel] = directive
        return effective

    @classmethod
    def _intent_document(cls, intent: _SceneIntent) -> dict[str, object]:
        document = {"scene_id": intent.scene_id, "channels": {
            channel: cls._directive_document(directive)
            for channel, directive in intent.channels.items()}}
        if intent.event_type is not None:
            document["event_type"] = intent.event_type
        return document

    def _apply_event_targets(self, intent: _SceneIntent,
                             current: Mapping[str, _ChannelIntent]) -> _SceneIntent:
        floor = _EVENT_TARGET_FLOORS.get(intent.event_type, 0)
        if not floor:
            return intent
        channels = dict(intent.channels)
        for ch, directive in channels.items():
            target = min(floor, self._caps[ch])
            if directive.mode is DirectiveMode.SET:
                channels[ch] = _ChannelIntent(DirectiveMode.SET,
                    min(self._caps[ch], max(target, directive.base_strength)))
            elif (directive.mode is DirectiveMode.KEEP
                  and current[ch].mode is DirectiveMode.SET
                  and 0 < current[ch].base_strength < target):
                channels[ch] = _ChannelIntent(DirectiveMode.SET, target)
        return replace(intent, channels=channels)

    @staticmethod
    def _parse_directive(
        raw: object,
        channel: str,
        scene: StoryScene,
        cap: int,
    ) -> _ChannelIntent:
        if not isinstance(raw, dict):
            raise ChapterPlanError(
                f"chapter plan {channel} directive is invalid for {scene.id}"
            )
        mode_value = raw.get("mode")
        try:
            mode = DirectiveMode(mode_value)
        except (TypeError, ValueError) as exc:
            raise ChapterPlanError(
                f"chapter plan {channel} mode is invalid for {scene.id}"
            ) from exc
        expected_fields = {"mode", "base_strength"} if mode is DirectiveMode.SET else {"mode"}
        if set(raw) != expected_fields:
            raise ChapterPlanError(
                f"chapter plan {channel} fields are invalid for {scene.id}"
            )
        if mode is not DirectiveMode.SET:
            return _ChannelIntent(mode=mode)
        strength = raw["base_strength"]
        if (
            isinstance(strength, bool)
            or not isinstance(strength, int)
            or not 0 <= strength <= cap
        ):
            raise ChapterPlanError(
                f"chapter plan {channel} base strength exceeds its effective cap for {scene.id}"
            )
        return _ChannelIntent(mode=mode, base_strength=strength)

    @staticmethod
    def _resolver_actions(intent: _SceneIntent) -> list[dict[str, object]]:
        actions: list[dict[str, object]] = []
        for channel in _CHANNELS:
            directive = intent.channels[channel]
            if directive.mode is DirectiveMode.STOP:
                actions.append({"op": "clear", "channel": channel})
            elif directive.mode is DirectiveMode.SET:
                actions.append(
                    {
                        "op": "hold_strength",
                        "channel": channel,
                        "value": directive.base_strength,
                    }
                )
        return actions

    def _dry_validate_event(self, event: PlotEvent) -> None:
        for channel in _CHANNELS:
            directive = event.channels[channel]
            if directive.mode is DirectiveMode.KEEP:
                continue
            if directive.mode is DirectiveMode.STOP:
                actions = ({"op": "clear", "channel": channel},)
            else:
                actions = (
                    {
                        "op": "hold_strength",
                        "channel": channel,
                        "value": directive.resolved_strength,
                    },
                    {
                        "op": "pulse_cycle",
                        "channel": channel,
                        "pattern": directive.pattern,
                    },
                )
            for action in actions:
                try:
                    ok, reason, command = self._safety.validate(action)
                except Exception as exc:
                    raise ChapterPlanError(
                        f"chapter plan safety validation failed for {event.scene_id}"
                    ) from exc
                if not ok or command is None:
                    raise ChapterPlanSafetyError(
                        f"chapter plan safety validation failed for {event.scene_id}: {reason}"
                    )
