"""Offline import-to-replay acceptance gate for faithful novel mode."""

from __future__ import annotations

import asyncio
from contextlib import redirect_stderr, redirect_stdout, suppress
from copy import deepcopy
import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import warnings

from docx import Document
import httpx

import backend.main as main_module
from backend.provenance import dlc_provenance
from backend.story import (
    AnalysisStore,
    NovelSessionController,
    StorySourceLoader,
    offline_analysis_key,
)
from backend.story.import_analysis import main as import_analysis_main
from backend.story.preparation_store import PreparationStore
from backend.story.planner import ChapterPlanner
from backend.story.source_store import PinnedStorySourceStore
from backend.story.story_map_codec import encode_story_map
from backend.timeline.models import (
    CycleGapPolicy,
    DirectiveMode,
    SCHEMA_VERSION,
    SessionStatus,
)
from tests.test_game_loop_timeline import make_game_loop_for_test
from tests.test_session_endpoints import make_endpoint_state


class LocalChapterPlannerClient:
    """The only model seam: it produces a selected-chapter plan in memory."""

    model = "mvp2-local-planner"

    def structured_identity(self, *, max_tokens):
        return {"provider_sha256": "f" * 64, "parameters": {"model": self.model,
                "temperature": 0.2, "max_tokens": max_tokens,
                "response_format": {"type": "json_object"}}}

    _UNIT_DIRECTIVES = (
        {
            "A": {"mode": "set", "base_strength": 20},
            "B": {"mode": "stop"},
        },
        {
            "A": {"mode": "stop"},
            "B": {"mode": "set", "base_strength": 24},
        },
        {
            "A": {"mode": "set", "base_strength": 18},
            "B": {"mode": "set", "base_strength": 12},
        },
    )

    def __init__(self) -> None:
        self.calls: list[dict[str, str]] = []

    async def complete_json(
        self,
        _system_prompt: str,
        user_content: str,
        schema_name: str,
        *,
        max_tokens: int | None = None,
        timeout_s: float | None = None,
    ) -> dict[str, object]:
        self.calls.append(
            {
                "schema_name": schema_name,
                "system_prompt": _system_prompt,
                "user_content": user_content,
            }
        )
        request = json.loads(user_content)
        return {
            "scenes": [
                {
                    "scene_id": scene["scene_id"],
                    "channels": self._UNIT_DIRECTIVES[index % len(self._UNIT_DIRECTIVES)],
                }
                for index, scene in enumerate(request["scenes"])
            ]
        }


