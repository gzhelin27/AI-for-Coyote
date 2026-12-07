# -*- coding: utf-8 -*-
"""AI 郊狼驯服师 —— 主程序入口（FastAPI）。

启动后：
- 后台连接 dglab-websocket-server v4 中继；
- Web 页面：聊天、手动控制、实时状态、急停、配对二维码、日志；
- 所有设备命令统一走 safety -> device_ops -> relay 链路。
"""
import asyncio
import contextlib
from copy import deepcopy
from dataclasses import asdict, dataclass, replace
from functools import wraps
import io
import json
import os
import re
import secrets
import socket
import sys
import tempfile
import urllib.parse
import zipfile
from pathlib import Path, PureWindowsPath

import httpx
import qrcode
from fastapi import FastAPI, File, Form, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles

from .audio import AudioManager
from .camera import Camera
from .config import (
    load_config,
    patch_character_add_role,
    patch_character_prompt_file,
    reload_character,
    save_character_runtime,
    save_device_channels,
)
from .game_loop import GameLoop
from .llm import LLM, StructuredResponseError, llm_service_origin
from .logging_utils import setup_logging
from .provenance import dlc_provenance, runtime_content_fingerprint
from .relay_client import RelayClient
from .safety import DeviceOutputError, SafetyManager
from .story import (
    OFFLINE_ANALYSIS_VERSION,
    AnalysisKey,
    AnalysisLookup,
    AnalysisStore,
    ImportedStory,
    NovelSessionAtBookEndError,
    NovelSessionController,
    NovelSessionError,
    NovelSessionState,
    StoryMap,
    StorySourceError,
    StorySourceLoader,
    offline_analysis_key,
)
from .story.planner import ChapterPlanError, ChapterPlanner, ChapterPlanSafetyError, ValidatedChapterPlan
from .story.adjustments import (MAX_BYTES as MAX_ADJUSTMENT_BYTES, AdjustmentError, apply_adjustments, ensure_adjustments_file,
                                restore_adjustments, save_adjustments)
from .story.pptx import load_pptx_story, presentation_map
from .story.preview import PreviewStore, PreviewError
from .story.preview_api import install_preview_routes
from .story.preparation import WholeBookPreparer
from .story.preparation_models import PreparedBook, PreparationBudget, PreparationError, PreparationProgress
from .story.preparation_store import PreparationStore, PreparationStorageError
from .story.intent_identity import canonical_sha256, historical_cap_fingerprints, intent_fingerprint
from .story.source_store import (
    PinnedStorySourceStore,
    StoredStorySource,
    StorySourceStorageError,
)
from .timeline.models import CycleGapPolicy
from .timeline.replay_store import ReplayStore, ReplayStoreError, ReplaySummary
from .timeline.session import SessionController

# 打包（PyInstaller）后以 exe 所在目录为项目根；开发时以仓库根
if getattr(sys, "frozen", False):
    PROJECT_ROOT = Path(sys.executable).resolve().parent
else:
    PROJECT_ROOT = Path(__file__).resolve().parent.parent
FRONTEND_DIST = PROJECT_ROOT / "frontend" / "dist"
_READER_SLICE_MAX_CHARS = 8192
_WINDOWS_REPARSE_POINT = 0x400


@dataclass(slots=True)
class _StorySourceRecord:
    """One server-owned source mapping; its storage path is never serialized."""

    source_id: str
    story: ImportedStory
    encoding: str
    storage_path: Path
    preview_file_sha256: str | None = None


@dataclass(frozen=True, slots=True)
class _StoryRuntimeSignature:
    client_identity: tuple[int, int]
    model: str
    prompt_version: str
    dlc_version: str
    waveforms: tuple[str, ...]
    caps: tuple[tuple[str, int], ...]
    locations: tuple[tuple[str, str], ...]
    parameter_identity: str
    waveform_identity: str
    local_settings_identity: str


@dataclass(frozen=True, slots=True)
class _StoryRuntimeIdentity:
    revision: int
    signature: _StoryRuntimeSignature


@dataclass(eq=False, slots=True)
class _StoryRuntimeOwner:
    kind: str


@dataclass(frozen=True, slots=True)
class _StoryImportInspection:
    dlc_version: str
    key: AnalysisKey
    lookup: AnalysisLookup


@dataclass(frozen=True, slots=True)
class _StoryAnalysisInspection:
    key: AnalysisKey
    dlc_version: str
    source_generation: int
    runtime_identity: _StoryRuntimeIdentity
    lookup: AnalysisLookup
    preparation_planner: ChapterPlanner | None = None
    preparation_fingerprint: str | None = None


@dataclass(slots=True)
class _StoryImportTransaction:
    owner: _StoryRuntimeOwner
    request_task: asyncio.Task
    source_generation: int
    previous_active_source_id: str | None
    store_task: asyncio.Task
    stored: StoredStorySource | None = None
    record: _StorySourceRecord | None = None
    inspect_task: asyncio.Task | None = None
    committed: bool = False


@dataclass(frozen=True, slots=True)
class _StoryPlanningContext:
    generation: int
    source_id: str
    chapter_id: str
    speed: object
    planner: ChapterPlanner
    story_map: StoryMap
    runtime_identity: _StoryRuntimeIdentity
    runtime_signature: _StoryRuntimeSignature
    runtime_owner: _StoryRuntimeOwner


@dataclass(slots=True)
class _StoryPreparationContext:
    task_id: str
    operation_id: str
    source_id: str
    generation: int
    runtime_identity: _StoryRuntimeIdentity
    runtime_owner: _StoryRuntimeOwner
    fingerprint: str
    story_map: StoryMap
    planner: ChapterPlanner
    budget: PreparationBudget
    start_revision: int
    cancelled: bool = False


def _missing_preparation(source_id=None, generation=0, revision=0):
    return PreparationProgress(None, source_id, generation, revision, "missing", 0, 0, 0, 0,
                               None, None, None, "idle", 0, None)


class _StoryConflict(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _path_is_redirect(path: Path) -> bool:
    try:
        details = path.lstat()
    except OSError:
        return False
    return path.is_symlink() or bool(
        getattr(details, "st_file_attributes", 0) & _WINDOWS_REPARSE_POINT
    )


def _dlc_leaf_name(name: str) -> bool:
    return bool(
        name and name not in (".", "..") and name == name.rstrip(" .")
        and not re.search(r'[<>:"/\\|?*\x00-\x1f]', name)
        and not PureWindowsPath(name).is_reserved()
    )


def _story_data_directory(value: object, name: str) -> Path:
    """Resolve one configured repository-local data directory without redirects."""

    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{name} must be a configured local directory")
    configured = Path(value)
    if configured.is_absolute():
        raise ValueError(f"{name} must be repository-local")
    root = PROJECT_ROOT.resolve()
    candidate = (PROJECT_ROOT / configured).absolute()
    try:
        candidate.resolve(strict=False).relative_to(root)
    except (OSError, ValueError) as exc:
        raise ValueError(f"{name} must remain beneath the project root") from exc
    relative = candidate.relative_to(PROJECT_ROOT.absolute())
    current = PROJECT_ROOT.absolute()
    for component in relative.parts:
        current = current / component
        if current.exists() and _path_is_redirect(current):
            raise ValueError(f"{name} contains a filesystem redirect")
    return candidate


def _release_version() -> str:
    """Return only a safe release label suitable for public display."""
    f = PROJECT_ROOT / "version.txt"
    if f.exists():
        v = f.read_text(encoding="utf-8").strip().lstrip("\ufeff")
        if (
            re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,127}", v)
            and not re.fullmatch(r"[0-9a-fA-F]{40,64}", v)
        ):
            return v
    return ""


def _bundled_runtime_content_fingerprint() -> str:
    """Read the build-generated content identity embedded beside this module."""
    resource_path = Path(__file__).with_name("runtime_fingerprint.json")
    try:
        payload = json.loads(resource_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, TypeError) as exc:
        raise RuntimeError("bundled runtime fingerprint is unavailable") from exc
    fingerprint = payload.get("content_fingerprint") if isinstance(payload, dict) else None
    if not isinstance(fingerprint, str) or not re.fullmatch(
        r"source-sha256:[0-9a-f]{64}", fingerprint
    ):
        raise RuntimeError("bundled runtime fingerprint is invalid")
    return fingerprint


def _runtime_content_fingerprint() -> str:
    """Return loose-source identity or the embedded onefile build identity."""
    if getattr(sys, "frozen", False):
        return _bundled_runtime_content_fingerprint()
    return runtime_content_fingerprint(PROJECT_ROOT)


def _app_version() -> str:
    """Return release identity plus the complete runtime content fingerprint."""
    content_fingerprint = _runtime_content_fingerprint()
    release = _release_version()
    return f"{release}+{content_fingerprint}" if release else content_fingerprint


def _public_app_version() -> str:
    """Keep internal content hashes out of browser-visible application state."""
    return _release_version() or "development"


def _dlc_provenance(
    cfg: dict, *, waveform_policy: str | None = None
) -> str:
    """Compatibility delegate retaining the historical public digest contract."""

    return dlc_provenance(
        cfg, project_root=PROJECT_ROOT, waveform_policy=waveform_policy
    )


def get_lan_ip() -> str:
    """探测本机局域网 IP（用于配对二维码）。"""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def get_local_ips() -> list[str]:
    """列出本机所有可用 IPv4（含自动探测结果），供网络自检。"""
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and not ip.startswith("169.254."):
                ips.add(ip)
    except OSError:
        pass
    ips.add(get_lan_ip())
    return sorted(ips)


def build_pair_url(cfg, lan_ip: str, controller_id: str) -> str:
    """生成 DG-LAB 4 APP Socket V4 配对链接（局域网或公网中继）。"""
    public_url = str(cfg["relay"].get("public_url") or "").strip()
    base = public_url if public_url else f"ws://{lan_ip}:9998"
    return "https://dungeon-lab.cn/s/?v=1&action=socket&url=" + urllib.parse.quote(
        f"{base}?tid={controller_id}", safe=""
    )


class _ReplayNotFoundError(Exception):
    pass


def _session_payload(controller: SessionController) -> dict:
    return controller.to_state().to_dict()


def _replay_summary_payload(summary: ReplaySummary) -> dict:
    """Serialize the public replay summary without reflecting future internals."""
    return {
        "replay_id": summary.replay_id,
        "session_id": summary.session_id,
        "status": summary.status.value,
        "mode": summary.mode,
        "created_at": summary.created_at,
        "completed_at": summary.completed_at,
        "adjusted": summary.adjusted,
        "model": summary.model,
        "dlc_role": summary.dlc_role,
        "dlc_profile": summary.dlc_profile,
        "title": summary.title,
        "cycle_count": summary.cycle_count,
    }


def _story_source_payload(record: _StorySourceRecord) -> dict[str, object]:
    story = record.story
    return {
        "source_id": record.source_id,
        "filename": story.filename,
        "extension": story.original_extension or story.extension,
        "snapshot_extension": story.extension,
        "content_type": "presentation" if story.presentation_page_ends else "novel",
        "page_count": len(story.presentation_page_ends),
        "encoding": record.encoding,
        "hash_prefix": story.source_sha256[:12],
        "text_length": len(story.text),
    }


def _story_analysis_payload(
    state: "AppState",
    record: _StorySourceRecord,
    status: str,
    *,
    dlc_version: str | None = None,
) -> dict[str, object]:
    return {
        "status": status,
        "hash_prefix": record.story.source_sha256[:12],
        "analysis_version": "presentation-pages-v1" if record.story.presentation_page_ends else OFFLINE_ANALYSIS_VERSION,
        "dlc_version": (
            dlc_version
            if dlc_version is not None
            else getattr(state, "story_dlc_version", "")
        ),
    }


def _story_chapters_payload(story_map: StoryMap) -> list[dict[str, object]]:
    return [
        {
            "chapter_id": chapter.id,
            "index": chapter.index,
            "title": chapter.title,
            "summary": chapter.summary,
            "start_offset": chapter.start_offset,
            "end_offset": chapter.end_offset,
            "scene_count": len(chapter.scenes),
        }
        for chapter in story_map.chapters
    ]


def _novel_session_payload(session: NovelSessionState) -> dict[str, object]:
    return {
        "status": session.status.value,
        "hash_prefix": (
            session.source_hash[:12] if session.source_hash is not None else None
        ),
        "filename": session.filename,
        "chapter_id": session.chapter_id,
        "speed": session.speed,
        "cursor": session.cursor,
        "current_scene_id": session.current_scene_id,
        "reader_start_offset": session.reader_start_offset,
        "reader_end_offset": session.reader_end_offset,
        "progress": session.progress,
        "current_unit_index": session.current_unit_index,
        "displayed_unit_count": session.displayed_unit_count,
        "total_unit_count": session.total_unit_count,
        "has_next": session.has_next,
        "output_percent": session.output_percent,
    }


def _idle_novel_session_payload() -> dict[str, object]:
    return {
        "status": "idle",
        "hash_prefix": None,
        "filename": None,
        "chapter_id": None,
        "speed": None,
        "cursor": 0,
        "current_scene_id": None,
        "reader_start_offset": None,
        "reader_end_offset": None,
        "progress": 0.0,
        "current_unit_index": None,
        "displayed_unit_count": 0,
        "total_unit_count": 0,
        "has_next": False,
    }


def _displayed_unit_ranges_payload(
    session: NovelSessionState,
) -> list[dict[str, object]]:
    """Expose only source offsets already reached by the physical cursor."""

    return [
        {
            "unit_index": index,
            "scene_id": scene_id,
            "start_offset": start_offset,
            "end_offset": end_offset,
        }
        for index, scene_id, start_offset, end_offset in session.displayed_unit_ranges
    ]


def _story_record(state: "AppState", source_id: str) -> _StorySourceRecord | None:
    sources = getattr(state, "story_sources", None)
    if not isinstance(sources, dict):
        return None
    record = sources.get(source_id)
    return record if isinstance(record, _StorySourceRecord) else None


def _active_story_record(state: "AppState") -> _StorySourceRecord | None:
    source_id = getattr(state, "active_story_source_id", None)
    return _story_record(state, source_id) if isinstance(source_id, str) else None


def _verify_story_source_file(record, max_bytes):
    if _path_is_redirect(record.storage_path):
        raise PreparationError("preparation_cache_changed")
    try:
        with record.storage_path.open("rb") as source:
            raw = source.read(max_bytes + 1)
    except OSError:
        raise PreparationError("preparation_cache_changed") from None
    if raw != record.story.original_bytes:
        raise PreparationError("preparation_cache_changed")


def _assert_story_execution_identity(state: "AppState", *, validate_plans: bool = True) -> None:
    record = _active_story_record(state)
    book = getattr(state, "story_prepared_book", None)
    if getattr(state, "story_reader_identity_invalidated", False):
        raise PreparationError("preparation_conditions_changed")
    if record is None or book is None:
        raise PreparationError("preparation_incomplete")
    live = state._story_runtime_signature(dlc_version=state.story_dlc_version)
    if (state.story_planner_signature != live
            or state.story_preparation_progress.generation != state.story_source_generation
            or state.story_preparation_progress.source_id != record.source_id):
        state.story_reader_identity_invalidated = state.novel_session.plan is not None
        state.story_prepared_book = None
        raise PreparationError("preparation_conditions_changed")
    prepared_identity = getattr(state, "story_prepared_identity", None)
    if (prepared_identity is None
            or prepared_identity.source_generation != state.story_source_generation
            or prepared_identity.runtime_identity != state.story_runtime_identity
            or prepared_identity.preparation_planner is not state.chapter_planner
            or prepared_identity.preparation_fingerprint != book.fingerprint
            or prepared_identity.lookup.story_map.source_hash != record.story.source_sha256):
        state.story_prepared_book = None
        raise PreparationError("preparation_cache_changed")
    active_plan = state.novel_session.plan
    if active_plan is not None and book.plans.get(active_plan.chapter_id) is not active_plan:
        state.story_reader_identity_invalidated = True
        raise PreparationError("preparation_conditions_changed")
    if validate_plans:
        if state.story_preparation_progress.adjustments_error:
            raise AdjustmentError(state.story_preparation_progress.adjustments_error)
        for plan in book.plans.values():
            state.chapter_planner.validate_plan(plan)


def _assert_story_next_identity(state: "AppState") -> None:
    _assert_story_execution_identity(state)


def _inspect_import_story_analysis(
    cfg_snapshot: dict[str, object],
    *,
    project_root: Path,
    waveform_policy: str,
    analysis_store: AnalysisStore,
    story: ImportedStory,
) -> _StoryImportInspection:
    dlc_version = _story_dlc_version_for_snapshot(
        cfg_snapshot,
        project_root=project_root,
        waveform_policy=waveform_policy,
    )
    key = offline_analysis_key(story, dlc_version)
    lookup = analysis_store.inspect(key)
    if story.presentation_page_ends:
        expected = presentation_map(story)
        if lookup.status != "ready" or lookup.story_map != expected:
            analysis_store.save(key, expected)
            lookup = analysis_store.inspect(key)
    return _StoryImportInspection(
        dlc_version=dlc_version,
        key=key,
        lookup=lookup,
    )


def _story_dlc_version_for_snapshot(
    cfg_snapshot: dict[str, object],
    *,
    project_root: Path,
    waveform_policy: str,
) -> str:
    return dlc_provenance(
        cfg_snapshot,
        project_root=project_root,
        waveform_policy=waveform_policy,
    )


def _story_full_state(state: "AppState") -> dict[str, object]:
    record = _active_story_record(state)
    novel = getattr(state, "novel_session", None)
    session_payload = (
        _novel_session_payload(novel.to_state())
        if isinstance(novel, NovelSessionController)
        else _idle_novel_session_payload()
    )
    planning = getattr(state, "story_planning_context", None)
    if (
        record is not None
        and isinstance(planning, _StoryPlanningContext)
        and getattr(state, "story_planning_task", None) is not None
        and planning.source_id == record.source_id
    ):
        session_payload = {
            **_idle_novel_session_payload(),
            "status": "planning",
            "hash_prefix": record.story.source_sha256[:12],
            "filename": record.story.filename,
            "chapter_id": planning.chapter_id,
            "speed": planning.speed,
        }
    if record is None:
        return {
            "selected_source": None,
            "analysis": None,
            "chapters": [],
            "session": session_payload,
            "preparation": asdict(getattr(state, "story_preparation_progress", _missing_preparation())),
        }
    lookup = state._cached_story_analysis(record)
    chapters = (
        _story_chapters_payload(lookup.story_map)
        if lookup.status == "ready" and lookup.story_map is not None
        else []
    )
    return {
        "selected_source": _story_source_payload(record),
        "analysis": _story_analysis_payload(state, record, lookup.status),
        "chapters": chapters,
        "session": session_payload,
            "preparation": asdict(getattr(state, "story_preparation_progress", _missing_preparation())),
    }


