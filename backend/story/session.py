"""Story/reader state adapter over the authoritative timeline session owner."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal

from backend.output_multiplier import DEFAULT_OUTPUT_PERCENT
from backend.timeline.models import SCHEMA_VERSION, SessionStatus
from backend.timeline.replay_store import ReplaySummary
from backend.timeline.session import (
    PlannedSessionArchive,
    PreparedSessionFinish,
    SessionController,
)

from .models import ImportedStory, StoryChapter, StoryMap
from .planner import ValidatedChapterPlan
from .story_map_codec import encode_story_map


_SOURCE_ENCODINGS = ("auto", "utf-8", "gb18030")
_SOURCE_EXTENSIONS = ("txt", "md", "docx")
_RESUME_POSITIONS = ("current", "chapter_start", "beginning")


class NovelSessionError(RuntimeError):
    """A novel session transition was rejected before safe playback."""


class NovelSessionAtFinalUnitError(NovelSessionError):
    """The manual reader is already displaying its final validated unit."""

    public_code = "story_at_final_unit"


class NovelSessionAtBookEndError(NovelSessionError):
    """The current final unit belongs to the final chapter of the story."""

    public_code = "story_at_book_end"


class NovelSessionStatus(str, Enum):
    IDLE = "idle"
    PLANNING = "planning"
    VALIDATED = "validated"
    RUNNING = "running"
    PAUSED = "paused"
    FINISHING = "finishing"


@dataclass(frozen=True, slots=True)
class NovelSessionState:
    """Immutable reader-facing state with no physical output ownership."""

    status: NovelSessionStatus
    source_hash: str | None = None
    filename: str | None = None
    chapter_id: str | None = None
    speed: str | None = None
    cursor: int = 0
    current_scene_id: str | None = None
    reader_start_offset: int | None = None
    reader_end_offset: int | None = None
    progress: float = 0.0
    current_unit_index: int | None = None
    displayed_unit_count: int = 0
    total_unit_count: int = 0
    has_next: bool = False
    displayed_unit_ranges: tuple[tuple[int, str, int, int], ...] = ()
    output_percent: dict[str, int] = field(default_factory=lambda: dict.fromkeys(("A", "B"), DEFAULT_OUTPUT_PERCENT))


@dataclass(frozen=True, slots=True)
class NovelChapterTransition:
    """Read-only data required to plan the chapter following a final unit."""

    story: ImportedStory
    story_map: StoryMap
    next_chapter_id: str | None
    speed: str


class NovelSessionController:
    """Own story/reader/plan state and delegate all output lifecycle work."""

    def __init__(
        self,
        session_controller: SessionController,
        *,
        source_encoding: str,
        analysis_version: str,
        dlc_version: str,
    ) -> None:
        if not isinstance(session_controller, SessionController):
            raise TypeError("session_controller must be a SessionController")
        if source_encoding not in _SOURCE_ENCODINGS:
            raise ValueError("source_encoding must be auto, utf-8, or gb18030")
        for value, name in (
            (analysis_version, "analysis_version"),
            (dlc_version, "dlc_version"),
        ):
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"{name} must be a non-empty string")

        self._session = session_controller
        self._source_encoding = source_encoding
        self._analysis_version = analysis_version.strip()
        self._dlc_version = dlc_version.strip()
        self._lock = asyncio.Lock()
        self._phase = NovelSessionStatus.IDLE
        self._story: ImportedStory | None = None
        self._story_map: StoryMap | None = None
        self._chapter: StoryChapter | None = None
        self._plan: ValidatedChapterPlan | None = None
        self._session_id: str | None = None

    @property
    def session_controller(self) -> SessionController:
        return self._session

    @property
    def plan(self) -> ValidatedChapterPlan | None:
        self._reconcile_with_session()
        return self._plan

    async def start(
        self,
        plan: ValidatedChapterPlan,
        story: ImportedStory,
        story_map: StoryMap,
        *,
        source_encoding: str | None = None,
        dlc_version: str | None = None,
        output_percent: Mapping[str, int] | None = None,
    ) -> NovelSessionState:
        async with self._lock:
            try:
                self._reconcile_with_session()
                if self._phase is not NovelSessionStatus.IDLE:
                    raise NovelSessionError("a novel session is already active")
                if self._session.to_state().status is not SessionStatus.IDLE:
                    raise NovelSessionError("the timeline session owner is already active")
                self._phase = NovelSessionStatus.PLANNING
                try:
                    chapter = self._validate_start(plan, story, story_map)
                    archive_encoding = (
                        self._source_encoding
                        if source_encoding is None
                        else source_encoding
                    )
                    if archive_encoding not in _SOURCE_ENCODINGS:
                        raise NovelSessionError(
                            "source encoding must be auto, utf-8, or gb18030"
                        )
                    archive_dlc_version = (
                        self._dlc_version if dlc_version is None else dlc_version
                    )
                    if (
                        not isinstance(archive_dlc_version, str)
                        or not archive_dlc_version.strip()
                    ):
                        raise NovelSessionError(
                            "DLC version must be a non-empty string"
                        )
                    archive = PlannedSessionArchive(
                        scenes=encode_story_map(
                            story_map, schema_version=SCHEMA_VERSION
                        ),
                        source=story.original_bytes,
                        source_extension=story.extension.removeprefix(".").lower(),
                        metadata={
                            "analysis_version": self._analysis_version,
                            "chapter_id": plan.chapter_id,
                            "content_type": "novel",
                            "dlc_version": archive_dlc_version.strip(),
                            "source_encoding": archive_encoding,
                            "source_text_hash": story.source_sha256,
                            "speed": plan.speed,
                        },
                    )
                except Exception as exc:
                    if isinstance(exc, NovelSessionError):
                        raise
                    raise NovelSessionError("novel chapter validation failed") from exc

                self._story = story
                self._story_map = story_map
                self._chapter = chapter
                self._plan = plan
                self._phase = NovelSessionStatus.VALIDATED
                await self._session.start_manual_planned(
                    plot_events=plan.plot_events,
                    chapter_duration_ms=plan.chapter_duration_ms,
                    seed=plan.seed,
                    cycle_gap_policy=plan.timeline_request.cycle_gap_policy,
                    archive=archive,
                    output_percent=output_percent,
                )
            finally:
                self._reconcile_with_session()
            return self.to_state()

    async def next(self) -> NovelSessionState:
        """Advance the single authoritative manual timeline cursor once."""

        async with self._lock:
            try:
                self._reconcile_with_session()
                if self._phase is not NovelSessionStatus.RUNNING or self._plan is None:
                    raise NovelSessionError("no running novel session to advance")
                try:
                    await self._session.advance_manual_planned()
                except RuntimeError as exc:
                    if str(exc) == "manual planned session is at the final event":
                        raise NovelSessionAtFinalUnitError(
                            "the novel session is at the final unit"
                        ) from exc
                    raise NovelSessionError("novel unit transition failed") from exc
            finally:
                self._reconcile_with_session()
            return self.to_state()

    async def previous(self) -> NovelSessionState:
        """Clear output before restoring the preceding presentation page's plan."""
        async with self._lock:
            try:
                self._reconcile_with_session()
                cursor = self._session.to_state().cursor
                if (self._phase is not NovelSessionStatus.RUNNING or self._story is None
                        or not self._story.presentation_page_ends or cursor <= 0):
                    raise NovelSessionError("no preceding presentation page")
                self._phase = NovelSessionStatus.FINISHING
                await self._session.pause()
                await self._session.resume_planned(cursor - 1)
            finally:
                self._reconcile_with_session()
            return self.to_state()

    def final_unit_transition(self) -> NovelChapterTransition | None:
        """Return the adjacent chapter input only while displaying a final unit."""

        self._reconcile_with_session()
        story = self._story
        story_map = self._story_map
        chapter = self._chapter
        plan = self._plan
        if (
            self._phase is not NovelSessionStatus.RUNNING
            or story is None
            or story_map is None
            or chapter is None
            or plan is None
        ):
            raise NovelSessionError("no running novel session to transition")
        if self._session.to_state().cursor < len(chapter.scenes) - 1:
            return None
        chapter_index = next(
            (
                index
                for index, item in enumerate(story_map.chapters)
                if item.id == chapter.id
            ),
            None,
        )
        if chapter_index is None:
            raise NovelSessionError("current novel chapter is not in the story map")
        next_chapter = (
            story_map.chapters[chapter_index + 1]
            if chapter_index + 1 < len(story_map.chapters)
            else None
        )
        return NovelChapterTransition(
            story=story,
            story_map=story_map,
            next_chapter_id=(next_chapter.id if next_chapter is not None else None),
            speed=plan.speed,
        )

    async def pause(self) -> NovelSessionState:
        async with self._lock:
            try:
                self._reconcile_with_session()
                if self._phase not in (
                    NovelSessionStatus.RUNNING,
                    NovelSessionStatus.FINISHING,
                ):
                    if self._phase is NovelSessionStatus.PAUSED:
                        return self.to_state()
                    raise NovelSessionError("no running novel session to pause")
                self._phase = NovelSessionStatus.FINISHING
                await self._session.pause()
            finally:
                self._reconcile_with_session()
            return self.to_state()

    async def resume(
        self,
        from_: Literal["current", "chapter_start", "beginning"],
    ) -> NovelSessionState:
        async with self._lock:
            try:
                self._reconcile_with_session()
                if from_ not in _RESUME_POSITIONS:
                    raise NovelSessionError(
                        "resume position must be current, chapter_start, or beginning"
                    )
                if self._phase is not NovelSessionStatus.PAUSED or self._plan is None:
                    raise NovelSessionError("no paused novel session to resume")
                cursor = self._session.to_state().cursor if from_ == "current" else 0
                self._phase = NovelSessionStatus.FINISHING
                await self._session.resume_planned(cursor)
            finally:
                self._reconcile_with_session()
            return self.to_state()

    async def prepare_finish(self) -> PreparedSessionFinish:
        async with self._lock:
            try:
                self._reconcile_with_session()
                if self._phase not in (
                    NovelSessionStatus.RUNNING,
                    NovelSessionStatus.PAUSED,
                    NovelSessionStatus.FINISHING,
                ):
                    raise NovelSessionError("no novel session to finish")
                self._phase = NovelSessionStatus.FINISHING
                prepared = await self._session.prepare_finish()
            finally:
                self._reconcile_with_session()
            return prepared

    async def persist_finish(
        self, prepared: PreparedSessionFinish
    ) -> ReplaySummary:
        try:
            return await self._session.persist_finish(prepared)
        finally:
            self._reconcile_with_session()

    async def finalize_finish(
        self, prepared: PreparedSessionFinish
    ) -> ReplaySummary:
        async with self._lock:
            try:
                return await self._session.finalize_finish(prepared)
            finally:
                self._reconcile_with_session()

    async def finish(self) -> ReplaySummary:
        prepared = await self.prepare_finish()

        async def persist_and_finalize() -> ReplaySummary:
            await self.persist_finish(prepared)
            return await self.finalize_finish(prepared)

        return await self._session._await_lifecycle_completion(
            persist_and_finalize(), name="novel-finish-lifecycle"
        )

    async def abort(self) -> NovelSessionState:
        async with self._lock:
            try:
                self._reconcile_with_session()
                if self._phase is NovelSessionStatus.IDLE:
                    return self.to_state()
                self._phase = NovelSessionStatus.FINISHING
                await self._session.stop()
            finally:
                self._reconcile_with_session()
            return self.to_state()

    async def on_disconnect(self) -> NovelSessionState:
        """Disconnect is an abnormal abort and never creates history."""

        async with self._lock:
            try:
                self._reconcile_with_session()
                if self._phase is NovelSessionStatus.IDLE:
                    return self.to_state()
                self._phase = NovelSessionStatus.FINISHING
                await self._session.on_disconnect()
            finally:
                self._reconcile_with_session()
            return self.to_state()

    def to_state(self) -> NovelSessionState:
        self._reconcile_with_session()
        story = self._story
        chapter = self._chapter
        plan = self._plan
        if story is None or chapter is None or plan is None:
            return NovelSessionState(status=self._phase)

        physical = self._session.to_state()
        total_unit_count = len(chapter.scenes)
        cursor = min(max(physical.cursor, 0), total_unit_count - 1)
        current_scene_id = physical.current_event_id
        event = next(
            (
                item
                for item in plan.plot_events
                if item.event_id == current_scene_id
            ),
            None,
        )
        if event is not None:
            current_scene_id = event.scene_id
        scene = next(
            (
                item
                for item in chapter.scenes
                if item.id == current_scene_id
            ),
            None,
        )
        progress = 0.0
        if event is not None:
            progress = (cursor + 1) / total_unit_count
        return NovelSessionState(
            status=self._phase,
            source_hash=story.source_sha256,
            filename=story.filename,
            chapter_id=chapter.id,
            speed=plan.speed,
            cursor=cursor,
            current_scene_id=current_scene_id,
            reader_start_offset=(scene.start_offset if scene is not None else None),
            reader_end_offset=(scene.end_offset if scene is not None else None),
            progress=progress,
            current_unit_index=(cursor if event is not None else None),
            displayed_unit_count=(cursor + 1 if event is not None else 0),
            total_unit_count=total_unit_count,
            has_next=(event is not None and cursor + 1 < total_unit_count),
            output_percent=dict(self._session.output_percent),
            displayed_unit_ranges=(
                tuple(
                    (index, item.id, item.start_offset, item.end_offset)
                    for index, item in enumerate(chapter.scenes[: cursor + 1])
                )
                if event is not None
                else ()
            ),
        )

    @staticmethod
    def _validate_start(
        plan: object,
        story: object,
        story_map: object,
    ) -> StoryChapter:
        if not isinstance(plan, ValidatedChapterPlan):
            raise NovelSessionError("plan must be a ValidatedChapterPlan")
        if not isinstance(story, ImportedStory):
            raise NovelSessionError("story must be an ImportedStory")
        if not isinstance(story_map, StoryMap):
            raise NovelSessionError("story_map must be a StoryMap")
        extension = story.extension.removeprefix(".").lower()
        if extension not in _SOURCE_EXTENSIONS:
            raise NovelSessionError("story source extension is not supported")
        if not isinstance(story.original_bytes, bytes):
            raise NovelSessionError("story original source must be bytes")
        if story.source_sha256 != story_map.source_hash:
            raise NovelSessionError("story does not match the story map")
        if len(story.text) != story_map.text_length:
            raise NovelSessionError("story length does not match the story map")
        if plan.source_hash != story.source_sha256:
            raise NovelSessionError("chapter plan does not match the story")
        chapter = next(
            (item for item in story_map.chapters if item.id == plan.chapter_id),
            None,
        )
        if chapter is None:
            raise NovelSessionError("chapter plan does not name a mapped chapter")
        if tuple(event.scene_id for event in plan.plot_events) != tuple(
            scene.id for scene in chapter.scenes
        ):
            raise NovelSessionError("chapter plan does not cover mapped scenes exactly")
        offsets = tuple(event.offset_ms for event in plan.plot_events)
        if (
            not offsets
            or offsets[0] != 0
            or any(current <= previous for previous, current in zip(offsets, offsets[1:]))
            or offsets[-1] >= plan.chapter_duration_ms
        ):
            raise NovelSessionError("chapter plan offsets are invalid")
        return chapter

    def _reset(self) -> None:
        self._phase = NovelSessionStatus.IDLE
        self._story = None
        self._story_map = None
        self._chapter = None
        self._plan = None
        self._session_id = None

    def _reconcile_with_session(self) -> None:
        physical = self._session.to_state()
        if physical.status is SessionStatus.IDLE:
            self._reset()
            return
        if (
            physical.mode != "novel"
            or physical.session_id is None
            or self._plan is None
        ):
            self._reset()
            return
        if self._session_id is None:
            self._session_id = physical.session_id
        elif self._session_id != physical.session_id:
            self._reset()
            return
        phases = {
            SessionStatus.RUNNING: NovelSessionStatus.RUNNING,
            SessionStatus.PAUSED: NovelSessionStatus.PAUSED,
            SessionStatus.FINISHING: NovelSessionStatus.FINISHING,
        }
        phase = phases.get(physical.status)
        if phase is None:
            self._reset()
            return
        self._phase = phase