class MVP2OfflineNovelIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.maxDiff = None
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.harness = make_game_loop_for_test(
            self.root / "replays", autopilot_interval=3600, gap_tenths=(0, 0, 0)
        )
        self.cfg = deepcopy(self.harness.cfg)
        self.cfg["device_channels"]["A"]["location"] = "左胸"
        self.cfg["device_channels"]["B"]["location"] = "右胸"
        self.cfg["story"].update(
            {
                "import_dir": "data/stories",
                "analysis_dir": "data/story_analysis",
                "candidate_dir": "data/story_candidates",
            }
        )
        self.project_root_patch = patch.object(main_module, "PROJECT_ROOT", self.root)
        self.project_root_patch.start()
        self.addCleanup(self.project_root_patch.stop)

        self.state = make_endpoint_state(self.harness)
        self.harness.safety.user_caps.update({"A": 40, "B": 40})
        self.state.cfg = self.cfg
        self.state.story_import_directory = self.root / self.cfg["story"]["import_dir"]
        self.state.story_source_store = PinnedStorySourceStore(
            self.state.story_import_directory, project_root=self.root
        )
        self.addCleanup(self.state.story_source_store.close)
        self.state.story_source_loader = StorySourceLoader(max_bytes=1024 * 1024)
        self.state.story_source_max_bytes = 1024 * 1024
        self.state.story_analysis_store = AnalysisStore(
            self.root / self.cfg["story"]["analysis_dir"]
        )
        self.state.story_preparation_store = PreparationStore(self.root / "analysis" / "preparation")
        self.addCleanup(self.state.story_preparation_store.close)
        self.state.story_preparation = None
        self.state.story_preparation_task = None
        self.state.story_prepared_book = None
        self.state.story_preparation_start_revision = 0
        self.state.story_reader_identity_invalidated = False
        self.state.story_preparation_operations = {}
        self.state.story_start_operations = {}
        self.state.story_preparation_progress = main_module._missing_preparation()
        self.state.story_sources = {}
        self.state.active_story_source_id = None
        self.state.story_source_generation = 0
        self.state.story_planning_task = None
        self.state.story_planning_context = None
        self.state.story_runtime_owner = None
        self.state.story_source_store_task = None
        self.state.story_source_io_tasks = set()
        self.state.story_cleanup_tasks = set()
        self.state.story_import_requests = set()
        self.state.story_shutting_down = False
        self.state.story_seed_factory = lambda: 71
        self.state.story_dlc_version = dlc_provenance(
            self.cfg,
            project_root=self.root,
            waveform_policy=self.harness.controller.waveform_policy,
        )
        self.llm = LocalChapterPlannerClient()
        self.state.llm = self.llm
        self.state.chapter_planner = ChapterPlanner(
            self.llm,
            waveform_registry=self.harness.safety.presets,
            effective_caps={
                channel: self.harness.safety.cap_for(channel)
                for channel in ("A", "B")
            },
            channel_locations={"A": "左胸", "B": "右胸"},
            reading_speed_cpm={"slow": 250, "standard": 400, "fast": 600},
            cycle_gap_policy=CycleGapPolicy(),
            safety_adapter=self.harness.safety,
            model_identity=self.llm.model,
            prompt_version="faithful-offline-v1",
            dlc_version=self.state.story_dlc_version,
        )
        self.state.novel_session = NovelSessionController(
            self.harness.controller,
            source_encoding="auto",
            analysis_version="faithful-offline-v1",
            dlc_version=self.state.story_dlc_version,
        )
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", DeprecationWarning)
            with (
                patch.object(main_module, "load_config", return_value=self.cfg),
                patch.object(main_module, "AppState", return_value=self.state),
            ):
                self.app = main_module.make_app()
        self.client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app, raise_app_exceptions=False),
            base_url="http://testserver",
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()
        with suppress(Exception):
            await self.harness.controller.stop()

    async def test_synthetic_set_keep_stop_reaches_dry_run_public_channel_state(self):
        """A/B set, keep, and stop retain only the expected confirmed output."""

        source_bytes = self._two_chapter_docx()
        source_path = self.root / "synthetic-flow.docx"
        source_path.write_bytes(source_bytes)
        story = self.state.story_source_loader.load("synthetic-flow.docx", source_bytes)
        candidate_path = self._write_candidate(story)
        self._run_candidate_cli("import", source_path, candidate_path)
        story_map = self.state.story_analysis_store.load(
            offline_analysis_key(story, self.state.story_dlc_version)
        )
        self.assertIsNotNone(story_map)
        assert story_map is not None
        self.llm._UNIT_DIRECTIVES = (
            {
                "A": {"mode": "set", "base_strength": 20},
                "B": {"mode": "stop"},
            },
            {
                "A": {"mode": "keep"},
                "B": {"mode": "set", "base_strength": 12},
            },
            {
                "A": {"mode": "stop"},
                "B": {"mode": "keep"},
            },
        )
        public_state_calls = 0
        original_snapshot_state = self.state.snapshot_state

        async def record_public_state(*args, **kwargs):
            nonlocal public_state_calls
            public_state_calls += 1
            return await original_snapshot_state(*args, **kwargs)

        self.state.snapshot_state = record_public_state
        self.addCleanup(
            setattr, self.state, "snapshot_state", original_snapshot_state
        )

        plan = await self.state.chapter_planner.plan(
            story,
            story_map,
            story_map.chapters[0].id,
            speed="standard",
            seed=71,
        )
        self.assertEqual(
            [
                (event.channels["A"].mode, event.channels["B"].mode)
                for event in plan.plot_events
            ],
            [
                (DirectiveMode.SET, DirectiveMode.STOP),
                (DirectiveMode.KEEP, DirectiveMode.SET),
                (DirectiveMode.STOP, DirectiveMode.KEEP),
            ],
        )
        self.assertTrue(self.harness.safety.dry_run)

        await self.state.novel_session.start(plan, story, story_map)
        first_response = await self.client.get("/api/state")
        self.assertEqual(first_response.status_code, 200, first_response.text)
        first = first_response.json()
        self.assertGreater(first["current"]["A"], 0)
        self.assertIsNotNone(first["patterns"]["A"])
        self.assertEqual(first["current"]["B"], 0)
        self.assertIsNone(first["patterns"]["B"])

        await self.state.novel_session.next()
        second_response = await self.client.get("/api/state")
        self.assertEqual(second_response.status_code, 200, second_response.text)
        second = second_response.json()
        self.assertGreater(second["current"]["A"], 0)
        self.assertIsNotNone(second["patterns"]["A"])
        self.assertGreater(second["current"]["B"], 0)
        self.assertIsNotNone(second["patterns"]["B"])

        await self.state.novel_session.next()
        third_response = await self.client.get("/api/state")
        self.assertEqual(third_response.status_code, 200, third_response.text)
        third = third_response.json()
        self.assertEqual(third["current"]["A"], 0)
        self.assertIsNone(third["patterns"]["A"])
        self.assertGreater(third["current"]["B"], 0)
        self.assertIsNotNone(third["patterns"]["B"])
        self.assertEqual(public_state_calls, 3)

    async def test_clean_docx_manual_units_archive_and_replay_without_model(self):
        """Manual reader progression must be one-call, click-driven, and replayable."""
        source_bytes = self._two_chapter_docx()
        source_path = self.root / "fixture-clean.docx"
        source_path.write_bytes(source_bytes)
        story = self.state.story_source_loader.load("fixture-clean.docx", source_bytes)
        candidate_path = self._write_candidate(story)
        logical_actions, logical_clears = self._record_game_loop_boundaries()

        self._run_candidate_cli("validate", source_path, candidate_path)
        self._run_candidate_cli("import", source_path, candidate_path)
        self.assertEqual(self.llm.calls, [])

        imported = await self.client.post(
            "/api/story/import",
            data={"encoding": "auto"},
            files={
                "file": (
                    "fixture-clean.docx",
                    source_bytes,
                    "application/octet-stream",
                )
            },
        )
        self.assertEqual(imported.status_code, 200, imported.text)
        source_id = imported.json()["source"]["source_id"]
        self.assertEqual(imported.json()["analysis"]["status"], "ready")

        analysis = await self.client.get(f"/api/story/{source_id}/analysis")
        chapters = await self.client.get(f"/api/story/{source_id}/chapters")
        self.assertEqual(analysis.status_code, 200, analysis.text)
        self.assertEqual(analysis.json()["status"], "ready")
        self.assertEqual(chapters.status_code, 200, chapters.text)
        self.assertEqual(len(chapters.json()["chapters"]), 2)
        self.assertEqual(self.llm.calls, [])

        selected_chapter_id = chapters.json()["chapters"][0]["chapter_id"]
        prepared = await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "integration-prepare"})
        self.assertEqual(prepared.status_code, 202, prepared.text)
        if self.state.story_preparation_task is not None:
            await asyncio.shield(self.state.story_preparation_task)
        played = await self.client.post(
            f"/api/story/{source_id}/chapters/{selected_chapter_id}/play",
            json={"speed": "standard", "start_operation_id": "integration-start"},
        )
        self.assertEqual(played.status_code, 200, played.text)
        self.assertEqual(played.json()["status"], "running")
        self._assert_selected_chapter_request(story)

        plan = self.state.novel_session.plan
        self.assertIsNotNone(plan)
        assert plan is not None
        events = plan.plot_events
        self.assertEqual(len(events), 3)
        self.assertEqual(played.json()["current_unit_index"], 0)
        self.assertEqual(played.json()["displayed_unit_count"], 1)
        self.assertEqual(played.json()["total_unit_count"], 3)
        self.assertTrue(played.json()["has_next"])
        self.assertEqual([call["schema_name"] for call in self.llm.calls], ["chapter_plan", "chapter_plan"])

        # Let the first unit loop for several fake-clock cycles.  Its cursor is
        # still event zero until an explicit next request arrives.
        await self._advance_until(
            lambda: any(
                cycle.completed and cycle.plot_event_id == events[0].event_id
                for cycle in self.harness.controller.recorded_cycles
            ),
            "the first manual unit should run a dry-run cycle",
        )
        for _ in range(3):
            remaining = self.harness.clock.next_remaining_ms
            if remaining is not None:
                self.harness.clock.advance(remaining)
            await asyncio.sleep(0)
        # Any model request from reader actions or the archive replay is a regression.
        from unittest.mock import AsyncMock
        forbidden = AsyncMock(side_effect=AssertionError("network forbidden after ready"))
        self.state.llm.complete_json = forbidden
        first_next_at_ms = self.harness.clock.now_ms
        held = self.state.novel_session.to_state()
        self.assertEqual(held.current_unit_index, 0)
        self.assertEqual(held.displayed_unit_count, 1)
        self.assertEqual([call["schema_name"] for call in self.llm.calls], ["chapter_plan", "chapter_plan"])

        first_next = await self.client.post("/api/story/next", json={})
        self.assertEqual(first_next.status_code, 200, first_next.text)
        self.assertEqual(first_next.json()["current_unit_index"], 1)
        self.assertEqual(first_next.json()["displayed_unit_count"], 2)
        self.assertTrue(first_next.json()["has_next"])
        self.assertEqual([call["schema_name"] for call in self.llm.calls], ["chapter_plan", "chapter_plan"])
        await self._advance_until(
            lambda: any(
                cycle.completed and cycle.plot_event_id == events[1].event_id
                for cycle in self.harness.controller.recorded_cycles
            ),
            "the second manual unit should run its own dry-run cycle",
        )
        second_unit_cycles = tuple(
            cycle
            for cycle in self._completed_cycles()
            if cycle.plot_event_id == events[1].event_id
        )
        self.assertTrue(second_unit_cycles)
        self.assertGreaterEqual(
            min(cycle.active_start_offset_ms for cycle in second_unit_cycles),
            first_next_at_ms,
        )

        before_pause = self.state.novel_session.to_state()
        clear_start = len(logical_clears)
        paused = await self.client.post("/api/story/pause")
        self.assertEqual(paused.status_code, 200, paused.text)
        self.assertEqual(paused.json()["status"], "paused")
        self.assertEqual(paused.json()["cursor"], before_pause.cursor)
        self.assertEqual(paused.json()["current_scene_id"], before_pause.current_scene_id)
        self.assertEqual(paused.json()["current_unit_index"], 1)
        pause_clears = logical_clears[clear_start:]
        self.assertEqual([channel for channel, _ in pause_clears], [None])
        pause_executed, pause_dropped = pause_clears[0][1]
        self.assertEqual(pause_dropped, [])
        self.assertEqual(pause_executed[0]["action"], {"op": "stop"})
        self.assertEqual(
            pause_executed[0]["effective"]["channels"],
            {
                "A": {
                    "effective_strength": 0,
                    "pattern": None,
                    "waveform_mode": None,
                },
                "B": {
                    "effective_strength": 0,
                    "pattern": None,
                    "waveform_mode": None,
                },
            },
        )
        self.assertEqual(self.harness.safety.current, {"A": 0, "B": 0})
        resumed = await self.client.post("/api/story/resume", json={"from": "current"})
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertEqual(resumed.json()["status"], "running")
        await self._advance_until(
            lambda: sum(
                cycle.completed and cycle.plot_event_id == events[1].event_id
                for cycle in self.harness.controller.recorded_cycles
            ),
            "continue must restart the same manual unit's cycle",
        )
        resumed_state = self.state.novel_session.to_state()
        self.assertEqual(resumed_state.current_unit_index, 1)
        self.assertEqual(resumed_state.current_scene_id, before_pause.current_scene_id)
        self.assertEqual(self.harness.relay.sent_frames, [])

        final_next_at_ms = self.harness.clock.now_ms
        final_next = await self.client.post("/api/story/next", json={})
        self.assertEqual(final_next.status_code, 200, final_next.text)
        self.assertEqual(final_next.json()["current_unit_index"], 2)
        self.assertEqual(final_next.json()["displayed_unit_count"], 3)
        self.assertFalse(final_next.json()["has_next"])
        self.assertEqual([call["schema_name"] for call in self.llm.calls], ["chapter_plan", "chapter_plan"])
        await self._advance_until(
            lambda: {
                cycle.channel
                for cycle in self._completed_cycles()
                if cycle.plot_event_id == events[2].event_id
            }
            == {"A", "B"},
            "the final manual unit should activate both approved channels",
        )
        completed_cycles = self._completed_cycles()
        self._assert_cycles_follow_unit_directives(events, completed_cycles)
        final_unit_cycles = tuple(
            cycle for cycle in completed_cycles if cycle.plot_event_id == events[2].event_id
        )
        self.assertGreaterEqual(
            min(cycle.active_start_offset_ms for cycle in final_unit_cycles),
            final_next_at_ms,
        )
        self.assertGreater(self.harness.cycle_rngs["A"].calls, 0)
        self.assertGreater(self.harness.cycle_rngs["B"].calls, 0)

        finished = await self.client.post("/api/story/finish")
        self.assertEqual(finished.status_code, 200, finished.text)
        self.assertEqual(finished.json()["replay"]["status"], "completed")
        replay_id = finished.json()["replay"]["replay_id"]
        archive = self.harness.store.load(replay_id)
        self.assertEqual(tuple(cycle for cycle in archive.timeline.cycles if cycle.completed),
                         completed_cycles)
        self.assertTrue(archive.timeline.records_interruptions)
        self.assertTrue(any(not cycle.completed for cycle in archive.timeline.cycles))
        expected_scenes = self._expected_scenes(story)
        self.assertEqual(archive.source, source_bytes)
        self.assertEqual(archive.manifest.source_hash, hashlib.sha256(source_bytes).hexdigest())
        self.assertEqual(archive.scenes, expected_scenes)
        self.assertEqual(
            archive.manifest.checksums["scenes.json"], self._json_hash(expected_scenes)
        )
        self.assertEqual(archive.scenes["source_hash"], story.source_sha256)

        replay_action_start = len(logical_actions)
        prepared = await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "integration-prepare"})
        self.assertEqual(prepared.status_code, 202, prepared.text)
        if self.state.story_preparation_task is not None:
            await asyncio.shield(self.state.story_preparation_task)
        replayed = await self.client.post(
            f"/api/replays/{replay_id}/play", json={"cursor": 0}
        )
        self.assertEqual(replayed.status_code, 200, replayed.text)
        self.assertEqual(replayed.json()["status"], "replaying")
        with patch.object(
            self.state.novel_session,
            "next",
            side_effect=AssertionError("exact replay must not request reader next"),
        ):
            await self._advance_until(
                lambda: self.harness.controller.to_state().status is SessionStatus.IDLE,
                "exact replay should complete from the archived timeline",
            )
        self.assertEqual(self.harness.relay.sent_frames, [])
        self.assertEqual([call["schema_name"] for call in self.llm.calls], ["chapter_plan", "chapter_plan"])
        forbidden.assert_not_awaited()
        self.assertTrue(self.harness.controller.to_state().last_replay.adjusted)
        replay_actions = logical_actions[replay_action_start:]
        self.assertEqual(
            [self._cycle_action_identity(actions) for actions in replay_actions],
            [
                (cycle.channel, cycle.pattern, cycle.effective_strength)
                for cycle in archive.timeline.cycles
                if cycle.completed or (cycle.interrupted_after_ms or 0) >= 100
            ],
        )

    def _two_chapter_docx(self) -> bytes:
        document = Document()
        document.add_heading("第一章", level=1)
        document.add_paragraph("甲乙丙丁")
        document.add_paragraph("戊己庚辛")
        document.add_paragraph("壬癸子丑")
        document.add_heading("第二章", level=1)
        document.add_paragraph("壬癸子丑寅卯辰巳")
        output = io.BytesIO()
        document.save(output)
        return output.getvalue()

    def _write_candidate(self, story) -> Path:
        second_chapter_start = story.text.index("第二章")
        first_chapter_bounds = (
            0,
            story.text.index("戊己庚辛"),
            story.text.index("壬癸子丑"),
            second_chapter_start,
        )
        chapter_bounds = (
            first_chapter_bounds,
            (second_chapter_start, len(story.text)),
        )
        chapters = []
        for index, bounds in enumerate(chapter_bounds):
            start, end = bounds[0], bounds[-1]
            chapters.append(
                {
                    "id": f"ch-{story.source_sha256}-{index + 1:04d}",
                    "index": index,
                    "start_offset": start,
                    "end_offset": end,
                    "title": f"第{index + 1}章",
                    "summary": f"第{index + 1}章的本地摘要。",
                    "scenes": [
                        {
                            "id": f"ch-{story.source_sha256}-{index + 1:04d}-sc-{scene_index + 1:04d}",
                            "index": scene_index,
                            "start_offset": scene_start,
                            "end_offset": scene_end,
                            "summary": f"第{index + 1}章第{scene_index + 1}个阅读单元。",
                            "pace": 1.0,
                        }
                        for scene_index, (scene_start, scene_end) in enumerate(
                            zip(bounds, bounds[1:])
                        )
                    ],
                }
            )
        candidate = {
            "source_hash": story.source_sha256,
            "text_length": len(story.text),
            "chapters": chapters,
        }
        directory = self.root / self.cfg["story"]["candidate_dir"]
        directory.mkdir(parents=True)
        path = directory / "mvp2-two-chapter.json"
        path.write_text(json.dumps(candidate, ensure_ascii=False), encoding="utf-8")
        return path

    def _expected_scenes(self, story) -> dict[str, object]:
        # The importer has already proved this cached map against the real source.
        story_map = self.state.story_analysis_store.load(
            offline_analysis_key(story, self.state.story_dlc_version)
        )
        self.assertIsNotNone(story_map)
        return encode_story_map(story_map, schema_version=SCHEMA_VERSION)

    def _assert_selected_chapter_request(self, story) -> None:
        self.assertEqual(len(self.llm.calls), 2)
        call = self.llm.calls[0]
        self.assertEqual(call["schema_name"], "chapter_plan")
        request = json.loads(call["user_content"])
        story_map = self.state.story_analysis_store.load(
            offline_analysis_key(story, self.state.story_dlc_version)
        )
        self.assertIsNotNone(story_map)
        chapter = story_map.chapters[0]
        scene = chapter.scenes[0]
        self.assertEqual(
            request,
            {
                "chapter": {
                    "id": chapter.id,
                    "index": 0,
                    "start_offset": chapter.start_offset,
                    "end_offset": chapter.end_offset,
                    "title": chapter.title,
                    "summary": chapter.summary,
                },
                "batch_text_range": {
                    "start_offset": chapter.scenes[0].start_offset,
                    "end_offset": chapter.scenes[-1].end_offset,
                },
                "chapter_text": story.text[chapter.start_offset : chapter.end_offset],
                "scenes": [
                    {
                        "scene_id": item.id,
                        "index": item.index,
                        "start_offset": item.start_offset,
                        "end_offset": item.end_offset,
                        "summary": item.summary,
                    }
                    for item in chapter.scenes
                ],
                "capabilities": {
                    "A": {
                        "modes": ["keep", "set", "stop"],
                        "set_fields": ["base_strength"],
                        "effective_cap": min(100, self.harness.safety.caps["A"]),
                        "location": "左胸",
                    },
                    "B": {
                        "modes": ["keep", "set", "stop"],
                        "set_fields": ["base_strength"],
                        "effective_cap": min(100, self.harness.safety.caps["B"]),
                        "location": "右胸",
                    },
                },
                "constraints": {
                    "faithful_mode": True,
                    "preserve_scene_order": True,
                    "one_entry_per_scene": True,
                    "waveform_source": "seeded_resolver",
                },
            },
        )
        second_chapter = story_map.chapters[1]
        forbidden = (
            story.text[second_chapter.start_offset : second_chapter.end_offset],
            second_chapter.id,
            second_chapter.scenes[0].id,
            second_chapter.summary,
            second_chapter.scenes[0].summary,
            "whole_book",
            "other_chapters",
            "chat",
            "camera",
            "microphone",
        )
        for content in (call["system_prompt"], call["user_content"]):
            for forbidden_value in forbidden:
                self.assertNotIn(forbidden_value, content)
        mutated = dict(request)
        mutated["chapter_text"] = request["chapter_text"] + story.text[
            second_chapter.start_offset : second_chapter.end_offset
        ]
        with self.assertRaises(AssertionError):
            self.assertEqual(mutated, request)

    def _record_game_loop_boundaries(self):
        logical_actions: list[tuple[dict[str, object], ...]] = []
        logical_clears: list[tuple[str | None, tuple[list, list]]] = []
        original_timeline_actions = self.harness.loop.execute_timeline_actions
        original_clear_output = self.harness.loop.clear_output

        async def record_timeline_actions(actions, owner_generations):
            action_group = tuple(deepcopy(actions))
            result = await original_timeline_actions(actions, owner_generations)
            logical_actions.append(action_group)
            return result

        async def record_clear_output(channel=None):
            result = await original_clear_output(channel)
            logical_clears.append((channel, result))
            return result

        self.harness.loop.execute_timeline_actions = record_timeline_actions
        self.harness.loop.clear_output = record_clear_output
        self.addCleanup(
            setattr,
            self.harness.loop,
            "execute_timeline_actions",
            original_timeline_actions,
        )
        self.addCleanup(
            setattr, self.harness.loop, "clear_output", original_clear_output
        )
        return logical_actions, logical_clears

    def _completed_cycles(self):
        return tuple(
            cycle
            for cycle in self.harness.controller.recorded_cycles
            if cycle.completed
        )

    def _assert_cycles_follow_unit_directives(self, events, cycles) -> None:
        self.assertTrue(cycles)
        for event in events:
            matching = tuple(
                cycle for cycle in cycles if cycle.plot_event_id == event.event_id
            )
            expected_channels = {
                channel
                for channel, directive in event.channels.items()
                if directive.mode is DirectiveMode.SET
            }
            self.assertEqual(
                {cycle.channel for cycle in matching},
                expected_channels,
                f"cycle records must follow {event.scene_id}'s A/B directives",
            )
            for cycle in matching:
                directive = event.channels[cycle.channel]
                self.assertEqual(cycle.pattern, directive.pattern)
                self.assertEqual(cycle.requested_strength, directive.resolved_strength)
                self.assertTrue(cycle.completed)
                self.assertEqual(cycle.raw_duration_ms, 100)
                self.assertGreaterEqual(cycle.gap_tenths, 0)
                self.assertLessEqual(cycle.gap_tenths, 20)

    @staticmethod
    def _cycle_action_identity(actions):
        if len(actions) != 2:
            raise AssertionError(
                "activation must execute a strength and one cycle action"
            )
        strength, cycle = actions
        if strength.get("op") != "hold_strength" or cycle.get("op") != "pulse_cycle":
            raise AssertionError(
                "activation did not execute the expected cycle actions"
            )
        if strength.get("channel") != cycle.get("channel"):
            raise AssertionError("activation cycle actions used different channels")
        return strength["channel"], cycle.get("pattern"), strength.get("value")

    def _run_candidate_cli(self, action: str, source_path: Path, candidate_path: Path) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            patch("backend.story.import_analysis.load_config", return_value=self.cfg),
            patch("backend.story.import_analysis.PROJECT_ROOT", self.root),
            redirect_stdout(stdout),
            redirect_stderr(stderr),
        ):
            status = import_analysis_main(
                [action, "--source", str(source_path), "--map", str(candidate_path)]
            )
        self.assertEqual(status, 0, stderr.getvalue())
        self.assertEqual(stderr.getvalue(), "")
        self.assertIn(f"status={'validated' if action == 'validate' else 'imported'}", stdout.getvalue())

    async def _advance_until(self, predicate, message: str) -> None:
        for _ in range(200):
            if predicate():
                return
            remaining = self.harness.clock.next_remaining_ms
            if remaining is not None:
                self.harness.clock.advance(remaining)
            await asyncio.sleep(0)
        self.fail(message)

    @staticmethod
    def _json_hash(value: object) -> str:
        payload = json.dumps(
            value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        ).encode("utf-8")
        return hashlib.sha256(payload).hexdigest()


if __name__ == "__main__":
    unittest.main()