def _story_not_found_response() -> JSONResponse:
    return JSONResponse(
        {"code": "story_not_found", "error": "story source not found"},
        status_code=404,
    )


def _analysis_error_response(
    state: "AppState", record: _StorySourceRecord, lookup: AnalysisLookup
) -> JSONResponse:
    code = "analysis_invalid" if lookup.status == "invalid" else "analysis_missing"
    status_code = 422 if lookup.status == "invalid" else 409
    return JSONResponse(
        {
            "code": code,
            **_story_analysis_payload(state, record, lookup.status),
        },
        status_code=status_code,
    )


def _story_transition_error(state: "AppState", exc: Exception) -> JSONResponse:
    if isinstance(exc, PreparationError):
        return JSONResponse({"code": exc.code, "error": exc.code}, status_code=409)
    if isinstance(exc, PreparationStorageError):
        return JSONResponse({"code": "preparation_storage_failed", "error": "preparation_storage_failed"}, status_code=409)
    if isinstance(exc, _StoryConflict):
        return JSONResponse(
            {"code": exc.code, "error": exc.message}, status_code=409
        )
    if isinstance(exc, ChapterPlanSafetyError):
        return JSONResponse(
            {
                "code": exc.public_code,
                "error": "chapter output rejected by current safety settings",
            },
            status_code=422,
        )
    if isinstance(exc, ChapterPlanError):
        return JSONResponse(
            {"code": "chapter_plan_failed", "error": "chapter planning failed"},
            status_code=422,
        )
    if isinstance(exc, DeviceOutputError):
        return JSONResponse(
            {"code": "story_output_failed", "error": "device output was not confirmed"},
            status_code=exc.status_code,
        )
    if isinstance(exc, NovelSessionError):
        return JSONResponse(
            {
                "code": getattr(exc, "public_code", "story_transition_invalid"),
                "error": "story transition is not available",
            },
            status_code=409,
        )
    state.logger.exception("unexpected story transition failure", exc_info=exc)
    return JSONResponse(
        {"code": "story_transition_failed", "error": "story transition failed"},
        status_code=500,
    )


def _guard_story_runtime_change(state: "AppState"):
    """Reserve the story runtime while a hot identity mutation is in flight."""

    def decorate(endpoint):
        @wraps(endpoint)
        async def guarded(*args, **kwargs):
            owner: _StoryRuntimeOwner | None = None
            await state._settle_preparation_for_mutation("dlc")
            async with state.timeline_transition_lock:
                planning = state.story_planning_task is not None
                if state._story_runtime_is_busy():
                    conflict = (
                        _StoryConflict(
                            "story_planning_active",
                            "a story chapter is already being planned",
                        )
                        if planning
                        else _StoryConflict(
                            "story_runtime_busy", "story runtime is already active"
                        )
                    )
                    return _story_transition_error(state, conflict)
                owner = state._acquire_story_runtime_owner("dlc")
            try:
                return await endpoint(*args, **kwargs)
            finally:
                release_task = state._schedule_story_owner_release(owner)
                await asyncio.shield(release_task)

        return guarded

    return decorate


def _timeline_error_response(exc: Exception) -> JSONResponse:
    if isinstance(exc, _ReplayNotFoundError):
        return JSONResponse({"error": "replay not found"}, status_code=404)
    if isinstance(exc, DeviceOutputError):
        return JSONResponse(
            {"error": "device output was not confirmed"},
            status_code=exc.status_code,
        )
    if isinstance(exc, RuntimeError):
        return JSONResponse({"error": str(exc)}, status_code=409)
    if isinstance(exc, (ReplayStoreError, TypeError, ValueError)):
        return JSONResponse({"error": str(exc)}, status_code=400)
    return JSONResponse({"error": "timeline request failed"}, status_code=500)


def _validated_replay_archive(store: ReplayStore, replay_id: str) -> bytes:
    """Read one contained archive through its validated opened handle."""
    store._validate_replay_id(replay_id)
    archive_path = store._path(replay_id)
    try:
        resolved = archive_path.resolve(strict=True)
    except FileNotFoundError as exc:
        raise _ReplayNotFoundError from exc
    root = store.root.resolve()
    if resolved.parent != root:
        raise ReplayStoreError("replay archive path is unsafe")
    return store.read_validated(replay_id)


class AppState:
    """共享运行对象 + Web 广播。"""

    def __init__(self, cfg) -> None:
        self.cfg = cfg
        self.logger = setup_logging(cfg["log_dir"], cfg["log"]["level"])
        self.timeline_transition_lock = asyncio.Lock()
        self.broadcast_lock = asyncio.Lock()
        self.state_revision = 0

        self.safety = SafetyManager(cfg)
        self.relay = RelayClient(
            cfg["relay"]["url"],
            reconnect_delay_s=float(cfg["relay"]["reconnect_delay_s"]),
            on_event=self.on_relay_event,
            on_action=self.on_relay_action,
            on_output_target_lost=self._block_disconnected_output,
        )
        self.llm = LLM(cfg)
        self.camera = Camera(cfg)
        self.audio = AudioManager(
            cfg, on_text=self.on_audio_text, on_moan=self.on_audio_moan
        )
        self.loop = GameLoop(cfg, self.llm, self.safety, self.relay, self.camera, self.audio)
        timeline_cfg = cfg["timeline"]
        replay_root = Path(str(timeline_cfg["replay_dir"]))
        if not replay_root.is_absolute():
            replay_root = PROJECT_ROOT / replay_root
        self.replay_store = ReplayStore(replay_root)
        self.timeline_session = SessionController(
            game_loop=self.loop,
            store=self.replay_store,
            seed_factory=lambda: secrets.randbits(63),
            strength_jitter=int(timeline_cfg["strength_jitter"]),
            cycle_gap_policy=CycleGapPolicy.from_dict(timeline_cfg["cycle_gap"]),
            waveform_policy=str(timeline_cfg["waveform_policy"]),
            manifest_metadata_factory=self._timeline_manifest_metadata,
        )
        self.loop.timeline_session = self.timeline_session
        self.loop.on_ai_turn = self.broadcast_chat  # AI 主动回合推送到页面聊天区

        story_cfg = cfg["story"]
        max_source_bytes = int(float(story_cfg["max_source_mb"]) * 1024 * 1024)
        self.story_import_directory = _story_data_directory(
            story_cfg["import_dir"], "story import directory"
        )
        self.story_source_store = PinnedStorySourceStore(
            self.story_import_directory, project_root=PROJECT_ROOT
        )
        story_analysis_directory = _story_data_directory(
            story_cfg["analysis_dir"], "story analysis directory"
        )
        self.story_source_loader = StorySourceLoader(max_bytes=max_source_bytes)
        self.story_source_max_bytes = max_source_bytes
        self.story_analysis_store = AnalysisStore(story_analysis_directory)
        preparation_directory = _story_data_directory(
            str((story_analysis_directory / "preparation").relative_to(PROJECT_ROOT)),
            "story preparation directory")
        self.story_preparation_store = PreparationStore(preparation_directory)
        self.story_preparation = None
        self.story_preparation_task = None
        self.story_prepared_book = None
        self.story_prepared_identity: _StoryAnalysisInspection | None = None
        self.story_preparation_progress = _missing_preparation()
        self.story_preparation_start_revision = 0
        self.story_reader_identity_invalidated = False
        self.story_preparation_operations = {}
        self.story_start_operations = {}
        self.story_analysis_lookups: dict[
            tuple[str, str, _StoryRuntimeIdentity], AnalysisLookup
        ] = {}
        self.story_sources: dict[str, _StorySourceRecord] = {}
        self.active_story_source_id: str | None = None
        self.story_source_generation = 0
        self.story_planning_task: asyncio.Task | None = None
        self.story_planning_context: _StoryPlanningContext | None = None
        self.story_next_in_flight = False
        self.story_transition_interrupted = False
        self.story_runtime_owner: _StoryRuntimeOwner | None = None
        self.story_source_store_task: asyncio.Task | None = None
        self.story_source_io_tasks: set[asyncio.Task] = set()
        self.story_cleanup_tasks: set[asyncio.Task] = set()
        self.story_import_requests: set[asyncio.Task] = set()
        self.story_shutting_down = False
        self.story_runtime_identity_revision = 0
        self.story_runtime_identity: _StoryRuntimeIdentity | None = None
        self.story_dlc_version = self._current_story_dlc_version()
        self.story_seed_factory = lambda: secrets.randbits(63)
        self.story_planner_signature = self._story_runtime_signature()
        self.story_runtime_identity = _StoryRuntimeIdentity(
            revision=self.story_runtime_identity_revision,
            signature=self.story_planner_signature,
        )
        self.chapter_planner = self._build_story_planner(
            self.story_planner_signature
        )
        self.novel_session = NovelSessionController(
            self.timeline_session,
            source_encoding="auto",
            analysis_version=OFFLINE_ANALYSIS_VERSION,
            dlc_version=self.story_dlc_version,
        )

        self.ws_clients: set[WebSocket] = set()
        self.tasks: list[asyncio.Task] = []
        self.auto_opened = False
        self.sensors_on = False
        self.sensor_watch_task: asyncio.Task | None = None
        self.layout: dict = {}  # 前端上报的三栏布局（监测/调试用）
        # 传感器运行时开关（不持久化；初始跟随 config.enabled）
        self.sensor_switches: dict[str, bool] = {
            "camera": bool(self.cfg["camera"].get("enabled", False)),
            "audio": bool(self.cfg["audio"].get("enabled", False)),
        }

    def _current_story_dlc_version(self) -> str:
        current = dlc_provenance(
            self.cfg,
            project_root=PROJECT_ROOT,
            waveform_policy=self.timeline_session.waveform_policy,
        )
        self.story_dlc_version = current
        return current

    def _story_runtime_identity_revision_value(self) -> int:
        revision = getattr(self, "story_runtime_identity_revision", 0)
        if isinstance(revision, bool) or not isinstance(revision, int) or revision < 0:
            revision = 0
            self.story_runtime_identity_revision = revision
        return revision

    def _invalidate_story_runtime_identity(self) -> None:
        self.story_preparation_start_revision = getattr(self, "story_preparation_start_revision", 0) + 1
        self.story_prepared_book = None
        progress = getattr(self, "story_preparation_progress", None)
        if progress is not None and progress.status == "ready":
            self._publish_preparation_now(replace(progress, status="failed", error_code="preparation_conditions_changed"))
        novel = getattr(self, "novel_session", None)
        if novel is not None and novel.plan is not None:
            self.story_reader_identity_invalidated = True
        context = getattr(self, "story_preparation", None)
        if context is not None and self.timeline_transition_lock.locked():
            self._cancel_story_preparation_now("identity")
        self.story_runtime_identity_revision = (
            self._story_runtime_identity_revision_value() + 1
        )
        self.story_runtime_identity = None

    def _ensure_story_runtime_identity(self) -> _StoryRuntimeIdentity:
        revision = self._story_runtime_identity_revision_value()
        current = getattr(self, "story_runtime_identity", None)
        if isinstance(current, _StoryRuntimeIdentity) and current.revision == revision:
            live_signature = self._story_runtime_signature(
                dlc_version=current.signature.dlc_version
            )
            if live_signature == current.signature:
                return current
            self._invalidate_story_runtime_identity()
            revision = self._story_runtime_identity_revision_value()
        dlc_version = str(getattr(self, "story_dlc_version", "") or "")
        identity = _StoryRuntimeIdentity(
            revision=revision,
            signature=self._story_runtime_signature(dlc_version=dlc_version),
        )
        self.story_runtime_identity = identity
        return identity

    def _adopt_story_runtime_identity(
        self,
        signature: _StoryRuntimeSignature,
        *,
        expected_revision: int,
    ) -> _StoryRuntimeIdentity | None:
        if self._story_runtime_identity_revision_value() != expected_revision:
            return None
        current = getattr(self, "story_runtime_identity", None)
        revision = expected_revision
        if (
            isinstance(current, _StoryRuntimeIdentity)
            and current.revision == expected_revision
            and current.signature != signature
        ):
            self._invalidate_story_runtime_identity()
            revision = self._story_runtime_identity_revision_value()
        identity = _StoryRuntimeIdentity(revision=revision, signature=signature)
        self.story_runtime_identity = identity
        self.story_dlc_version = signature.dlc_version
        return identity

    def _story_runtime_identity_matches(
        self, identity: _StoryRuntimeIdentity
    ) -> bool:
        current = getattr(self, "story_runtime_identity", None)
        if (
            not isinstance(current, _StoryRuntimeIdentity)
            or current != identity
            or self._story_runtime_identity_revision_value() != identity.revision
        ):
            return False
        live_signature = self._story_runtime_signature(
            dlc_version=identity.signature.dlc_version
        )
        if live_signature != identity.signature:
            self._invalidate_story_runtime_identity()
            return False
        return True

    async def _derive_story_runtime_identity_offloop(
        self, *, owned_io: set[asyncio.Task] | None = None,
    ) -> _StoryRuntimeIdentity | None:
        for attempt in range(2):
            revision = self._story_runtime_identity_revision_value()
            signature_seed = self._story_runtime_signature(dlc_version="")
            cfg_snapshot = deepcopy(self.cfg)
            waveform_policy = self.timeline_session.waveform_policy
            task = self._track_story_io(
                asyncio.to_thread(
                    _story_dlc_version_for_snapshot,
                    cfg_snapshot,
                    project_root=PROJECT_ROOT,
                    waveform_policy=waveform_policy,
                ),
                name=f"story-runtime-identity-{attempt}",
            )
            if owned_io is None:
                dlc_version = await asyncio.shield(task)
            else:
                owned_io.add(task)
                dlc_version, cancelled = await self._await_story_io_task(task)
                if cancelled:
                    raise asyncio.CancelledError()
            if not isinstance(dlc_version, str) or not dlc_version:
                raise RuntimeError("story runtime identity returned an invalid result")
            signature = replace(signature_seed, dlc_version=dlc_version)
            if self._story_runtime_identity_revision_value() != revision:
                continue
            if (
                self._story_runtime_signature(dlc_version=dlc_version)
                != signature
            ):
                self._invalidate_story_runtime_identity()
                continue
            return self._adopt_story_runtime_identity(
                signature, expected_revision=revision
            )
        return None

    @staticmethod
    def _story_analysis_cache_identity(
        record: _StorySourceRecord,
        key: AnalysisKey,
        runtime_identity: _StoryRuntimeIdentity,
    ) -> tuple[str, str, _StoryRuntimeIdentity]:
        return record.source_id, key.digest(), runtime_identity

    def _cached_story_analysis(
        self, record: _StorySourceRecord
    ) -> AnalysisLookup:
        identity = getattr(self, "story_runtime_identity", None)
        if not isinstance(identity, _StoryRuntimeIdentity):
            return AnalysisLookup("missing", None)
        if not self._story_runtime_identity_matches(identity):
            return AnalysisLookup("missing", None)
        try:
            key = offline_analysis_key(
                record.story, identity.signature.dlc_version
            )
        except (TypeError, ValueError):
            return AnalysisLookup("missing", None)
        lookups = getattr(self, "story_analysis_lookups", None)
        if not isinstance(lookups, dict):
            return AnalysisLookup("missing", None)
        lookup = lookups.get(
            self._story_analysis_cache_identity(record, key, identity)
        )
        return (
            lookup
            if isinstance(lookup, AnalysisLookup)
            else AnalysisLookup("missing", None)
        )

    def _publish_story_analysis(
        self,
        record: _StorySourceRecord,
        key: AnalysisKey,
        lookup: AnalysisLookup,
        runtime_identity: _StoryRuntimeIdentity,
    ) -> None:
        lookups = getattr(self, "story_analysis_lookups", None)
        if not isinstance(lookups, dict):
            lookups = {}
            self.story_analysis_lookups = lookups
        # ``invalid`` belongs only to the caller that performed quarantine.
        published = (
            lookup
            if lookup.status in ("ready", "missing")
            else AnalysisLookup("missing", None)
        )
        lookups[
            self._story_analysis_cache_identity(
                record, key, runtime_identity
            )
        ] = published

    async def _inspect_story_analysis_offloop(
        self, record: _StorySourceRecord, *, owned_io: set[asyncio.Task] | None = None,
    ) -> _StoryAnalysisInspection:
        captured_identity = self._ensure_story_runtime_identity()
        cfg_snapshot = deepcopy(self.cfg)
        project_root = PROJECT_ROOT
        waveform_policy = self.timeline_session.waveform_policy
        generation = self.story_source_generation
        task = self._track_story_io(
            asyncio.to_thread(
                _inspect_import_story_analysis,
                cfg_snapshot,
                project_root=project_root,
                waveform_policy=waveform_policy,
                analysis_store=self.story_analysis_store,
                story=record.story,
            ),
            name=f"story-analysis-inspect-{record.source_id}",
        )
        if owned_io is None:
            inspected = await asyncio.shield(task)
        else:
            owned_io.add(task)
            inspected, cancelled = await self._await_story_io_task(task)
            if cancelled:
                raise asyncio.CancelledError()
        if not isinstance(inspected, _StoryImportInspection):
            raise RuntimeError("story analysis inspection returned an invalid result")
        inspection_identity = _StoryRuntimeIdentity(
            revision=captured_identity.revision,
            signature=replace(
                captured_identity.signature, dlc_version=inspected.dlc_version
            ),
        )
        current_identity = await self._derive_story_runtime_identity_offloop(owned_io=owned_io)
        inspection = _StoryAnalysisInspection(
            key=inspected.key,
            dlc_version=inspected.dlc_version,
            source_generation=generation,
            runtime_identity=inspection_identity,
            lookup=inspected.lookup,
        )
        if (
            current_identity == inspection_identity
            and self.story_source_generation == generation
            and _story_record(self, record.source_id) is record
            and self._story_runtime_identity_matches(inspection_identity)
        ):
            self._publish_story_analysis(
                record,
                inspected.key,
                inspected.lookup,
                inspection_identity,
            )
        return inspection

    def _story_analysis_inspection_is_current(
        self,
        record: _StorySourceRecord,
        inspection: _StoryAnalysisInspection,
    ) -> bool:
        if (
            self.story_source_generation != inspection.source_generation
            or _story_record(self, record.source_id) is not record
            or not self._story_runtime_identity_matches(
                inspection.runtime_identity
            )
        ):
            return False
        try:
            current_key = offline_analysis_key(
                record.story,
                inspection.runtime_identity.signature.dlc_version,
            )
        except (TypeError, ValueError):
            return False
        return current_key == inspection.key

    def _story_lookup_for_inspection(
        self,
        record: _StorySourceRecord,
        inspection: _StoryAnalysisInspection,
    ) -> AnalysisLookup:
        if self._story_analysis_inspection_is_current(record, inspection):
            return inspection.lookup
        return self._cached_story_analysis(record)

    async def _refresh_active_story_analysis(self) -> None:
        record = _active_story_record(self)
        if record is None:
            return
        try:
            await self._inspect_story_analysis_offloop(record)
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.exception("unexpected story analysis refresh failure")

    def _story_runtime_signature(
        self, *, dlc_version: str | None = None
    ) -> _StoryRuntimeSignature:
        model = str(getattr(self.llm, "model", "") or "").strip()
        transport = getattr(self.llm, "client", self.llm)
        return _StoryRuntimeSignature(
            client_identity=(id(self.llm), id(transport)),
            parameter_identity=canonical_sha256(self.llm.structured_identity(max_tokens=12000))
                if callable(getattr(self.llm, "structured_identity", None)) else "unavailable",
            waveform_identity=canonical_sha256(self.safety.presets),
            local_settings_identity=canonical_sha256({"speeds": self.cfg["story"]["reading_speed_cpm"],
                "jitter": self.cfg["timeline"]["strength_jitter"], "cycle_gap": self.cfg["timeline"]["cycle_gap"]}),
            model=model,
            prompt_version=OFFLINE_ANALYSIS_VERSION,
            dlc_version=(
                self._current_story_dlc_version()
                if dlc_version is None
                else dlc_version
            ),
            waveforms=tuple(sorted(self.safety.presets)),
            caps=tuple(
                # Planning uses the configured starting range. During playback the
                # output coordinator enforces the current runtime and device limits.
                (channel, min(100, self.safety.caps[channel]))
                for channel in ("A", "B")
            ),
            locations=tuple(
                (
                    channel,
                    str(
                        (self.cfg["device_channels"].get(channel) or {}).get(
                            "location"
                        )
                        or channel
                    ).strip()
                    or channel,
                )
                for channel in ("A", "B")
            ),
        )

    def _build_story_planner(
        self, signature: _StoryRuntimeSignature
    ) -> ChapterPlanner:
        return ChapterPlanner(
            self.llm,
            waveform_registry=self.safety.presets,
            effective_caps=dict(signature.caps),
            channel_locations=dict(signature.locations),
            reading_speed_cpm=self.cfg["story"]["reading_speed_cpm"],
            cycle_gap_policy=CycleGapPolicy.from_dict(
                self.cfg["timeline"]["cycle_gap"]
            ),
            safety_adapter=self.safety,
            model_identity=signature.model,
            prompt_version=signature.prompt_version,
            dlc_version=signature.dlc_version,
            strength_jitter=int(self.cfg["timeline"]["strength_jitter"]),
        )

    def _ensure_story_planner_current(
        self, signature: _StoryRuntimeSignature | None = None
    ) -> _StoryRuntimeSignature:
        signature = signature or self._story_runtime_signature()
        if getattr(self, "story_planner_signature", None) != signature:
            if self.story_planning_task is not None:
                raise _StoryConflict(
                    "story_planning_active", "a story chapter is already being planned"
                )
            if self.timeline_session.to_state().status.value != "idle":
                raise _StoryConflict(
                    "story_runtime_busy", "story runtime is already active"
                )
            pending = self.chapter_planner.cancel_pending()
            if pending:
                raise _StoryConflict(
                    "story_runtime_busy", "story planner is still shutting down"
                )
            self.chapter_planner = self._build_story_planner(signature)
            self.story_planner_signature = signature
        return signature

    def _story_runtime_is_busy(self) -> bool:
        planning = self.story_planning_task
        session = self.timeline_session.to_state()
        return (
            self.story_shutting_down
            or self.story_runtime_owner is not None
            or planning is not None
            or session.status.value != "idle"
            or bool(self.loop.autopilot)
        )

    def _acquire_story_runtime_owner(self, kind: str) -> _StoryRuntimeOwner:
        if not self.timeline_transition_lock.locked():
            raise RuntimeError("story runtime owner requires the transition lock")
        if self.story_runtime_owner is not None:
            raise _StoryConflict(
                "story_runtime_busy", "story runtime is already reserved"
            )
        owner = _StoryRuntimeOwner(kind=kind)
        self.story_runtime_owner = owner
        return owner

    def _release_story_runtime_owner(
        self, owner: _StoryRuntimeOwner | None
    ) -> None:
        if not self.timeline_transition_lock.locked():
            raise RuntimeError("story runtime owner requires the transition lock")
        if owner is not None and self.story_runtime_owner is owner:
            self.story_runtime_owner = None

    def _track_story_task(
        self,
        awaitable,
        *,
        collection: set[asyncio.Task],
        name: str,
    ) -> asyncio.Task:
        task = asyncio.create_task(awaitable, name=name)
        collection.add(task)

        def forget(completed: asyncio.Task) -> None:
            collection.discard(completed)
            if not completed.cancelled():
                completed.exception()

        task.add_done_callback(forget)
        return task

    def _track_story_io(self, awaitable, *, name: str) -> asyncio.Task:
        return self._track_story_task(
            awaitable, collection=self.story_source_io_tasks, name=name
        )

    def _track_story_cleanup(self, awaitable, *, name: str) -> asyncio.Task:
        return self._track_story_task(
            awaitable, collection=self.story_cleanup_tasks, name=name
        )

    def _schedule_story_owner_release(
        self, owner: _StoryRuntimeOwner | None
    ) -> asyncio.Task:
        async def release() -> None:
            async with self.timeline_transition_lock:
                self._release_story_runtime_owner(owner)

        kind = owner.kind if owner is not None else "none"
        return self._track_story_cleanup(
            release(), name=f"story-owner-release-{kind}"
        )

    def _schedule_story_planning_cleanup(
        self, planning_task: asyncio.Task | None
    ) -> asyncio.Task:
        async def cleanup() -> None:
            pending: tuple[asyncio.Task, ...] = ()
            async with self.timeline_transition_lock:
                if (
                    planning_task is not None
                    and self.story_planning_task is planning_task
                ):
                    pending = self._cancel_story_planning_now()
            await self._settle_story_planning(pending)

        return self._track_story_cleanup(
            cleanup(), name="story-planning-cleanup"
        )

    def _schedule_story_import_cleanup(
        self, transaction: _StoryImportTransaction
    ) -> asyncio.Task:
        async def cleanup() -> None:
            delete_task: asyncio.Task | None = None
            try:
                if transaction.stored is None:
                    try:
                        stored_result = await asyncio.shield(
                            transaction.store_task
                        )
                        if isinstance(stored_result, StoredStorySource):
                            transaction.stored = stored_result
                    except Exception:
                        pass
                if transaction.inspect_task is not None:
                    with contextlib.suppress(Exception):
                        await asyncio.shield(transaction.inspect_task)
                if not transaction.committed and transaction.record is not None:
                    async with self.timeline_transition_lock:
                        record = transaction.record
                        if self.story_sources.get(record.source_id) is record:
                            self.story_sources.pop(record.source_id, None)
                            if self.active_story_source_id == record.source_id:
                                self.active_story_source_id = (
                                    transaction.previous_active_source_id
                                )
                            if (
                                self.story_source_generation
                                == transaction.source_generation + 1
                            ):
                                self.story_source_generation = (
                                    transaction.source_generation
                                )
                if transaction.stored is not None and not transaction.committed:
                    stored = transaction.stored
                    delete_task = self._track_story_io(
                        asyncio.to_thread(self.story_source_store.delete, stored),
                        name=f"story-source-store-delete-{stored.source_id}",
                    )
                    try:
                        await asyncio.shield(delete_task)
                    except Exception:
                        self.logger.exception(
                            "failed to remove unregistered story source"
                        )
            finally:
                async with self.timeline_transition_lock:
                    if self.story_source_store_task in (
                        transaction.store_task,
                        transaction.inspect_task,
                        delete_task,
                    ):
                        self.story_source_store_task = None
                    self.story_import_requests.discard(transaction.request_task)
                    self._release_story_runtime_owner(transaction.owner)

        source_id = (
            transaction.stored.source_id
            if transaction.stored is not None
            else "pending"
        )
        return self._track_story_cleanup(
            cleanup(), name=f"story-import-cleanup-{source_id}"
        )

    def _publish_preparation_now(self, progress):
        aliases = {
            "preparation_safety_failed": "chapter_plan_safety_rejected",
            "preparation_request_failed": "preparation_model_invalid_response",
            "preparation_failed": "preparation_model_invalid_response",
        }
        public_codes = {
            "preparation_incomplete", "preparation_cache_changed", "preparation_conditions_changed",
            "adjustments_storage_failed", "adjustments_too_large", "adjustments_invalid", "adjustments_identity_changed",
            "preparation_storage_failed", "preparation_budget_exhausted", "preparation_retry_later",
            "preparation_scene_too_large", "preparation_cancelled", "preparation_start_stale",
            "chapter_plan_safety_rejected", "story_runtime_busy",
        } | {"preparation_model_" + code for code in (
            "invalid_response", "transient", "authentication", "request_too_large", "output_truncated", "refused")}
        code = aliases.get(progress.error_code, progress.error_code)
        if code is not None and code not in public_codes:
            code = "preparation_model_invalid_response"
        progress = replace(progress, error_code=code)
        progress = replace(progress, start_revision=self.story_preparation_start_revision)
        self.story_preparation_progress = progress
        for operation, previous in tuple(self.story_preparation_operations.items()):
            if previous.task_id == progress.task_id:
                self.story_preparation_operations[operation] = progress

    async def _inspect_story_preparation_inputs(self, record, inspection, *, planner=None, owned_io=None):
        """Build immutable planning inputs without blocking the loop or its lock."""
        if inspection.lookup.status != "ready" or inspection.lookup.story_map is None:
            return inspection
        def calculate():
            signature = inspection.runtime_identity.signature
            selected = planner or self._build_story_planner(signature)
            story_map = inspection.lookup.story_map
            fingerprint = intent_fingerprint(record.story, story_map, inspection.key, selected)
            legacy = intent_fingerprint(record.story, story_map, inspection.key, selected, legacy_waveforms=True)
            store = self.story_preparation_store
            for chapter in story_map.chapters:
                store.migrate_legacy(fingerprint, legacy, record.story, chapter, selected)
            if planner is None:
                selected, fingerprint = self._best_story_preparation_cache(
                    record.story, story_map, inspection.key, signature, selected, fingerprint, legacy)
            return replace(inspection, preparation_planner=selected, preparation_fingerprint=fingerprint)
        task = self._track_story_io(asyncio.to_thread(calculate), name="story-preparation-identity")
        if owned_io is not None:
            owned_io.add(task)
        result, cancelled = await self._await_story_io_task(task)
        if cancelled:
            raise asyncio.CancelledError()
        return result

    def _best_story_preparation_cache(self, story, story_map, key, signature,
                                      selected, fingerprint, legacy):
        store = self.story_preparation_store

        def coverage(cache_key, planner):
            saved = 0
            for chapter in story_map.chapters:
                prefix = store.inspect(cache_key, story, chapter, planner)
                saved += prefix.saved_units
                if prefix.status != "complete":
                    break
            return saved

        best = coverage(fingerprint, selected)
        total = sum(len(chapter.scenes) for chapter in story_map.chapters)
        if best == total:
            return selected, fingerprint
        # Old cache files do not store their planning caps. Find candidates by
        # their exact keys, then validate requests using those original caps.
        for legacy_waveforms in (False, True):
            candidates = historical_cap_fingerprints(
                story, story_map, key, selected, legacy_waveforms=legacy_waveforms)
            for (cap_a, cap_b), prior in store.historical_candidates(
                    story_map.chapters[0], candidates, excluding=(fingerprint, legacy)):
                historical = self._build_story_planner(
                    replace(signature, caps=(("A", cap_a), ("B", cap_b))))
                saved = coverage(prior, historical)
                if saved > best:
                    if legacy_waveforms:
                        canonical = intent_fingerprint(story, story_map, key, historical)
                        for chapter in story_map.chapters:
                            store.migrate_legacy(canonical, prior, story, chapter, historical)
                        prior, saved = canonical, coverage(canonical, historical)
                        if saved <= best:
                            continue
                    if saved == total:
                        return historical, prior
                    best, selected, fingerprint = saved, historical, prior
        return selected, fingerprint

    async def _inspect_imported_preparation(self, record):
        generation = self.story_source_generation
        revision = self.story_preparation_start_revision
        existing_book = self.story_prepared_book
        try:
            await self._restore_imported_preparation(record)
        except (OSError, AdjustmentError, PreparationError) as error:
            code = error.code if isinstance(error, (AdjustmentError, PreparationError)) else "preparation_storage_failed"
            async with self.timeline_transition_lock:
                if (self.active_story_source_id == record.source_id
                        and self.story_source_generation == generation
                        and self.story_preparation_start_revision == revision
                        and self.story_prepared_book is existing_book
                        and self.novel_session.to_state().status.value == "idle"
                        and self.story_preparation is None and not self.story_shutting_down):
                    self.story_prepared_book = None
                    self._publish_preparation_now(replace(self.story_preparation_progress,
                        status="failed", phase="idle", error_code=code))
            raise

    async def _restore_imported_preparation(self, record):
        inspection = await self._inspect_story_analysis_offloop(record)
        inspection = await self._inspect_story_preparation_inputs(record, inspection)
        if inspection.preparation_planner is None:
            return
        async def checkpoint():
            async with self.timeline_transition_lock:
                if (self.active_story_source_id != record.source_id
                        or not self._story_analysis_inspection_is_current(record, inspection)
                        or self.story_preparation is not None or self.story_shutting_down):
                    raise PreparationError("preparation_conditions_changed")
        async def read(chapter):
            await checkpoint()
            task = self._track_story_io(asyncio.to_thread(self.story_preparation_store.inspect,
                inspection.preparation_fingerprint, record.story, chapter,
                inspection.preparation_planner), name="story-import-prefix-read")
            result, cancelled = await self._await_story_io_task(task)
            if cancelled:
                raise asyncio.CancelledError()
            await checkpoint()
            return result
        async def forbidden(*args):
            raise PreparationError("preparation_incomplete")
        preparer = WholeBookPreparer(story=record.story, story_map=inspection.lookup.story_map,
            fingerprint=inspection.preparation_fingerprint, planner=inspection.preparation_planner,
            store=self.story_preparation_store, seed_factory=self.story_seed_factory,
            checkpoint=checkpoint, commit=forbidden, publish=forbidden, read=read,
            progress=self.story_preparation_progress)
        lookups = await preparer.inspect_prefixes()
        await checkpoint()
        if lookups and all(lookup.status == "complete" for lookup in lookups):
            # This path verifies source bytes, resolves every chapter locally and
            # restores CSV state; it never starts playback or invokes the model.
            try:
                await self._prepared_chapter_local(record.source_id, inspection.lookup.story_map.chapters[0].id)
            except AdjustmentError as error:
                # Local restoration publishes a ready book and its recoverable CSV
                # error before execution validation rejects playback. Import can
                # expose that repair state, but stale/other failures still propagate.
                async with self.timeline_transition_lock:
                    if not (self.active_story_source_id == record.source_id
                            and self._story_analysis_inspection_is_current(record, inspection)
                            and self.story_prepared_book is not None
                            and self.story_preparation_progress.status == "ready"
                            and self.story_preparation_progress.adjustments_error == error.code
                            and self.novel_session.to_state().status.value == "idle"
                            and self.story_preparation is None and not self.story_shutting_down):
                        raise
            return
        saved_units = 0
        for lookup in lookups:
            saved_units += lookup.saved_units
            if lookup.status != "complete":
                break
        async with self.timeline_transition_lock:
            self._publish_preparation_now(replace(self.story_preparation_progress,
                total_chapters=len(lookups), completed_chapters=0,
                total_units=sum(len(c.scenes) for c in inspection.lookup.story_map.chapters),
                saved_units=saved_units))

    async def _settle_preparation_for_mutation(self, reason):
        async with self.timeline_transition_lock:
            cleanup = self._cancel_story_preparation_now(reason)
        if cleanup is not None:
            await asyncio.shield(cleanup)

    def _start_story_preparation(self, record, inspection, operation_id):
        if not self.timeline_transition_lock.locked():
            raise RuntimeError("preparation reservation requires transition lock")
        if self.active_story_source_id != record.source_id or not self._story_analysis_inspection_is_current(record, inspection):
            raise PreparationError("preparation_conditions_changed")
        previous = self.story_preparation_operations.get(operation_id)
        if previous is not None:
            return previous
        story_map = inspection.lookup.story_map
        if inspection.lookup.status != "ready" or story_map is None:
            raise PreparationError("preparation_incomplete")
        planner = inspection.preparation_planner
        fingerprint = inspection.preparation_fingerprint
        if planner is None or fingerprint is None:
            raise PreparationError("preparation_conditions_changed")
        current = self.story_preparation
        if current is not None:
            if (not current.cancelled and current.source_id == record.source_id
                    and current.fingerprint == fingerprint and current.runtime_identity == inspection.runtime_identity):
                self.story_preparation_operations[operation_id] = self.story_preparation_progress
                return self.story_preparation_progress
            raise _StoryConflict("story_runtime_busy", "preparation cleanup is still active")
        if self._story_runtime_is_busy():
            raise _StoryConflict("story_runtime_busy", "story runtime is active")
        owner = self._acquire_story_runtime_owner("preparation")
        self.story_preparation_start_revision += 1
        context = _StoryPreparationContext(secrets.token_hex(16), operation_id, record.source_id,
            self.story_source_generation, inspection.runtime_identity, owner, fingerprint,
            story_map, planner, PreparationBudget(), self.story_preparation_start_revision)
        self.story_preparation = context
        self.story_prepared_book = None
        progress = PreparationProgress(context.task_id, record.source_id, context.generation,
            context.start_revision, "preparing", len(story_map.chapters), 0,
            sum(len(c.scenes) for c in story_map.chapters), 0, None, None, None, "idle", 0, None)
        self.story_preparation_operations[operation_id] = progress
        self._publish_preparation_now(progress)
        self.story_preparation_task = asyncio.create_task(self._run_story_preparation(context),
            name="story-whole-book-preparation")
        return progress

    async def _ensure_story_adjustments_file(self, record, story_map, book, planner, owned_io=None):
        def prepare_csv():
            path = ensure_adjustments_file(self.story_preparation_store, record.story, story_map, book)
            try:
                candidate = (book if book.adjusted_units else restore_adjustments(
                    self.story_preparation_store, record.story, story_map, book, planner))
                return candidate, path, None
            except (AdjustmentError, ChapterPlanSafetyError) as error:
                # Keep the correction entry available, but never start with silently reverted values.
                code = error.code if isinstance(error, AdjustmentError) else "chapter_plan_safety_rejected"
                return book, path, code
        task = self._track_story_io(asyncio.to_thread(prepare_csv), name="story-csv-restore")
        if owned_io is not None:
            owned_io.add(task)
        result, cancelled = await self._await_story_io_task(task)
        if cancelled:
            raise asyncio.CancelledError()
        return result

    async def _run_story_preparation(self, context):
        record = _story_record(self, context.source_id)
        owned_io = set()

        def assert_current_context():
            if context.cancelled or self.story_shutting_down:
                raise asyncio.CancelledError()
            if (self.story_preparation is not context or self.story_runtime_owner is not context.runtime_owner
                    or self.story_source_generation != context.generation
                    or self.active_story_source_id != context.source_id
                    or _story_record(self, context.source_id) is not record
                    or not self._story_runtime_identity_matches(context.runtime_identity)):
                raise PreparationError("preparation_conditions_changed")

        async def checkpoint():
            async with self.timeline_transition_lock:
                assert_current_context()

        async def io_call(method, chapter, *args):
            async with self.timeline_transition_lock:
                assert_current_context()
                io = self._track_story_io(asyncio.to_thread(method, context.fingerprint,
                    record.story, chapter, context.planner, *args), name="story-preparation-io")
                owned_io.add(io)
            result, cancelled = await self._await_story_io_task(io)
            async with self.timeline_transition_lock:
                if cancelled or context.cancelled:
                    raise asyncio.CancelledError()
                assert_current_context()
            return result

        async def read(chapter):
            return await io_call(self.story_preparation_store.inspect, chapter)

        async def commit(chapter, batches):
            return await io_call(self.story_preparation_store.save, chapter, batches)

        async def publish(progress):
            async with self.timeline_transition_lock:
                assert_current_context()
                self._publish_preparation_now(progress)
            await self.broadcast()

        preparer = WholeBookPreparer(story=record.story, story_map=context.story_map,
            fingerprint=context.fingerprint, planner=context.planner, store=self.story_preparation_store,
            seed_factory=self.story_seed_factory, checkpoint=checkpoint, commit=commit, publish=publish,
            read=read, progress=self.story_preparation_progress)
        try:
            candidate = await preparer.prepare(context.budget)
            inspection = await self._inspect_story_analysis_offloop(record, owned_io=owned_io)
            async with self.timeline_transition_lock:
                assert_current_context()
                source_io = self._track_story_io(asyncio.to_thread(_verify_story_source_file,
                    record, self.story_source_max_bytes), name="story-preparation-source-read")
                owned_io.add(source_io)
            _, cancelled = await self._await_story_io_task(source_io)
            if cancelled:
                raise asyncio.CancelledError()
            candidate = await preparer.load_local(candidate)
            candidate, csv_path, csv_error = await self._ensure_story_adjustments_file(record, context.story_map, candidate, context.planner, owned_io)
            inspection = await self._inspect_story_preparation_inputs(record, inspection,
                planner=context.planner, owned_io=owned_io)
            async with self.timeline_transition_lock:
                assert_current_context()
                if (not self._story_analysis_inspection_is_current(record, inspection)
                        or inspection.preparation_fingerprint != context.fingerprint):
                    raise PreparationError("preparation_cache_changed")
                if context.budget.remaining() <= 0:
                    raise PreparationError("preparation_budget_exhausted")
                if any(not task.done() for task in self.story_source_io_tasks):
                    raise PreparationError("preparation_storage_failed")
                for plan in candidate.plans.values():
                    context.planner.validate_plan(plan)
                self.chapter_planner = context.planner
                self.story_planner_signature = context.runtime_identity.signature
                self.story_prepared_book = candidate
                self.story_prepared_identity = inspection
                self._publish_preparation_now(replace(preparer.progress, status="ready", phase="idle", error_code=None, adjustments_path=csv_path, adjustments_error=csv_error, adjusted_units=candidate.adjusted_units))
        except asyncio.CancelledError:
            async with self.timeline_transition_lock:
                if self.story_preparation is context:
                    self._publish_preparation_now(replace(self.story_preparation_progress,
                        status="cancelled", phase="idle", error_code="preparation_cancelled"))
        except Exception as error:
            code = (error.code if isinstance(error, PreparationError) else
                    "chapter_plan_safety_rejected" if isinstance(error, ChapterPlanSafetyError) else
                    "preparation_storage_failed" if isinstance(error, PreparationStorageError) else
                    "preparation_model_" + error.code if isinstance(error, StructuredResponseError) else
                    "preparation_model_invalid_response")
            async with self.timeline_transition_lock:
                if self.story_preparation is context:
                    self.story_prepared_book = None
                    self._publish_preparation_now(replace(self.story_preparation_progress,
                        status="failed", phase="idle", error_code=code))
        finally:
            if owned_io:
                await asyncio.gather(*owned_io, return_exceptions=True)
            async with self.timeline_transition_lock:
                if self.story_preparation is context:
                    self.story_preparation = None
                    self.story_preparation_task = None
                    self._release_story_runtime_owner(context.runtime_owner)
            await self.broadcast()

    def _cancel_story_preparation_now(self, reason):
        context = getattr(self, "story_preparation", None)
        if context is None:
            return None
        if not context.cancelled:
            context.cancelled = True
            self.story_preparation_start_revision += 1
            self.story_prepared_book = None
            self._publish_preparation_now(replace(self.story_preparation_progress,
                status="cancelling", error_code="preparation_cancelled"))
            self.story_preparation_task.cancel()
        task = self.story_preparation_task
        async def cleanup():
            await asyncio.gather(task, return_exceptions=True)
            async with self.timeline_transition_lock:
                if self.story_preparation is context:
                    self._publish_preparation_now(replace(self.story_preparation_progress,
                        status="cancelled", phase="idle", error_code="preparation_cancelled"))
                    self.story_preparation = None
                    self.story_preparation_task = None
                    self._release_story_runtime_owner(context.runtime_owner)
        return self._track_story_cleanup(cleanup(), name="story-preparation-cleanup")

    async def _prepared_chapter_local(self, source_id, chapter_id, *, expected_task_id=None,
            expected_generation=None, expected_start_revision=None) -> ValidatedChapterPlan:
        record = _story_record(self, source_id)
        if record is None:
            raise PreparationError("preparation_incomplete")
        expected = (expected_task_id, expected_generation, expected_start_revision)
        async with self.timeline_transition_lock:
            if any(value is not None for value in expected):
                progress = self.story_preparation_progress
                if (any(value is None for value in expected) or expected !=
                        (progress.task_id, self.story_source_generation, self.story_preparation_start_revision)
                        or progress.status != "ready"):
                    raise PreparationError("preparation_start_stale")
            if self.story_preparation is not None or self.story_shutting_down:
                raise _StoryConflict("story_runtime_busy", "preparation is still active")
            if self.story_reader_identity_invalidated:
                raise PreparationError("preparation_conditions_changed")
            generation = self.story_source_generation
            revision = self.story_preparation_start_revision
            existing = self.story_prepared_book
            preparation_context = self.story_preparation
        published_candidate = None

        def failure_is_current():
            return (self.active_story_source_id == source_id
                    and _story_record(self, source_id) is record
                    and self.story_source_generation == generation
                    and self.story_preparation_start_revision == revision
                    and self.story_preparation is preparation_context
                    and not self.story_shutting_down
                    and (self.story_prepared_book is existing
                         or self.story_prepared_book is published_candidate))

        try:
            inspection = await self._inspect_story_analysis_offloop(record)
            if self.story_reader_identity_invalidated:
                raise PreparationError("preparation_conditions_changed")
            if inspection.lookup.status != "ready" or inspection.lookup.story_map is None:
                raise PreparationError("preparation_cache_changed" if existing else "preparation_incomplete")
            story_map = inspection.lookup.story_map
            inspection = await self._inspect_story_preparation_inputs(record, inspection,
                planner=self.chapter_planner if existing else None)
            planner = inspection.preparation_planner
            fingerprint = inspection.preparation_fingerprint

            async def checkpoint():
                async with self.timeline_transition_lock:
                    if (self.active_story_source_id != source_id or self.story_source_generation != generation
                            or self.story_preparation_start_revision != revision or self.story_shutting_down
                            or self.story_preparation is not None
                            or not self._story_analysis_inspection_is_current(record, inspection)):
                        raise PreparationError("preparation_conditions_changed")

            async def read(chapter):
                await checkpoint()
                async with self.timeline_transition_lock:
                    task = self._track_story_io(asyncio.to_thread(self.story_preparation_store.inspect,
                        fingerprint, record.story, chapter, planner), name="story-local-read")
                result, cancelled = await self._await_story_io_task(task)
                if cancelled:
                    raise asyncio.CancelledError()
                await checkpoint()
                return result

            async def forbidden(*args):
                raise PreparationError("preparation_incomplete")

            preparer = WholeBookPreparer(story=record.story, story_map=story_map, fingerprint=fingerprint,
                planner=planner, store=self.story_preparation_store, seed_factory=self.story_seed_factory,
                checkpoint=checkpoint, commit=forbidden, publish=forbidden, read=read,
                progress=self.story_preparation_progress)
            # Read the original bytes as well as every intent file before permitting output.
            task = self._track_story_io(asyncio.to_thread(_verify_story_source_file,
                record, self.story_source_max_bytes), name="story-local-source-read")
            _, cancelled = await self._await_story_io_task(task)
            if cancelled:
                raise asyncio.CancelledError()
            candidate = await preparer.load_local(existing)
            candidate, csv_path, csv_error = await self._ensure_story_adjustments_file(record, story_map, candidate, planner)
            final = await self._inspect_story_analysis_offloop(record)
            final = await self._inspect_story_preparation_inputs(record, final, planner=planner)
            await checkpoint()
            async with self.timeline_transition_lock:
                if final.preparation_fingerprint != fingerprint or not self._story_analysis_inspection_is_current(record, final):
                    raise PreparationError("preparation_cache_changed")
                if chapter_id not in candidate.plans:
                    raise PreparationError("preparation_incomplete")
                self.story_prepared_book = candidate
                published_candidate = candidate
                self.story_prepared_identity = final
                self.chapter_planner = planner
                self.story_planner_signature = inspection.runtime_identity.signature
                self._publish_preparation_now(replace(self.story_preparation_progress,
                    source_id=source_id, generation=generation, status="ready", phase="idle", error_code=None,
                    adjustments_path=csv_path, adjustments_error=csv_error, adjusted_units=candidate.adjusted_units,
                    total_chapters=len(story_map.chapters), completed_chapters=len(story_map.chapters),
                    total_units=sum(len(c.scenes) for c in story_map.chapters),
                    saved_units=sum(len(c.scenes) for c in story_map.chapters)))
                _assert_story_execution_identity(self)
                return candidate.plans[chapter_id]
        except AdjustmentError:
            raise
        except ChapterPlanSafetyError:
            async with self.timeline_transition_lock:
                if failure_is_current():
                    self._publish_preparation_now(replace(self.story_preparation_progress,
                        status="failed", error_code="chapter_plan_safety_rejected"))
            raise
        except Exception as error:
            code = (error.code if isinstance(error, PreparationError) else
                    "preparation_storage_failed" if isinstance(error, (OSError, PreparationStorageError)) else
                    "preparation_cache_changed")
            async with self.timeline_transition_lock:
                if failure_is_current():
                    self.story_prepared_book = None
                    self._publish_preparation_now(replace(self.story_preparation_progress,
                        status="failed", error_code=code))
            if isinstance(error, (OSError, PreparationStorageError)):
                raise PreparationError(code) from error
            raise

    def _reserve_story_planning(
        self,
        record: _StorySourceRecord,
        story_map: StoryMap,
        chapter_id: str,
        speed: object,
        runtime_identity: _StoryRuntimeIdentity,
        *,
        allow_final_novel_unit: bool = False,
    ) -> tuple[asyncio.Task, _StoryPlanningContext]:
        if self.story_planning_task is not None:
            raise _StoryConflict(
                "story_planning_active", "a story chapter is already being planned"
            )
        if self.story_runtime_owner is not None:
            raise _StoryConflict(
                "story_runtime_busy", "story runtime configuration is changing"
            )
        active_timeline = self.timeline_session.to_state().status.value != "idle"
        if (
            self.loop.autopilot
            or (
                active_timeline
                and (
                    not allow_final_novel_unit
                    or self.novel_session.final_unit_transition() is None
                )
            )
        ):
            raise _StoryConflict(
                "story_runtime_busy", "story runtime is already active"
            )
        if self.active_story_source_id != record.source_id:
            raise _StoryConflict(
                "story_state_changed", "the selected story source changed"
            )
        if allow_final_novel_unit:
            runtime_signature = runtime_identity.signature
            if self.story_planner_signature != runtime_signature:
                raise _StoryConflict(
                    "story_state_changed", "story runtime changed before transition"
                )
        else:
            runtime_signature = self._ensure_story_planner_current(
                runtime_identity.signature
            )
        planner = self.chapter_planner
        runtime_owner = self._acquire_story_runtime_owner("planning")
        context = _StoryPlanningContext(
            generation=self.story_source_generation,
            source_id=record.source_id,
            chapter_id=chapter_id,
            speed=speed,
            planner=planner,
            story_map=story_map,
            runtime_identity=runtime_identity,
            runtime_signature=runtime_signature,
            runtime_owner=runtime_owner,
        )
        try:
            task = asyncio.create_task(
                planner.plan(
                    record.story,
                    story_map,
                    chapter_id,
                    speed=speed,
                    seed=self.story_seed_factory(),
                ),
                name=f"story-plan-{record.source_id}",
            )
        except BaseException:
            self._release_story_runtime_owner(runtime_owner)
            raise
        task.add_done_callback(
            lambda completed: (
                None if completed.cancelled() else completed.exception()
            )
        )
        self.story_planning_task = task
        self.story_planning_context = context
        return task, context

    def _release_story_planning(self, task: asyncio.Task | None) -> None:
        if task is not None and self.story_planning_task is task:
            context = self.story_planning_context
            self.story_planning_task = None
            self.story_planning_context = None
            if context is not None:
                self._release_story_runtime_owner(context.runtime_owner)

    def _cancel_story_planning_now(self) -> tuple[asyncio.Task, ...]:
        task = self.story_planning_task
        planner = (
            self.story_planning_context.planner
            if self.story_planning_context is not None
            else self.chapter_planner
        )
        pending: list[asyncio.Task] = []
        if task is not None and not task.done():
            task.cancel()
            pending.append(task)
        cancel_pending = getattr(planner, "cancel_pending", None)
        if callable(cancel_pending):
            pending.extend(cancel_pending())
        if task is not None:
            self.story_source_generation += 1
        context = self.story_planning_context
        self.story_planning_task = None
        self.story_planning_context = None
        if context is not None:
            self._release_story_runtime_owner(context.runtime_owner)
        return tuple(dict.fromkeys(pending))

    @staticmethod
    async def _settle_story_planning(tasks: tuple[asyncio.Task, ...]) -> None:
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    @staticmethod
    async def _await_story_io_task(
        task: asyncio.Task,
    ) -> tuple[object, bool]:
        """Await non-cancellable filesystem work and remember caller cancellation."""

        caller_cancelled = False
        while True:
            try:
                return await asyncio.shield(task), caller_cancelled
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is None or not current.cancelling():
                    raise
                caller_cancelled = True

    def _timeline_manifest_metadata(self) -> dict[str, str]:
        """Snapshot provenance when a new live session actually begins."""
        app_fingerprint = _app_version()
        dlc_fingerprint = dlc_provenance(
            self.cfg,
            project_root=PROJECT_ROOT,
            waveform_policy=self.timeline_session.waveform_policy,
        )
        dlc_version = str(
            self.cfg["character"].get("dlc_version") or dlc_fingerprint
        )
        return {
            "app_commit": app_fingerprint,
            "model": str(self.cfg["llm"].get("model") or "unconfigured"),
            "dlc_role": str(self.cfg["character"].get("role") or "default"),
            "dlc_profile": str(
                self.cfg["character"].get("profile") or "default"
            ),
            "dlc_version": dlc_version,
            "app_fingerprint": app_fingerprint,
            "dlc_fingerprint": dlc_fingerprint,
        }

    # ---------- 麦克风转写回调 ----------
    async def on_audio_text(self, text: str) -> None:
        self.loop.add_note(f"麦克风检测到玩家说：「{text}」")
        self.logger.info("麦克风信号已注入：%s", text)
        await self.broadcast()

    # ---------- 麦克风呻吟回调（无文字片段按电平分级） ----------
    async def on_audio_moan(self, kind: str, level: float) -> None:
        if kind == "high":
            self.loop.add_note(
                "麦克风检测到玩家发出较大的呻吟/惨叫（音量高）：应降低强度、安抚并关心，不要继续加码。"
            )
        else:
            self.loop.add_note(
                "麦克风检测到玩家发出普通呻吟/呜呜声（音量中等）：挑逗等级可逐渐增加，小幅加码。"
            )
        self.logger.info("麦克风呻吟信号注入：%s（%.3f）", kind, level)
        await self.broadcast()

    # ---------- 中继事件 ----------
    def _block_disconnected_output(self) -> None:
        self.loop.require_output_clear()
        video = getattr(self, "video_session", None)
        if video is not None and not video.closed:
            video.interrupt("device_disconnected")

    async def on_relay_event(self, event: str, payload: dict) -> None:
        if event == "slots_patch":
            # Replaying the cumulative cache here can turn an old waveform
            # amplitude into a new strength report once that waveform ends.
            # Only this event's delta for the selected device is authoritative.
            client_id = self.relay.first_client_id()
            generation = getattr(self.relay, "output_target_generation", None)
            if (client_id is not None and payload.get("client_id") == client_id
                    and payload.get("target_generation", generation) == generation):
                slot_id = self.relay.get_slot_id(client_id)
                for slot in payload.get("slots") or []:
                    if (isinstance(slot, dict) and slot_id is not None
                            and slot.get("slotId") == slot_id):
                        await self.loop.update_device_state(
                            slot.get("props"), slot.get("slotState")
                        )
        elif event == "client_attached" and not self.auto_opened:
            # 首次配对成功：AI 主动开场（挑逗 + 第一个轻微试探）
            self.auto_opened = True
            asyncio.create_task(self._auto_open_and_broadcast(self.relay.output_target_generation))
        if event == "output_target_ready":
            async with self.timeline_transition_lock:
                if (payload.get("target_generation") == self.relay.output_target_generation
                        and any(self.loop.output_coordinator.pending(channel).clear_required
                                for channel in ("A", "B"))):
                    try:
                        await self.loop.on_client_disconnected(preserve_novel=True)
                    finally:
                        await self.broadcast()
                    return
        if event in ("client_disconnected", "disconnected", "output_target_lost"):
            AppState._block_disconnected_output(self)
            async with self.timeline_transition_lock:
                self.story_preparation_start_revision = getattr(self, "story_preparation_start_revision", 0) + 1
                owner = self.story_runtime_owner
                if owner is not None and owner.kind == "transition":
                    self.story_transition_interrupted = True
                    planning = ()
                else:
                    planning = self._cancel_story_planning_now()
            await self._settle_story_planning(planning)
            try:
                async with self.timeline_transition_lock:
                    try:
                        await self.loop.on_client_disconnected(preserve_novel=True)
                    finally:
                        await self.set_sensors(False)
                self.logger.warning("设备控制链中断，已暂停输出并请求清零")
            finally:
                await self.broadcast()
            return
        await self.broadcast()

    async def _auto_open_and_broadcast(self, generation: int) -> None:
        try:
            # 配对成功后缓 3 秒再开场，给玩家反应时间
            await asyncio.sleep(3)
            if generation != self.relay.output_target_generation:
                return
            result = await self.loop.auto_open()
            await self.broadcast_chat(result)
            self.logger.info("AI 主动开场完成")
        except Exception as exc:  # noqa: BLE001
            self.logger.exception("主动开场失败: %s", exc)

    async def on_relay_action(self, action: int, client_id: str) -> None:
        await self.loop.handle_feedback(action, client_id)
        await self.broadcast()

    # ---------- 广播 ----------
    async def snapshot_state(self, *, refresh_analysis: bool = False) -> dict:
        if refresh_analysis:
            await self._refresh_active_story_analysis()
        async with self.broadcast_lock:
            self.state_revision += 1
            return self.build_state()

    async def broadcast(self) -> None:
        state = await self.snapshot_state()
        dead = []
        for ws in list(self.ws_clients):
            try:
                await ws.send_json({"type": "state", "data": state})
            except Exception:  # noqa: BLE001
                dead.append(ws)
        for ws in dead:
            self.ws_clients.discard(ws)

    async def send_state(self, ws: WebSocket) -> None:
        state = await self.snapshot_state(refresh_analysis=True)
        await ws.send_json({"type": "state", "data": state})

    async def broadcast_chat(self, result: dict) -> None:
        """把 AI 主动生成的台词推送到页面聊天区。"""
        dead = []
        for ws in list(self.ws_clients):
            try:
                await ws.send_json({"type": "chat", **result})
            except Exception:  # noqa: BLE001
                dead.append(ws)
        for ws in dead:
            self.ws_clients.discard(ws)

    def build_state(self) -> dict:
        state = self.loop.build_state()
        state["sensors_on"] = self.sensors_on
        state["sensors"] = dict(self.sensor_switches)
        state["relay"] = self.relay.to_state()
        state["audio"] = self.audio.to_state()
        state["layout"] = dict(self.layout)
        state["character"] = self.cfg["character"]["name"]
        state["config_info"] = {
            "model": self.cfg["llm"]["model"],
            "title": str(self.cfg["app"].get("title", "郊狼 · AI 驯服师")),
            "profile": str(self.cfg["character"].get("profile") or "调教"),
            "player_nick": str(self.cfg["character"].get("player_nick") or "小柳"),
            "version": _public_app_version(),
        }
        state["story"] = _story_full_state(self)
        state["state_revision"] = self.state_revision
        return state

    # ---------- 传感器开关（跟随自动运行；浏览器断开超时自动关） ----------
    async def set_sensors(self, on: bool) -> None:
        """自动运行开启时启动「开关为开」的传感器，关闭时全部停止（config.enabled 为初始默认）。"""
        self.sensors_on = bool(on)
        if on:
            if self.sensor_switches.get("camera"):
                await self.camera.start()
            else:
                await self.camera.stop()
            if self.sensor_switches.get("audio"):
                await self.audio.start()
            else:
                await self.audio.stop()
        else:
            await self.camera.stop()
            await self.audio.stop()

    def _on_ws_clients_change(self) -> None:
        """有浏览器接入：重启传感器（自动运行开着时）；全断开：延迟关传感器。"""
        if self.ws_clients:
            if self.sensor_watch_task:
                self.sensor_watch_task.cancel()
                self.sensor_watch_task = None
            if self.loop.autopilot and not self.sensors_on:
                asyncio.create_task(self.set_sensors(True))
        elif self.sensor_watch_task is None:
            self.sensor_watch_task = asyncio.create_task(self._watch_sensors_idle())

    async def _watch_sensors_idle(self) -> None:
        timeout = float(self.cfg["app"].get("sensor_idle_timeout_s", 30))
        try:
            await asyncio.sleep(timeout)
        finally:
            self.sensor_watch_task = None
        if not self.ws_clients:
            self.logger.info("浏览器已断开 %.0fs，自动关闭摄像头/麦克风", timeout)
            await self.set_sensors(False)
            await self.broadcast()

    async def _sensor_watchdog(self) -> None:
        """看门狗：开关开着但传感器没在跑且有错误时，每 15s 自动重试启动（拔插设备自恢复）。"""
        while True:
            await asyncio.sleep(15)
            try:
                if not self.sensors_on:
                    continue
                cam_bad = (
                    self.sensor_switches.get("camera")
                    and not self.camera.has_frame()
                    and bool(self.camera.error)
                )
                mic_bad = (
                    self.sensor_switches.get("audio")
                    and not self.audio.to_state().get("running")
                    and bool(self.audio.error)
                )
                if cam_bad or mic_bad:
                    self.logger.info("传感器看门狗重试启动（摄像头=%s 麦克风=%s）", cam_bad, mic_bad)
                    await self.set_sensors(True)
                    await self.broadcast()
            except Exception:  # noqa: BLE001
                self.logger.exception("传感器看门狗异常")

    # ---------- 生命周期 ----------
    async def start_background(self) -> None:
        self.tasks.append(asyncio.create_task(self.relay.run()))
        self.tasks.append(asyncio.create_task(self._sensor_watchdog()))
        # 配置里自动运行开着时，启动真正的循环任务（此前只置状态、不启动任务，
        # 导致重启后「假开真停」：AI 一直不说话）
        if self.loop.autopilot:
            async with self.timeline_transition_lock:
                await self.loop.set_autopilot(True)
                # 自动运行开着也只在「已有浏览器接入」时才启动传感器；
                # 无浏览器时不占摄像头/麦克风，等页面连上后由 _on_ws_clients_change 再启动
                if self.ws_clients:
                    await self.set_sensors(True)
        self.loop.start_observe_loop()

    async def shutdown(self) -> None:
        cleanup = asyncio.create_task(
            self._shutdown_cleanup(), name="app-state-shutdown-cleanup"
        )
        caller_cancelled = False
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is None or not current.cancelling():
                    break
                caller_cancelled = True
            except BaseException:
                break
        if caller_cancelled:
            if not cleanup.cancelled():
                cleanup.exception()
            raise asyncio.CancelledError
        return cleanup.result()

    async def _shutdown_cleanup(self) -> None:
        observe_task = self.loop.observe_task
        self.loop.stop_observe_loop()
        primary_error: BaseException | None = None
        try:
            async with self.timeline_transition_lock:
                self.story_shutting_down = True
                preparation_cleanup = self._cancel_story_preparation_now("shutdown")
                planning = self._cancel_story_planning_now()
            async with self.timeline_transition_lock:
                # Process shutdown is always abnormal lifecycle termination: live
                # work and replay playback clear output but never create an archive.
                try:
                    await self.loop.stop_timeline_session()
                except BaseException as exc:
                    primary_error = exc
                try:
                    await self.set_sensors(False)
                except BaseException as exc:
                    if primary_error is None:
                        primary_error = exc

                if (
                    primary_error is not None
                    or self.cfg["safety"]["auto_clear_on_disconnect"]
                ):
                    try:
                        await self.loop.estop()
                    except BaseException as exc:
                        self.logger.exception(
                            "shutdown estop fallback failed: %s", exc
                        )
        finally:
            await self._settle_story_planning(planning)
            if preparation_cleanup is not None:
                await asyncio.shield(preparation_cleanup)
            settle_replay_io = getattr(
                self.timeline_session, "settle_store_io", None
            )
            if callable(settle_replay_io):
                await settle_replay_io()
            imports = tuple(
                task
                for task in self.story_import_requests
                if task is not asyncio.current_task()
            )
            if imports:
                await asyncio.gather(*imports, return_exceptions=True)
            remaining_store = self.story_source_store_task
            if remaining_store is not None and not remaining_store.done():
                await asyncio.gather(remaining_store, return_exceptions=True)
            while True:
                story_tasks = tuple(
                    task
                    for task in (
                        *self.story_cleanup_tasks,
                        *self.story_source_io_tasks,
                    )
                    if task is not asyncio.current_task() and not task.done()
                )
                if not story_tasks:
                    break
                await asyncio.gather(*story_tasks, return_exceptions=True)
            background = list(self.tasks)
            if self.sensor_watch_task is not None:
                background.append(self.sensor_watch_task)
                self.sensor_watch_task = None
            if observe_task is not None:
                background.append(observe_task)
            unique_tasks = tuple(dict.fromkeys(background))
            for task in unique_tasks:
                if task is not asyncio.current_task() and not task.done():
                    task.cancel()
            if unique_tasks:
                await asyncio.gather(*unique_tasks, return_exceptions=True)
            self.tasks.clear()
            close_analysis_store = getattr(
                self.story_analysis_store, "close", None
            )
            if callable(close_analysis_store):
                close_analysis_store()
            preparation_store = getattr(self, "story_preparation_store", None)
            if preparation_store is not None:
                preparation_store.close()
            self.story_source_store.close()
            close_client = getattr(getattr(self.llm, "client", None), "aclose", None)
            if callable(close_client):
                await close_client()

        if primary_error is not None:
            raise primary_error


def make_app() -> FastAPI:
    cfg = load_config()
    state = AppState(cfg)
    app = FastAPI(title="AI Coyote Tamer")
    preview_store = PreviewStore(state.story_import_directory.parent / "presentation_previews")
    install_preview_routes(app, preview_store, lambda key: _story_record(state, key), state.story_source_max_bytes)
    from .video.api import install_video_routes
    install_video_routes(app, state, state.story_import_directory.parent / "video")

    @app.on_event("startup")
    async def startup() -> None:
        await state.start_background()
        state.logger.info(
            "启动完成。Web: http://%s:%s  dry_run=%s",
            cfg["app"]["host"], cfg["app"]["port"], cfg["app"]["dry_run"],
        )

    @app.on_event("shutdown")
    async def shutdown() -> None:
        await state.shutdown()

    # ---------- 页面 ----------
    @app.get("/")
    async def index() -> Response:
        # 托管 React 前端构建产物；未构建时给出一句构建提示
        if (FRONTEND_DIST / "index.html").exists():
            return FileResponse(FRONTEND_DIST / "index.html")
        return Response(
            "前端尚未构建：请在 frontend\\ 目录执行 npm install && npm run build",
            media_type="text/plain; charset=utf-8",
        )

    @app.get("/index.html")
    async def index_html() -> RedirectResponse:
        """收藏夹/手输带 index.html 的地址时别 404，重定向回首页。"""
        return RedirectResponse("/")

    # React 构建产物的静态资源（存在时才挂载）
    if (FRONTEND_DIST / "assets").exists():
        app.mount("/assets", StaticFiles(directory=FRONTEND_DIST / "assets"), name="assets")

    @app.get("/api/state")
    async def api_state() -> JSONResponse:
        return JSONResponse(await state.snapshot_state(refresh_analysis=True))

    # ---------- 离线小说来源 / 阅读器 / 会话 ----------
    @app.post("/api/story/import")
    async def api_story_import(
        file: UploadFile = File(...), encoding: str = Form("auto")
    ) -> JSONResponse:
        preview_info = None
        try:
            if Path(file.filename or "").suffix.lower() == ".pptx":
                if encoding != "auto":
                    raise StorySourceError("PPTX does not accept text encoding overrides")
                # UploadFile spools large uploads to disk. ZIP seeks read only the
                # bounded directory and slide XML, never the media payloads.
                task = state._track_story_io(asyncio.to_thread(load_pptx_story,
                    file.filename, file.file, max_text_bytes=state.story_source_max_bytes),
                    name="presentation-text-import")
                story, cancelled = await state._await_story_io_task(task)
                if cancelled:
                    raise asyncio.CancelledError()
                # Best-effort visual cache, independent of semantic preparation identity.
                # A preview failure must never discard existing text analysis/CSV.
                try:
                    preview_task = state._track_story_io(asyncio.to_thread(preview_store.ingest, file.file, story),
                        name="presentation-original-cache")
                    preview_info, preview_cancelled = await state._await_story_io_task(preview_task)
                    if preview_cancelled:
                        raise asyncio.CancelledError()
                except (PreviewError, OSError):
                    state.logger.warning("presentation preview original unavailable; text import continues")
                encoding = "utf-8"  # Stored/replayed source is the UTF-8 text snapshot.
            else:
                source_bytes = await file.read(state.story_source_max_bytes + 1)
                story = state.story_source_loader.load(
                    file.filename or "", source_bytes, encoding=encoding
                )
        except (OSError, OverflowError, StorySourceError, TypeError, ValueError):
            return JSONResponse(
                {"code": "story_import_invalid", "error": "story source is invalid"},
                status_code=400,
            )
        transaction: _StoryImportTransaction | None = None
        record: _StorySourceRecord | None = None
        lookup: AnalysisLookup | None = None
        analysis_key: AnalysisKey | None = None
        analysis_dlc_version: str | None = None
        response: JSONResponse | None = None
        caller_cancelled = False
        request_task = asyncio.current_task()
        if request_task is None:
            return JSONResponse(
                {"code": "story_import_failed", "error": "story import failed"},
                status_code=500,
            )
        await state._settle_preparation_for_mutation("source")
        async with state.timeline_transition_lock:
            if state._story_runtime_is_busy():
                return _story_transition_error(
                    state,
                    _StoryConflict(
                        "story_runtime_busy", "story runtime is already active"
                    ),
                )
            cfg_snapshot = deepcopy(state.cfg)
            project_root = PROJECT_ROOT
            waveform_policy = state.timeline_session.waveform_policy
            owner = state._acquire_story_runtime_owner("import")
            source_generation = state.story_source_generation
            previous_active_source_id = state.active_story_source_id
            try:
                store_task = state._track_story_io(
                    asyncio.to_thread(state.story_source_store.store, story),
                    name=f"story-source-store-{story.source_sha256[:12]}",
                )
            except Exception:
                state._release_story_runtime_owner(owner)
                state.logger.exception("unexpected story source store failure")
                return JSONResponse(
                    {
                        "code": "story_import_failed",
                        "error": "story source could not be stored",
                    },
                    status_code=500,
                )
            transaction = _StoryImportTransaction(
                owner=owner,
                request_task=request_task,
                source_generation=source_generation,
                previous_active_source_id=previous_active_source_id,
                store_task=store_task,
            )
            state.story_source_store_task = store_task
            state.story_import_requests.add(request_task)
        try:
            try:
                stored_result, was_cancelled = await state._await_story_io_task(
                    transaction.store_task
                )
                caller_cancelled = caller_cancelled or was_cancelled
                if not isinstance(stored_result, StoredStorySource):
                    raise StorySourceStorageError(
                        "story source store returned an invalid result"
                    )
                transaction.stored = stored_result
            except StorySourceStorageError:
                response = JSONResponse(
                    {
                        "code": "story_import_failed",
                        "error": "story source could not be stored",
                    },
                    status_code=500,
                )
            except Exception:
                state.logger.exception("unexpected story source store failure")
                response = JSONResponse(
                    {
                        "code": "story_import_failed",
                        "error": "story source could not be stored",
                    },
                    status_code=500,
                )
            if (
                transaction.stored is not None
                and response is None
                and not caller_cancelled
            ):
                stored = transaction.stored
                record = _StorySourceRecord(
                    source_id=stored.source_id,
                    story=story,
                    encoding=encoding,
                    storage_path=stored.path,
                    preview_file_sha256=preview_info["file_sha256"] if preview_info else None,
                )
                transaction.record = record
                transaction.inspect_task = state._track_story_io(
                    asyncio.to_thread(
                        _inspect_import_story_analysis,
                        cfg_snapshot,
                        project_root=project_root,
                        waveform_policy=waveform_policy,
                        analysis_store=state.story_analysis_store,
                        story=story,
                    ),
                    name=f"story-analysis-inspect-{stored.source_id}",
                )
                state.story_source_store_task = transaction.inspect_task
                try:
                    inspected_result, was_cancelled = await state._await_story_io_task(
                        transaction.inspect_task
                    )
                    caller_cancelled = caller_cancelled or was_cancelled
                    if not isinstance(inspected_result, _StoryImportInspection):
                        raise RuntimeError(
                            "story analysis inspection returned an invalid result"
                        )
                    analysis_dlc_version = inspected_result.dlc_version
                    analysis_key = inspected_result.key
                    lookup = inspected_result.lookup
                except Exception:
                    state.logger.exception(
                        "unexpected story analysis inspection failure"
                    )
                    response = JSONResponse(
                        {
                            "code": "story_import_failed",
                            "error": "story source could not be inspected",
                        },
                        status_code=500,
                    )
            if (
                record is not None
                and lookup is not None
                and analysis_key is not None
                and analysis_dlc_version is not None
                and response is None
                and not caller_cancelled
            ):
                async with state.timeline_transition_lock:
                    runtime_changed = (
                        state.story_runtime_owner is not owner
                        or state.story_shutting_down
                        or state.story_source_generation != source_generation
                        or state.story_planning_task is not None
                        or state.timeline_session.to_state().status.value != "idle"
                        or bool(state.loop.autopilot)
                    )
                    if runtime_changed:
                        response = _story_transition_error(
                            state,
                            _StoryConflict(
                                "story_runtime_busy",
                                "story runtime changed during import",
                            ),
                        )
                    else:
                        try:
                            state.story_sources[record.source_id] = record
                            state.active_story_source_id = record.source_id
                            state.story_source_generation = source_generation + 1
                            state.story_prepared_book = None
                            state.story_reader_identity_invalidated = False
                            state.story_preparation_operations.clear()
                            state.story_start_operations.clear()
                            state.story_preparation_start_revision += 1
                            state.story_preparation_progress = _missing_preparation(record.source_id,
                                state.story_source_generation, state.story_preparation_start_revision)
                            runtime_identity = state._adopt_story_runtime_identity(
                                state._story_runtime_signature(
                                    dlc_version=analysis_dlc_version
                                ),
                                expected_revision=(
                                    state._story_runtime_identity_revision_value()
                                ),
                            )
                            if runtime_identity is None:
                                raise RuntimeError(
                                    "story runtime identity changed during import"
                                )
                            state._publish_story_analysis(
                                record,
                                analysis_key,
                                lookup,
                                runtime_identity,
                            )
                            transaction.committed = True
                        except Exception:
                            state.logger.exception(
                                "unexpected story source commit failure"
                            )
                            response = JSONResponse(
                                {
                                    "code": "story_import_failed",
                                    "error": "story source could not be committed",
                                },
                                status_code=500,
                            )
        except Exception:
            state.logger.exception("unexpected story import failure")
            response = JSONResponse(
                {"code": "story_import_failed", "error": "story import failed"},
                status_code=500,
            )
        finally:
            cleanup_task = state._schedule_story_import_cleanup(transaction)
            if not caller_cancelled and not request_task.cancelling():
                await asyncio.shield(cleanup_task)
        if caller_cancelled:
            raise asyncio.CancelledError
        if response is not None:
            return response
        if record is None or lookup is None:
            state.logger.error("story import completed without a public result")
            return JSONResponse(
                {"code": "story_import_failed", "error": "story import failed"},
                status_code=500,
            )
        try:
            await state._inspect_imported_preparation(record)
            await state.broadcast()
        except Exception:
            state.logger.exception("unexpected story import broadcast failure")
            return JSONResponse(
                {"code": "story_import_failed", "error": "story import failed"},
                status_code=500,
            )
        return JSONResponse(
            {
                "source": _story_source_payload(record),
                "analysis": _story_analysis_payload(
                    state,
                    record,
                    lookup.status,
                    dlc_version=analysis_dlc_version,
                ),
            }
        )

    @app.get("/api/story/{source_id}/analysis")
    async def api_story_analysis(source_id: str) -> JSONResponse:
        record = _story_record(state, source_id)
        if record is None:
            return _story_not_found_response()
        inspection = await state._inspect_story_analysis_offloop(record)
        lookup = state._story_lookup_for_inspection(record, inspection)
        if lookup.status != "ready":
            return _analysis_error_response(state, record, lookup)
        return JSONResponse(_story_analysis_payload(state, record, "ready"))

    @app.get("/api/story/{source_id}/chapters")
    async def api_story_chapters(source_id: str) -> JSONResponse:
        record = _story_record(state, source_id)
        if record is None:
            return _story_not_found_response()
        inspection = await state._inspect_story_analysis_offloop(record)
        lookup = state._story_lookup_for_inspection(record, inspection)
        if lookup.status != "ready" or lookup.story_map is None:
            return _analysis_error_response(state, record, lookup)
        return JSONResponse(
            {
                "source": _story_source_payload(record),
                "analysis": _story_analysis_payload(state, record, "ready"),
                "chapters": _story_chapters_payload(lookup.story_map),
            }
        )

    @app.get("/api/story/{source_id}/preparation")
    async def api_story_preparation_get(source_id: str):
        if _story_record(state, source_id) is None:
            return _story_not_found_response()
        return JSONResponse(asdict(state.story_preparation_progress))

    @app.post("/api/story/{source_id}/preparation")
    async def api_story_preparation_start(source_id: str, body: dict):
        record = _story_record(state, source_id)
        if record is None:
            return _story_not_found_response()
        operation_id = body.get("operation_id")
        if not isinstance(operation_id, str) or re.fullmatch(r"[!-~]{1,128}", operation_id) is None:
            return JSONResponse({"code": "preparation_start_stale"}, status_code=400)
        try:
            inspection = await state._inspect_story_analysis_offloop(record)
            inspection = await state._inspect_story_preparation_inputs(record, inspection)
            async with state.timeline_transition_lock:
                progress = state._start_story_preparation(record, inspection, operation_id)
            return JSONResponse(asdict(progress), status_code=202)
        except Exception as error:
            return _story_transition_error(state, error)

    @app.post("/api/story/{source_id}/adjustments/load")
    async def api_story_adjustments_load(source_id: str, file: UploadFile = File(...)):
        record = _story_record(state, source_id)
        if record is None:
            return _story_not_found_response()
        try:
            async with state.timeline_transition_lock:
                if state._story_runtime_is_busy() or state.novel_session.plan is not None:
                    raise _StoryConflict("story_runtime_busy", "finish reading before loading adjustments")
                if state.active_story_source_id != source_id or state.story_preparation_progress.status != "ready":
                    raise PreparationError("preparation_incomplete")
                _assert_story_execution_identity(state, validate_plans=False)
                book = state.story_prepared_book
                revision = state.story_preparation_start_revision
                generation = state.story_source_generation
                planner = state.chapter_planner
                story_map = state.story_prepared_identity.lookup.story_map
            payload = await file.read(MAX_ADJUSTMENT_BYTES + 1)
            # Parsing and constructing a candidate never mutates the live book.
            task = state._track_story_io(asyncio.to_thread(apply_adjustments,
                payload, record.story, story_map, book, planner), name="story-csv-validate")
            candidate, cancelled = await state._await_story_io_task(task)
            if cancelled:
                raise asyncio.CancelledError()
            async with state.timeline_transition_lock:
                if (state._story_runtime_is_busy() or state.novel_session.plan is not None
                        or state.story_prepared_book is not book
                        or state.active_story_source_id != source_id
                        or state.story_source_generation != generation
                        or state.story_preparation_start_revision != revision
                        or state.story_preparation_progress.status != "ready"):
                    raise PreparationError("preparation_conditions_changed")
                _assert_story_execution_identity(state, validate_plans=False)
                for plan in candidate.plans.values():
                    planner.validate_plan(plan)
                # One bounded atomic local replacement followed by the in-memory swap,
                # without an await where playback or a second load could interleave.
                save_adjustments(state.story_preparation_store, record.story, story_map, candidate)
                state.story_prepared_book = candidate
                state.story_preparation_start_revision += 1
                state._publish_preparation_now(replace(state.story_preparation_progress,
                    adjusted_units=candidate.adjusted_units, adjustments_error=None))
            await state.broadcast()
            return JSONResponse({"loaded_units": sum(len(p.plot_events) for p in candidate.plans.values())})
        except Exception as error:
            return _story_transition_error(state, error)

    @app.post("/api/story/{source_id}/preparation/cancel")
    async def api_story_preparation_cancel(source_id: str, body: dict):
        if _story_record(state, source_id) is None:
            return _story_not_found_response()
        async with state.timeline_transition_lock:
            progress = state.story_preparation_progress
            if progress.source_id != source_id or progress.task_id != body.get("task_id"):
                return _story_transition_error(state, PreparationError("preparation_start_stale"))
            state._cancel_story_preparation_now("user")
            return JSONResponse(asdict(state.story_preparation_progress))

    @app.post("/api/story/{source_id}/chapters/{chapter_id}/play")
    async def api_story_play(
        source_id: str, chapter_id: str, body: dict
    ) -> JSONResponse:
        record = _story_record(state, source_id)
        if record is None:
            return _story_not_found_response()
        operation = body.get("start_operation_id")
        if not isinstance(operation, str) or re.fullmatch(r"[!-~]{1,128}", operation) is None:
            return _story_transition_error(state, PreparationError("preparation_start_stale"))
        try:
            async with state.timeline_transition_lock:
                if operation in state.story_start_operations:
                    return JSONResponse(state.story_start_operations[operation])
                if state._story_runtime_is_busy():
                    raise _StoryConflict("story_runtime_busy", "story runtime is active")
            if body.get("speed", "standard") != "standard":
                raise PreparationError("preparation_conditions_changed")
            plan = await state._prepared_chapter_local(source_id, chapter_id,
                expected_task_id=body.get("expected_task_id"), expected_generation=body.get("expected_generation"),
                expected_start_revision=body.get("expected_start_revision"))
            async with state.timeline_transition_lock:
                if operation in state.story_start_operations:
                    return JSONResponse(state.story_start_operations[operation])
                if state._story_runtime_is_busy():
                    raise _StoryConflict("story_runtime_busy", "story runtime is active")
                expected = (body.get("expected_task_id"), body.get("expected_generation"),
                    body.get("expected_start_revision"))
                progress = state.story_preparation_progress
                if any(value is not None for value in expected):
                    if (any(value is None for value in expected) or expected !=
                            (progress.task_id, state.story_source_generation, state.story_preparation_start_revision)
                            or progress.status != "ready"):
                        raise PreparationError("preparation_start_stale")
                book = state.story_prepared_book
                if (progress.status != "ready" or _active_story_record(state) is not record
                        or book is None or book.plans.get(chapter_id) is not plan):
                    raise PreparationError("preparation_conditions_changed")
                _assert_story_execution_identity(state)
                lookup = state._cached_story_analysis(record)
                novel_state = await state.novel_session.start(plan, record.story, lookup.story_map,
                    source_encoding=record.encoding, dlc_version=state.story_planner_signature.dlc_version)
                payload = _novel_session_payload(novel_state)
                state.story_start_operations[operation] = deepcopy(payload)
        except Exception as error:
            return _story_transition_error(state, error)
        await state.broadcast()
        return JSONResponse(payload)

    @app.get("/api/story/reader")
    async def api_story_reader() -> JSONResponse:
        record = _active_story_record(state)
        if record is None:
            return JSONResponse(
                {"code": "story_reader_missing", "error": "no story is selected"},
                status_code=409,
            )
        inspection = await state._inspect_story_analysis_offloop(record)
        lookup = state._story_lookup_for_inspection(record, inspection)
        if lookup.status != "ready" or lookup.story_map is None:
            return _analysis_error_response(state, record, lookup)
        novel_state = state.novel_session.to_state()
        return JSONResponse(
            {
                "source": _story_source_payload(record),
                "analysis": _story_analysis_payload(state, record, "ready"),
                "session": _novel_session_payload(novel_state),
                "displayed_unit_ranges": _displayed_unit_ranges_payload(novel_state),
            }
        )

    @app.get("/api/story/reader/text")
    async def api_story_reader_text(start: int, end: int) -> JSONResponse:
        record = _active_story_record(state)
        if record is None:
            return JSONResponse(
                {"code": "story_reader_missing", "error": "no story is selected"},
                status_code=409,
            )
        inspection = await state._inspect_story_analysis_offloop(record)
        lookup = state._story_lookup_for_inspection(record, inspection)
        if lookup.status != "ready" or lookup.story_map is None:
            return _analysis_error_response(state, record, lookup)
        text = record.story.text
        if (
            start < 0
            or end < start
            or end > len(text)
            or end - start > _READER_SLICE_MAX_CHARS
        ):
            return JSONResponse(
                {"code": "reader_range_invalid", "error": "reader range is invalid"},
                status_code=400,
            )
        return JSONResponse(
            {
                "start": start,
                "end": end,
                "text_length": len(text),
                "text": text[start:end],
            }
        )

    @app.post("/api/story/pause")
    async def api_story_pause() -> JSONResponse:
        try:
            async with state.timeline_transition_lock:
                novel_state = await state.novel_session.pause()
                payload = _novel_session_payload(novel_state)
        except Exception as exc:
            return _story_transition_error(state, exc)
        await state.broadcast()
        return JSONResponse(payload)

    @app.post("/api/story/sessions/{session_id}/output-multiplier")
    async def api_story_output_multiplier(session_id: str, body: dict) -> JSONResponse:
        try:
            if state.timeline_session.to_state().session_id != session_id:
                raise NovelSessionError("小说阅读会话已改变")
            _assert_story_execution_identity(state, validate_plans=False)
            await state.timeline_session.set_output_multiplier(
                body.get("channel"), body.get("output_percent"), session_id=session_id,
            )
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        except (PreparationError, NovelSessionError) as exc:
            return _story_transition_error(state, exc)
        except RuntimeError:
            await state.broadcast()
            return JSONResponse({"code": "story_output_failed", "error": "小说会话已改变或强度更新未确认"}, status_code=409)
        await state.broadcast()
        return JSONResponse(_novel_session_payload(state.novel_session.to_state()))

    @app.post("/api/story/next")
    async def api_story_next() -> JSONResponse:
        if getattr(state, "story_next_in_flight", False):
            return _story_transition_error(
                state,
                _StoryConflict(
                    "story_next_stale", "a previous reader next request is active"
                ),
            )
        state.story_next_in_flight = True
        owner = None
        try:
            record = _active_story_record(state)
            current = state.novel_session.to_state()
            if record is None or current.chapter_id is None:
                raise PreparationError("preparation_incomplete")
            await state._prepared_chapter_local(record.source_id, current.chapter_id)
            async with state.timeline_transition_lock:
                _assert_story_execution_identity(state)
                transition = state.novel_session.final_unit_transition()
                if transition is None:
                    payload = _novel_session_payload(await state.novel_session.next())
                elif transition.next_chapter_id is None:
                    raise NovelSessionAtBookEndError("the novel session is at the final chapter")
                else:
                    owner = state._acquire_story_runtime_owner("transition")
                    state.story_transition_interrupted = False
            if owner is not None:
                plan = await state._prepared_chapter_local(record.source_id, transition.next_chapter_id)
                async def complete_transition():
                    prepared = None
                    persisted = False
                    try:
                        async with state.timeline_transition_lock:
                            _assert_story_execution_identity(state)
                            if state.novel_session.final_unit_transition() != transition:
                                raise PreparationError("preparation_conditions_changed")
                            output_percent = state.novel_session.to_state().output_percent
                            prepared = await state.novel_session.prepare_finish()
                        await state.novel_session.persist_finish(prepared)
                        persisted = True
                        async with state.timeline_transition_lock:
                            await state.novel_session.finalize_finish(prepared)
                            if state.story_transition_interrupted:
                                raise PreparationError("preparation_conditions_changed")
                            _assert_story_execution_identity(state)
                            return _novel_session_payload(await state.novel_session.start(plan, record.story,
                                transition.story_map, source_encoding=record.encoding,
                                dlc_version=state.story_planner_signature.dlc_version,
                                output_percent=output_percent))
                    except BaseException as error:
                        if persisted:
                            await state.novel_session.session_controller.fail_finish(prepared)
                            raise _StoryConflict("story_transition_interrupted",
                                "current chapter saved; next chapter not started") from error
                        raise
                    finally:
                        async with state.timeline_transition_lock:
                            state._release_story_runtime_owner(owner)
                payload = await state.loop._await_timeline_lifecycle(complete_transition)
        except asyncio.CancelledError:
            await asyncio.shield(state.broadcast())
            raise
        except Exception as error:
            await state.broadcast()
            return _story_transition_error(state, error)
        finally:
            async with state.timeline_transition_lock:
                state._release_story_runtime_owner(owner)
                state.story_next_in_flight = False
        await state.broadcast()
        return JSONResponse(payload)

    @app.post("/api/story/previous")
    async def api_story_previous() -> JSONResponse:
        if getattr(state, "story_next_in_flight", False):
            return _story_transition_error(state, _StoryConflict("story_next_stale", "reader transition active"))
        state.story_next_in_flight = True
        try:
            async with state.timeline_transition_lock:
                record = _active_story_record(state)
                current = state.novel_session.to_state()
                if record is None or not record.story.presentation_page_ends or current.chapter_id is None:
                    raise _StoryConflict("story_previous_unavailable", "previous is available for presentations only")
                expected = (state.timeline_session.to_state().session_id, state.story_source_generation,
                    state.story_preparation_start_revision, current.chapter_id, current.cursor, current.status)
            await state._prepared_chapter_local(record.source_id, current.chapter_id)
            async with state.timeline_transition_lock:
                live = state.novel_session.to_state()
                if (_active_story_record(state) is not record or expected != (
                        state.timeline_session.to_state().session_id, state.story_source_generation,
                        state.story_preparation_start_revision, live.chapter_id, live.cursor, live.status)):
                    raise _StoryConflict("story_next_stale", "reader session changed during previous request")
                _assert_story_execution_identity(state)
                if state.novel_session.to_state().cursor == 0:
                    raise _StoryConflict("story_at_first_page", "already at the first page")
                payload = _novel_session_payload(await state.novel_session.previous())
            await state.broadcast()
            return JSONResponse(payload)
        except Exception as error:
            await state.broadcast()
            return _story_transition_error(state, error)
        finally:
            state.story_next_in_flight = False

    @app.post("/api/story/resume")
    async def api_story_resume(body: dict) -> JSONResponse:
        try:
            record = _active_story_record(state)
            chapter_id = state.novel_session.to_state().chapter_id
            if record is None or chapter_id is None:
                raise PreparationError("preparation_incomplete")
            await state._prepared_chapter_local(record.source_id, chapter_id)
            async with state.timeline_transition_lock:
                _assert_story_execution_identity(state)
                novel_state = await state.novel_session.resume(body.get("from", "current"))
                payload = _novel_session_payload(novel_state)
        except Exception as exc:
            return _story_transition_error(state, exc)
        await state.broadcast()
        return JSONResponse(payload)

    @app.post("/api/story/finish")
    async def api_story_finish() -> JSONResponse:
        try:
            async def finish_transition() -> dict[str, object]:
                async with state.timeline_transition_lock:
                    prepared = await state.novel_session.prepare_finish()
                await state.novel_session.persist_finish(prepared)
                async with state.timeline_transition_lock:
                    summary = await state.novel_session.finalize_finish(prepared)
                    state.story_reader_identity_invalidated = False
                    state.story_start_operations.clear()
                    state.story_preparation_start_revision += 1
                    state._publish_preparation_now(state.story_preparation_progress)
                    return {
                        "replay": _replay_summary_payload(summary),
                        "session": _novel_session_payload(
                            state.novel_session.to_state()
                        ),
                    }

            payload = await state.loop._await_timeline_lifecycle(
                finish_transition
            )
        except Exception as exc:
            return _story_transition_error(state, exc)
        await state.broadcast()
        return JSONResponse(payload)

    # ---------- 时间线会话 / 重放 ----------
    @app.post("/api/session/start")
    async def api_session_start() -> JSONResponse:
        try:
            while True:
                wait_for_finish = False
                async with state.timeline_transition_lock:
                    wait_for_finish = (
                        state.timeline_session.archive_persistence_pending
                    )
                    if not wait_for_finish:
                        await state.loop.start_timeline_session()
                        await state.set_sensors(True)
                        payload = _session_payload(state.timeline_session)
                if not wait_for_finish:
                    break
                await state.timeline_session.wait_for_archive_persistence()
        except (RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        await state.broadcast()
        return JSONResponse(payload)

    @app.post("/api/session/pause")
    async def api_session_pause() -> JSONResponse:
        try:
            async with state.timeline_transition_lock:
                session_state = state.timeline_session.to_state()
                if session_state.mode != "autopilot":
                    raise RuntimeError("no live session to pause")
                await state.loop.set_autopilot(False)
                await state.set_sensors(False)
                payload = _session_payload(state.timeline_session)
        except (RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        await state.broadcast()
        return JSONResponse(payload)

    @app.post("/api/session/resume")
    async def api_session_resume(body: dict) -> JSONResponse:
        try:
            async with state.timeline_transition_lock:
                await state.loop.resume_timeline_session(body.get("cursor"))
                await state.set_sensors(True)
                payload = _session_payload(state.timeline_session)
        except (RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        await state.broadcast()
        return JSONResponse(payload)

    @app.post("/api/session/finish")
    async def api_session_finish() -> JSONResponse:
        try:
            async def finish_transition() -> dict[str, object]:
                async with state.timeline_transition_lock:
                    prepared = await state.loop.prepare_timeline_finish()
                    await state.set_sensors(False)
                await state.loop.persist_timeline_finish(prepared)
                async with state.timeline_transition_lock:
                    summary = await state.loop.finalize_timeline_finish(prepared)
                    return _replay_summary_payload(summary)

            payload = await state.loop._await_timeline_lifecycle(
                finish_transition
            )
        except (ReplayStoreError, RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        await state.broadcast()
        return JSONResponse(payload)

    @app.get("/api/replays")
    async def api_replays() -> JSONResponse:
        try:
            summaries = await state.timeline_session.run_store_io(
                state.replay_store.list, name="replay-list"
            )
        except ReplayStoreError as exc:
            return _timeline_error_response(exc)
        return JSONResponse([_replay_summary_payload(item) for item in summaries])

    @app.post("/api/replays/playback/pause")
    async def api_replay_pause() -> JSONResponse:
        try:
            async with state.timeline_transition_lock:
                await state.loop.pause_replay_session()
                payload = _session_payload(state.timeline_session)
        except (RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        await state.broadcast()
        return JSONResponse(payload)

    @app.post("/api/replays/playback/resume")
    async def api_replay_resume() -> JSONResponse:
        try:
            async with state.timeline_transition_lock:
                await state.loop.resume_replay_session()
                payload = _session_payload(state.timeline_session)
        except (RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        await state.broadcast()
        return JSONResponse(payload)

    @app.post("/api/replays/playback/stop")
    async def api_replay_stop() -> JSONResponse:
        try:
            async with state.timeline_transition_lock:
                if state.timeline_session.to_state().mode != "replay":
                    raise RuntimeError("no replay playback to stop")
                await state.loop.stop_timeline_session()
                payload = _session_payload(state.timeline_session)
        except (RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        await state.broadcast()
        return JSONResponse(payload)

    @app.post("/api/replays/{replay_id}/play")
    async def api_replay_play(replay_id: str, body: dict) -> JSONResponse:
        try:
            prepared = await state.timeline_session.prepare_replay(
                replay_id, cursor=body.get("cursor", 0)
            )
            async with state.timeline_transition_lock:
                if state.story_shutting_down:
                    raise RuntimeError("application is shutting down")
                session_state = await state.loop.start_prepared_replay_session(
                    prepared
                )
                payload = session_state.to_dict()
        except (ReplayStoreError, RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        await state.broadcast()
        return JSONResponse(payload)

    @app.get("/api/replays/{replay_id}/download")
    async def api_replay_download(replay_id: str) -> Response:
        try:
            archive_bytes = await state.timeline_session.run_store_io(
                _validated_replay_archive,
                state.replay_store,
                replay_id,
                name=f"replay-download-{replay_id}",
            )
        except (_ReplayNotFoundError, ReplayStoreError) as exc:
            return _timeline_error_response(exc)
        return Response(
            content=archive_bytes,
            media_type="application/zip",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{replay_id}.coyote-replay"'
                )
            },
        )

    @app.get("/api/qrcode.png")
    async def api_qrcode() -> Response:
        controller_id = state.relay.controller_id
        if not controller_id:
            return Response("中继未连接，暂无配对码", status_code=503, media_type="text/plain")
        lan_ip = cfg["relay"]["lan_ip"]
        if lan_ip == "auto":
            lan_ip = get_lan_ip()
        url = build_pair_url(cfg, lan_ip, controller_id)
        img = qrcode.make(url)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return Response(content=buf.getvalue(), media_type="image/png")

    @app.get("/api/pair_url")
    async def api_pair_url() -> JSONResponse:
        controller_id = state.relay.controller_id
        if not controller_id:
            return JSONResponse({"error": "中继未连接"}, status_code=503)
        lan_ip = cfg["relay"]["lan_ip"]
        if lan_ip == "auto":
            lan_ip = get_lan_ip()
        return JSONResponse({"url": build_pair_url(cfg, lan_ip, controller_id)})

    @app.get("/api/network")
    async def api_network() -> JSONResponse:
        """网络自检：本机 IP 列表 + 当前配对地址。"""
        controller_id = state.relay.controller_id
        lan_ip = cfg["relay"]["lan_ip"]
        if lan_ip == "auto":
            lan_ip = get_lan_ip()
        pair_url = (
            build_pair_url(cfg, lan_ip, controller_id) if controller_id else None
        )
        return JSONResponse(
            {
                "lan_ip": lan_ip,
                "all_ips": get_local_ips(),
                "pair_url": pair_url,
                "public_url": str(cfg["relay"].get("public_url") or ""),
                "relay_port": 9998,
                "hint": (
                    "手机浏览器打开 http://<电脑IP>:9998/ 若立即显示 "
                    "'WebSocket upgrade required' 说明链路通；超时说明被防火墙/热点隔离拦截。"
                ),
            }
        )

    # ---------- 控制 ----------
    @app.post("/api/chat")
    async def api_chat(body: dict) -> JSONResponse:
        result = await state.loop.handle_user_message(str(body.get("message", "")))
        await state.broadcast()
        return JSONResponse(result)

    @app.post("/api/estop")
    async def api_estop() -> JSONResponse:
        # Physical e-stop happens before waiting for API transition bookkeeping.
        result = await state.loop.estop()
        async with state.timeline_transition_lock:
            state._cancel_story_preparation_now("estop")
            state.story_preparation_start_revision = getattr(state, "story_preparation_start_revision", 0) + 1
            state.story_prepared_book = None
            await state.set_sensors(False)
        await state.broadcast()
        return JSONResponse(result)

    @app.post("/api/resume")
    async def api_resume() -> JSONResponse:
        try:
            async with state.timeline_transition_lock:
                result = await state.loop.resume()
        except (DeviceOutputError, RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        await state.broadcast()
        return JSONResponse(result)

    @app.post("/api/manual")
    async def api_manual(body: dict) -> JSONResponse:
        """手动控制：与 AI 指令走完全相同的安全链路。"""
        if not isinstance(body, dict) or "op" not in body:
            return JSONResponse({"error": "缺少 op"}, status_code=400)
        try:
            async with state.timeline_transition_lock:
                was_active = state.timeline_session.to_state().status.value != "idle"
                executed, dropped = await state.loop.execute_manual_action(body)
                if was_active:
                    await state.set_sensors(False)
        except (RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        await state.broadcast()
        return JSONResponse({"executed": executed, "dropped": dropped})

    @app.post("/api/device/channels")
    async def api_device_channels(body: dict) -> JSONResponse:
        async with state.timeline_transition_lock:
            preparation_cleanup = state._cancel_story_preparation_now("configuration")
        if preparation_cleanup is not None:
            await asyncio.shield(preparation_cleanup)
        """通道配件设置：{A:{name,location}, B:{...}}，保存到 device_channels.yaml。"""
        planning: tuple[asyncio.Task, ...] = ()
        owner: _StoryRuntimeOwner | None = None
        try:
            async with state.timeline_transition_lock:
                if (
                    state.timeline_session.to_state().status.value != "idle"
                    or state.loop.autopilot
                ):
                    raise _StoryConflict(
                        "story_runtime_busy", "story runtime is already active"
                    )
                if (
                    state.story_runtime_owner is not None
                    and state.story_runtime_owner.kind != "planning"
                ):
                    raise _StoryConflict(
                        "story_runtime_busy", "story runtime is already reserved"
                    )
                if state.story_planning_task is not None:
                    planning = state._cancel_story_planning_now()
                owner = state._acquire_story_runtime_owner("channels")
            await state._settle_story_planning(planning)
            async with state.timeline_transition_lock:
                if state.story_runtime_owner is not owner:
                    raise _StoryConflict(
                        "story_runtime_busy", "story runtime reservation changed"
                    )
                save_device_channels(cfg, body)
                state._invalidate_story_runtime_identity()
        except _StoryConflict as exc:
            return _story_transition_error(state, exc)
        except ValueError as exc:
            return JSONResponse({"error": str(exc)}, status_code=400)
        finally:
            release_task = state._schedule_story_owner_release(owner)
            await asyncio.shield(release_task)
        await state.broadcast()
        return JSONResponse({"ok": True, "device_channels": cfg["device_channels"]})

    @app.post("/api/device/channels/enabled")
    async def api_device_channel_enabled(body: dict) -> JSONResponse:
        """手动开关通道：{channel:"A", enabled:false}。关闭的通道拒绝一切动作并清零。"""
        ch = str(body.get("channel") or "").strip().upper()
        if ch not in ("A", "B"):
            return JSONResponse({"error": "channel 只能是 A 或 B"}, status_code=400)
        enabled = bool(body.get("enabled"))
        try:
            async with state.timeline_transition_lock:
                result = await state.loop.set_channel_enabled(ch, enabled)
                state.story_preparation_start_revision = getattr(state, "story_preparation_start_revision", 0) + 1
                owner = state.story_runtime_owner
                if owner is not None and owner.kind == "transition":
                    state.story_transition_interrupted = True
                if getattr(state, "novel_session", None) is not None and state.novel_session.plan is not None:
                    if state.timeline_session.archive_persistence_pending:
                        await state.loop.clear_output()
                    else:
                        await state.novel_session.pause()
                book = getattr(state, "story_prepared_book", None)
                if book is not None:
                    try:
                        for plan in book.plans.values():
                            state.chapter_planner.validate_plan(plan)
                    except ChapterPlanSafetyError:
                        state._publish_preparation_now(replace(state.story_preparation_progress,
                            status="failed", error_code="chapter_plan_safety_rejected"))
                    else:
                        state._publish_preparation_now(replace(state.story_preparation_progress, status="ready", error_code=None))
                save_device_channels(cfg, {ch: {"enabled": enabled}})
        except DeviceOutputError as exc:
            return JSONResponse(
                {"error": "通道物理清除失败"}, status_code=exc.status_code
            )
        except (RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        if result["dropped"]:
            return JSONResponse(
                {"error": "通道物理清除失败"},
                status_code=503,
            )
        await state.broadcast()
        return JSONResponse({"ok": True, "enabled_channels": state.safety.enabled})

    @app.post("/api/sensors")
    async def api_sensors(body: dict) -> JSONResponse:
        """运行时单独开关摄像头/麦克风：{camera: bool, audio: bool}（可只传一项；不持久化）。"""
        changed = False
        for key in ("camera", "audio"):
            if key in body and isinstance(body[key], bool):
                if state.sensor_switches.get(key) != body[key]:
                    state.sensor_switches[key] = body[key]
                    changed = True
        if changed:
            # 传感器正在运行时按最新开关重新对齐（关掉的立即停）
            if state.sensors_on:
                await state.set_sensors(True)
            await state.broadcast()
        return JSONResponse({"ok": True, "sensors": state.sensor_switches})

    @app.post("/api/history/clear")
    async def api_history_clear(body: dict) -> JSONResponse:
        """清空对话历史（模型上下文 + 页面记录由前端同步清）。"""
        try:
            async def clear_transition() -> None:
                prepared = None
                async with state.timeline_transition_lock:
                    session_state = state.timeline_session.to_state()
                    if (
                        session_state.mode == "autopilot"
                        and session_state.status.value != "idle"
                    ):
                        prepared = await state.loop.prepare_timeline_finish()
                        await state.set_sensors(False)
                    else:
                        state.loop.clear_history()
                        return
                await state.loop.persist_timeline_finish(prepared)
                async with state.timeline_transition_lock:
                    await state.loop.finalize_timeline_finish(prepared)
                    state.loop.clear_history()

            await state.loop._await_timeline_lifecycle(clear_transition)
        except (ReplayStoreError, RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        await state.broadcast()
        return JSONResponse({"ok": True})

    @app.post("/api/layout")
    async def api_layout(body: dict) -> JSONResponse:
        """前端上报三栏布局（调试/监测用）：{sidebar_w, control_w, inner_width, zoom}。"""
        try:
            state.layout = {
                "sidebar_w": float(body.get("sidebar_w", 0)),
                "control_w": float(body.get("control_w", 0)),
                "inner_width": float(body.get("inner_width", 0)),
                "zoom": float(body.get("zoom", 1.0)),
            }
        except (TypeError, ValueError):
            return JSONResponse({"error": "数值格式错误"}, status_code=400)
        return JSONResponse({"ok": True, "layout": state.layout})

    @app.post("/api/device/channels/cap")
    async def api_device_channel_cap(body: dict) -> JSONResponse:
        """调通道运行时强度上限（1~硬上限，不持久化）：{channel:"A", value:60}。"""
        ch = str(body.get("channel") or "").strip().upper()
        if ch not in ("A", "B"):
            return JSONResponse({"error": "channel 只能是 A 或 B"}, status_code=400)
        try:
            value = int(body.get("value", 100))
        except (TypeError, ValueError):
            return JSONResponse({"error": "value 必须是整数"}, status_code=400)
        owner = None
        try:
            async with state.timeline_transition_lock:
                current_owner = state.story_runtime_owner
                if current_owner is not None and current_owner.kind not in ("planning", "preparation", "transition"):
                    raise _StoryConflict("story_runtime_busy", "story runtime is reserved")
                if current_owner is None:
                    owner = state._acquire_story_runtime_owner("cap")
                result = await state.loop.set_runtime_cap(ch, value)
        except _StoryConflict as exc:
            return _story_transition_error(state, exc)
        except DeviceOutputError as exc:
            return JSONResponse(
                {"error": "运行时上限物理降档失败"},
                status_code=exc.status_code,
            )
        except (RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        finally:
            release_task = state._schedule_story_owner_release(owner)
            await asyncio.shield(release_task)
        if result["dropped"]:
            return JSONResponse(
                {"error": "运行时上限物理降档失败"},
                status_code=503,
            )
        await state.broadcast()
        return JSONResponse(
            {
                "ok": True,
                "user_caps": state.safety.user_caps,
                "effective_caps": {c: state.safety.cap_for(c) for c in ("A", "B")},
            }
        )

    @app.post("/api/character/profile")
    async def api_character_profile(body: dict) -> JSONResponse:
        """切换角色/风格：{role: "触手", profile: "调教"}，保存并热加载；目标 DLC 未安装时拒绝。"""
        requested_role = str(body.get("role") or "").strip()
        requested_profile = str(body.get("profile") or "").strip()
        owner: _StoryRuntimeOwner | None = None
        try:
            async def profile_transition() -> dict[str, object] | JSONResponse:
                nonlocal owner
                prepared = None
                await state._settle_preparation_for_mutation("profile")
                async with state.timeline_transition_lock:
                    active_session = state.timeline_session.to_state()
                    if (
                        state.story_runtime_owner is not None
                        or state.story_planning_task is not None
                        or (
                            active_session.mode in ("novel", "replay")
                            and active_session.status.value != "idle"
                        )
                    ):
                        return _story_transition_error(
                            state,
                            _StoryConflict(
                                "story_runtime_busy",
                                "story runtime is already active",
                            ),
                        )
                    owner = state._acquire_story_runtime_owner("profile")
                    candidate_cfg = deepcopy(cfg)
                    reload_character(candidate_cfg)
                    roles = {
                        item["name"]: item
                        for item in (
                            candidate_cfg["character"].get("roles") or []
                        )
                    }
                    role = requested_role or str(
                        candidate_cfg["character"].get("role") or ""
                    )
                    if role not in roles:
                        return JSONResponse(
                            {"error": f"未知角色，可用：{list(roles)}"},
                            status_code=400,
                        )
                    profiles = {
                        item["name"]: item["available"]
                        for item in roles[role]["profiles"]
                    }
                    profile = requested_profile or next(iter(profiles), "")
                    if profile not in profiles:
                        return JSONResponse(
                            {"error": f"未知风格版本，可用：{list(profiles)}"},
                            status_code=400,
                        )
                    if not profiles.get(profile, True):
                        return JSONResponse(
                            {
                                "error": (
                                    f"「{roles[role]['label']}·{profile}」的 DLC 未安装："
                                    "请先在「角色设置」导入对应 DLC 包。"
                                ),
                                "detail": "dlc_missing",
                            },
                            status_code=400,
                        )
                    session_state = state.timeline_session.to_state()
                    if (
                        session_state.mode == "autopilot"
                        and session_state.status.value != "idle"
                    ):
                        prepared = await state.loop.prepare_timeline_finish()
                        await state.set_sensors(False)
                    else:
                        state._invalidate_story_runtime_identity()
                        save_character_runtime(cfg, role=role, profile=profile)
                        return {
                            "ok": True,
                            "role": cfg["character"]["role"],
                            "profile": cfg["character"]["profile"],
                        }
                await state.loop.persist_timeline_finish(prepared)
                async with state.timeline_transition_lock:
                    if state.story_runtime_owner is not owner:
                        raise RuntimeError("profile transition ownership changed")
                    await state.loop.finalize_timeline_finish(prepared)
                    state._invalidate_story_runtime_identity()
                    save_character_runtime(cfg, role=role, profile=profile)
                    return {
                        "ok": True,
                        "role": cfg["character"]["role"],
                        "profile": cfg["character"]["profile"],
                    }

            result = await state.loop._await_timeline_lifecycle(
                profile_transition
            )
            if isinstance(result, JSONResponse):
                return result
            payload = result
        except (ReplayStoreError, RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        finally:
            release_task = state._schedule_story_owner_release(owner)
            await asyncio.shield(release_task)
        await state.broadcast()
        return JSONResponse(payload)

    @app.post("/api/character/nick")
    async def api_character_nick(body: dict) -> JSONResponse:
        """改玩家昵称：{nick: "..."}，保存并热加载。"""
        nick = str(body.get("nick") or "").strip()
        if not nick or len(nick) > 20:
            return JSONResponse({"error": "昵称不能为空且不超过 20 字"}, status_code=400)
        save_character_runtime(cfg, player_nick=nick)
        await state.broadcast()
        return JSONResponse({"ok": True, "player_nick": cfg["character"]["player_nick"]})

    @app.post("/api/dlc/import")
    @_guard_story_runtime_change(state)
    async def api_dlc_import(file: UploadFile = File(...)) -> JSONResponse:
        """导入 DLC：上传 .zip（解出全部 .md）或单个 .md → 拷进 content\\pack\\ 并自动接通 character.yaml。

        zip 可按 DLC 目录分组（支持仓库 zip 单层包装目录、一个 zip 含多个 DLC）；
        单个 md 从文件名解析主题（<主题>-角色提示词-<风格>.md）。不用重启：改完即热加载。
        """
        name = file.filename or ""
        low = name.lower()
        if not (low.endswith(".zip") or low.endswith(".md")):
            return JSONResponse({"error": "只支持 .zip 或 .md 文件"}, status_code=400)
        if low.endswith(".md") and not _dlc_leaf_name(name):
            return JSONResponse({"error": "DLC 文件名无效"}, status_code=400)
        data = await file.read()
        if not data:
            return JSONResponse({"error": "文件为空"}, status_code=400)
        if len(data) > 50 * 1024 * 1024:
            return JSONResponse({"error": "文件过大（上限 50MB）"}, status_code=400)

        pack_dir = PROJECT_ROOT / "content" / "pack"

        groups: dict[str, dict[str, bytes]] = {}  # DLC 目录名 -> {文件名: 内容}
        if low.endswith(".zip"):
            try:
                zf = zipfile.ZipFile(io.BytesIO(data))
            except zipfile.BadZipFile:
                return JSONResponse({"error": "zip 包损坏或格式不对"}, status_code=400)
            with zf:
                raw_names = zf.namelist()
                fixed_names: list[str] = []
                for n in raw_names:
                    # Windows 压缩工具不写 UTF-8 标志，先按 cp437 还原原始字节再按 UTF-8 解码中文名
                    fixed = n
                    try:
                        fixed = n.encode("cp437").decode("utf-8")
                    except (UnicodeEncodeError, UnicodeDecodeError):
                        pass
                    fixed_names.append(fixed)
                for n, fixed in zip(raw_names, fixed_names):
                    bn = Path(fixed).name
                    if not bn.lower().endswith(".md") or bn.startswith("."):
                        continue
                    parts = [p for p in Path(fixed).parts if p not in ("", ".", "..")]
                    # 组名：路径中形如 DLC<序号>-<角色>-<风格> 的组件；否则首个顶层目录（跳过单层包装）
                    grp = next((p for p in parts if re.match(r"^DLC\d+-.+?-.+$", p)), None)
                    if not grp:
                        if len(parts) >= 3 and not re.match(r"^DLC\d+", parts[0]):
                            grp = parts[1]
                        elif parts:
                            grp = parts[0]
                    if not grp:
                        continue
                    groups.setdefault(grp, {})[bn] = zf.read(n)
            if not groups:
                return JSONResponse({"error": "zip 里没有 .md 文件"}, status_code=400)
        else:
            # 单个 md：文件名 <主题>-角色提示词-<风格>.md → 归入「DLC导入-<主题>-<风格>」组
            m2 = re.match(r"^(.+?)-角色提示词-(.+?)\.md$", name)
            grp = f"DLC导入-{m2.group(1)}-{m2.group(2)}" if m2 else (Path(name).stem or "DLC导入")
            groups[grp] = {name: data}

        pending_files: list[tuple[Path, bytes]] = []
        try:
            if any(_path_is_redirect(path) for path in (pack_dir.parent, pack_dir)):
                raise ValueError("DLC 目录不能是链接或重解析点")
            pack_root = pack_dir.resolve()
            if not pack_root.is_relative_to(PROJECT_ROOT.resolve()):
                raise ValueError("DLC 目录超出项目范围")
            for grp, mds in groups.items():
                if not _dlc_leaf_name(grp):
                    raise ValueError("DLC 分组名称无效")
                dlc_dir = pack_dir / grp
                if _path_is_redirect(dlc_dir):
                    raise ValueError("DLC 分组不能是链接或重解析点")
                for bn, content in mds.items():
                    if not _dlc_leaf_name(bn):
                        raise ValueError("DLC 文件名无效")
                    target = dlc_dir / bn
                    if (_path_is_redirect(target) or target.resolve().parent != pack_root / grp
                            or (target.exists() and not target.is_file())):
                        raise ValueError("DLC 文件目标无效")
                    pending_files.append((target, content))
        except (ValueError, OSError, RuntimeError) as exc:
            return JSONResponse({"error": "无法验证 DLC 保存路径" if isinstance(exc, OSError)
                                 else str(exc)}, status_code=400)

        async with state.timeline_transition_lock:
            state._invalidate_story_runtime_identity()

        for target, content in pending_files:
            target.parent.mkdir(parents=True, exist_ok=True)
            staged = tempfile.NamedTemporaryFile(dir=target.parent, delete=False)
            staged_path = Path(staged.name)
            try:
                with staged:
                    staged.write(content)
                staged_path.replace(target)
            finally:
                staged_path.unlink(missing_ok=True)

        # 自动接通（每个 DLC 目录一组；角色已存在则接通其风格档并修正档位为中，
        # 新角色自动注册角色块；无法解析主题名时才按当前角色兜底）
        def wire_group(dlc_folder: str, mds: dict[str, bytes]) -> tuple[str | None, str | None]:
            prompt_md = next((b for b in mds if "角色提示词" in b), None) or next(
                (b for b in mds if "提示词" in b), None
            )
            if not prompt_md:
                return None, None
            reload_character(cfg)
            char_path = Path(cfg["character_file"])
            if not char_path.is_absolute():
                char_path = PROJECT_ROOT / char_path
            rel = f"content/pack/{dlc_folder}/{prompt_md}"

            m = re.match(r"^DLC\d+-(.+?)-(.+)$", dlc_folder)
            dlc_role = (m.group(1) if m else "").strip()
            dlc_style = (m.group(2) if m else "").strip()
            if not dlc_role:
                m2 = re.match(r"^(.+?)-角色提示词", prompt_md)
                if m2:
                    dlc_role = m2.group(1).strip()
                    dlc_style = next((s for s in ("纯爱", "调教", "凌辱") if s in prompt_md), "调教")
            roles_map = {r["name"]: r for r in (cfg["character"].get("roles") or [])}

            patched_role = None
            patched_profile = None
            if dlc_role and dlc_role in roles_map:
                profiles_of = [p["name"] for p in roles_map[dlc_role]["profiles"]]
                target = next((p for p in profiles_of if p and p in prompt_md), None)
                if target is None:
                    target = profiles_of[0] if profiles_of else None
                if target and patch_character_prompt_file(char_path, target, rel, role=dlc_role, level="中"):
                    patched_profile = target
                    patched_role = dlc_role
            elif dlc_role:
                style = dlc_style or "调教"
                narrative = "触手" if dlc_role == "触手" else "装置"
                if patch_character_add_role(char_path, dlc_role, dlc_role, style, "中", rel, narrative):
                    patched_profile = style
                    patched_role = dlc_role
            else:
                # 无法解析主题名（旧式单 md）：当前角色内匹配
                avail = cfg["character"].get("profile_available") or {}
                profiles = list(cfg["character"].get("profiles") or [])
                cur_role = str(cfg["character"].get("role") or "")
                target = next((p for p in profiles if p and p in prompt_md), None)
                if target is None:
                    target = next((p for p in profiles if p != "纯爱" and not avail.get(p, True)), None)
                if target is None and "调教" in profiles:
                    target = "调教"
                if target and patch_character_prompt_file(char_path, target, rel, role=cur_role):
                    patched_profile = target
                    patched_role = cur_role
            reload_character(cfg)
            return patched_role, patched_profile

        pre_roles = {r["name"] for r in (cfg["character"].get("roles") or [])}
        results: list[tuple[str, str | None, str | None]] = []
        for grp, mds in groups.items():
            r, p = wire_group(grp, mds)
            results.append((grp, r, p))
        # 响应里优先展示「新注册的主题」，否则最后一个
        chosen = next((x for x in results if x[1] and x[1] not in pre_roles), None) or next(
            (x for x in reversed(results) if x[1]), None
        )

        await state.broadcast()
        all_files = sorted({bn for _, mds in groups.items() for bn in mds})
        return JSONResponse(
            {
                "ok": True,
                "dir": chosen[0] if chosen else (next(iter(groups)) if groups else ""),
                "dirs": [g for g, _, _ in results],
                "files": all_files,
                "role": chosen[1] if chosen else None,
                "profile": chosen[2] if chosen else None,
            }
        )

    @app.post("/api/autopilot")
    async def api_autopilot(body: dict) -> JSONResponse:
        """自动运行开关：{enabled: true/false}。AI 自主观察、调整设备并发言；摄像头/麦克风跟随启停。"""
        enabled = bool(body.get("enabled"))
        try:
            async with state.timeline_transition_lock:
                await state.loop.set_autopilot(enabled)
                await state.set_sensors(enabled)
                payload = {
                    "ok": True,
                    "autopilot": bool(state.loop.autopilot),
                }
        except (RuntimeError, TypeError, ValueError) as exc:
            return _timeline_error_response(exc)
        await state.broadcast()
        return JSONResponse(payload)

    # ---------- AI 模型配置（设置页填写，保存即生效） ----------
    @app.get("/api/settings/llm")
    async def api_settings_llm() -> JSONResponse:
        llm = cfg.get("llm", {})
        key = str(llm.get("api_key") or "")
        masked = (
            key[:4] + "*" * (len(key) - 8) + key[-4:]
            if len(key) > 12
            else ("*" * len(key) or "")
        )
        return JSONResponse(
            {
                "base_url": str(llm.get("base_url", "")),
                "model": str(llm.get("model", "")),
                "api_key_masked": masked,
                "has_key": bool(key),
                "saved": (PROJECT_ROOT / "config" / "config.yaml").exists(),
            }
        )

    def _patch_llm_text(text: str, api_key: str, base_url: str, model: str) -> str:
        """文本级更新 config.yaml 的 llm 小节（仅 2 空格缩进键），保留其余注释与内容。"""
        fields = {"base_url": json.dumps(base_url), "model": json.dumps(model)}
        if api_key:
            fields.update(api_key=json.dumps(api_key), use_env_api_key="false")
        lines = text.splitlines()
        start = next((i for i, line in enumerate(lines) if re.match(r"^llm:\s*(?:#.*)?$", line)), None)
        if start is None:
            lines.extend(["llm:", *(f"  {key}: {value}" for key, value in fields.items())])
        else:
            end = next((i for i in range(start + 1, len(lines))
                        if re.match(r"^[^\s#]", lines[i])), len(lines))
            kept = [line for line in lines[start + 1:end]
                    if not (re.match(r"^  \w+:", line) and line.strip().split(":", 1)[0] in fields)]
            lines[start + 1:end] = [*(f"  {key}: {value}" for key, value in fields.items()), *kept]
        return "\n".join(lines) + "\n"

    @app.post("/api/settings/llm")
    async def api_settings_llm_save(body: dict) -> JSONResponse:
        async with state.timeline_transition_lock:
            preparation_cleanup = state._cancel_story_preparation_now("configuration")
        if preparation_cleanup is not None:
            await asyncio.shield(preparation_cleanup)
        """保存 AI 配置并热加载：{api_key, base_url, model}；config.yaml 不存在时自动从示例生成。"""
        api_key = str(body.get("api_key") or "").strip()
        base_url = str(body.get("base_url") or "").strip()
        model = str(body.get("model") or "").strip()
        origin = llm_service_origin(base_url)
        if origin is None or not model:
            return JSONResponse({"error": "请填写有效的 HTTP(S) 地址与模型名"}, status_code=400)
        owner: _StoryRuntimeOwner | None = None
        planning: tuple[asyncio.Task, ...] = ()
        async with state.timeline_transition_lock:
            if state.timeline_session.to_state().status.value != "idle":
                return _story_transition_error(
                    state,
                    _StoryConflict(
                        "story_runtime_busy", "story runtime is already active"
                    ),
                )
            if (
                state.story_runtime_owner is not None
                and state.story_runtime_owner.kind != "planning"
            ):
                return _story_transition_error(
                    state,
                    _StoryConflict(
                        "story_runtime_busy", "story runtime is already reserved"
                    ),
                )
            if state.story_planning_task is not None:
                planning = state._cancel_story_planning_now()
            owner = state._acquire_story_runtime_owner("llm")
        old = None
        try:
            await state._settle_story_planning(planning)
            async with state.timeline_transition_lock:
                if (
                    state.story_runtime_owner is not owner
                    or state.timeline_session.to_state().status.value != "idle"
                ):
                    raise _StoryConflict(
                        "story_runtime_busy", "story runtime is already active"
                    )
                llm = cfg.setdefault("llm", {})
                if not api_key and origin != llm_service_origin(str(llm.get("base_url") or "")):
                    return JSONResponse({"error": "更换服务来源时请填写该服务的 API Key"}, status_code=400)
                state._invalidate_story_runtime_identity()
                cfg_path = PROJECT_ROOT / "config" / "config.yaml"
                example = PROJECT_ROOT / "config" / "config.example.yaml"
                if not cfg_path.exists():
                    cfg_path.write_text(
                        example.read_text(encoding="utf-8"), encoding="utf-8"
                    )
                cfg_path.write_text(
                    _patch_llm_text(
                        cfg_path.read_text(encoding="utf-8"),
                        api_key,
                        base_url,
                        model,
                    ),
                    encoding="utf-8",
                )
                if api_key:
                    llm["api_key"] = api_key
                    llm["use_env_api_key"] = False
                llm["base_url"] = base_url
                llm["model"] = model
                old = state.llm
                state.llm = LLM(cfg)
                state.loop.llm = state.llm
                signature = state._story_runtime_signature()
                state.chapter_planner = state._build_story_planner(signature)
                state.story_planner_signature = signature
                state._adopt_story_runtime_identity(
                    signature,
                    expected_revision=state._story_runtime_identity_revision_value(),
                )
        except _StoryConflict as exc:
            return _story_transition_error(state, exc)
        finally:
            release_task = state._schedule_story_owner_release(owner)
            await asyncio.shield(release_task)
        with contextlib.suppress(Exception):
            await old.client.aclose()
        await state.broadcast()
        return JSONResponse({"ok": True, "model": model})

    @app.post("/api/settings/llm/test")
    async def api_settings_llm_test(body: dict) -> JSONResponse:
        """测试连接：用表单值发一条最小请求（不保存）。"""
        api_key = str(body.get("api_key") or "").strip()
        base = str(body.get("base_url") or "").strip()
        model = str(body.get("model") or "").strip()
        origin = llm_service_origin(base)
        llm = cfg.get("llm", {})
        if not api_key and origin is not None and origin == llm_service_origin(str(llm.get("base_url") or "")):
            api_key = str(llm.get("api_key") or "")
        if not api_key or origin is None or not model:
            return JSONResponse({"ok": False, "error": "请先填写 API Key、地址与模型名"})
        try:
            async with httpx.AsyncClient(timeout=20, follow_redirects=False) as client:
                r = await client.post(
                    f"{base.rstrip('/')}/chat/completions",
                    headers={"Authorization": f"Bearer {api_key}"},
                    json={
                        "model": model,
                        "messages": [{"role": "user", "content": "hi"}],
                        "max_tokens": 1,
                    },
                )
            if r.status_code == 200:
                return JSONResponse({"ok": True, "detail": "连接成功，模型可用"})
            return JSONResponse({"ok": False, "error": f"HTTP {r.status_code}: {r.text[:200]}"})
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": str(exc)[:300]})

    # ---------- 实时推送 ----------
    @app.websocket("/ws")
    async def ws_endpoint(ws: WebSocket) -> None:
        await ws.accept()
        state.ws_clients.add(ws)
        state._on_ws_clients_change()
        await state.send_state(ws)
        try:
            while True:
                await ws.receive_text()  # 客户端心跳/忽略
        except WebSocketDisconnect:
            pass
        finally:
            state.ws_clients.discard(ws)
            state._on_ws_clients_change()

    return app


app = make_app()


if __name__ == "__main__":
    import uvicorn

    cfg = load_config()
    uvicorn.run(
        app,
        host=cfg["app"]["host"],
        port=int(cfg["app"]["port"]),
        log_level="info",
    )
