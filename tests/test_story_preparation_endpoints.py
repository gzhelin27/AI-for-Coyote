import asyncio
from tests import test_story_endpoints as endpoint_fixture
from tests.test_story_endpoints import BlockingStructuredClient


class PreparationEndpointTests(endpoint_fixture.StoryEndpointTests):
    async def test_late_import_failure_preserves_same_source_started_session(self):
        from unittest.mock import patch
        source_id, mapping = await self._ready_source()
        entered, release = asyncio.Event(), asyncio.Event()
        async def late_failure(record):
            entered.set()
            await release.wait()
            raise OSError('late synthetic storage error')
        with patch.object(self.state, '_restore_imported_preparation', late_failure):
            old = asyncio.create_task(self.state._inspect_imported_preparation(self.state.story_sources[source_id]))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                started = await self.client.post(
                    f'/api/story/{source_id}/chapters/{mapping.chapters[0].id}/play',
                    json={'start_operation_id': 'new-play'})
                self.assertEqual(started.status_code, 200)
                book = self.state.story_prepared_book
                progress = self.state.story_preparation_progress
            finally:
                release.set()
            with self.assertRaises(OSError):
                await asyncio.wait_for(old, 2)
        self.assertIs(self.state.story_prepared_book, book)
        self.assertEqual(self.state.story_preparation_progress, progress)
        self.assertNotEqual(self.state.novel_session.to_state().status.value, 'idle')
        self.assertEqual(self.llm.call_count, 1)

    async def test_import_storage_failure_publishes_failed_without_model_calls(self):
        from unittest.mock import patch
        from backend.story.preparation_store import PreparationStorageError
        await self._ready_source()
        calls = self.llm.call_count
        with patch.object(self.state.story_preparation_store, 'migrate_legacy', side_effect=PreparationStorageError()):
            result = await self._import('synthetic.txt', b'abcdefgh', 'utf-8')
        self.assertEqual(result.status_code, 500)
        self.assertEqual(self.state.story_preparation_progress.status, 'failed')
        self.assertEqual(self.state.story_preparation_progress.error_code, 'preparation_storage_failed')
        self.assertIsNone(self.state.story_prepared_book)
        self.assertEqual(self.llm.call_count, calls)

    async def test_import_csv_export_failure_publishes_failed(self):
        from unittest.mock import patch
        from backend.story.adjustments import AdjustmentError
        await self._ready_source()
        with patch('backend.main.ensure_adjustments_file', side_effect=AdjustmentError('adjustments_storage_failed')):
            result = await self._import('synthetic.txt', b'abcdefgh', 'utf-8')
        self.assertEqual(result.status_code, 500)
        self.assertEqual(self.state.story_preparation_progress.status, 'failed')
        self.assertEqual(self.state.story_preparation_progress.error_code, 'adjustments_storage_failed')
        self.assertIsNone(self.state.story_prepared_book)
        self.assertEqual(self.llm.call_count, 1)

    async def test_import_migrates_exact_legacy_cache_without_model_calls(self):
        from unittest.mock import patch, AsyncMock
        from backend.story.intent_identity import intent_fingerprint
        def legacy(*args, **kwargs):
            kwargs['legacy_waveforms'] = True
            return intent_fingerprint(*args, **kwargs)
        with patch('backend.main.intent_fingerprint', legacy):
            await self._ready_source(two_chapters=True)
            old = self.state.story_prepared_book.fingerprint
        forbidden = AsyncMock(side_effect=AssertionError('network forbidden'))
        self.state.llm.complete_json = forbidden
        response = await self._import('synthetic.txt', b'abcdefgh', 'utf-8')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.state.story_preparation_progress.status, 'ready')
        self.assertNotEqual(self.state.story_prepared_book.fingerprint, old)
        self.assertEqual(self.state.novel_session.to_state().status.value, 'idle')
        forbidden.assert_not_awaited()

    async def test_final_play_commit_rejects_enabled_changed_expected_start(self):
        from unittest.mock import patch
        from tests.test_story_endpoints import ManualTransitionClient
        self.state.llm = ManualTransitionClient()
        source_id, mapping = await self._ready_source()
        progress = self.state.story_preparation_progress
        original = self.state._prepared_chapter_local
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(*args, **kwargs):
            plan = await original(*args, **kwargs)
            entered.set()
            await release.wait()
            return plan
        path = f"/api/story/{source_id}/chapters/{mapping.chapters[0].id}/play"
        with patch.object(self.state, "_prepared_chapter_local", blocked):
            flight = asyncio.create_task(self.client.post(path, json={
                "start_operation_id": "old", "expected_task_id": progress.task_id,
                "expected_generation": progress.generation,
                "expected_start_revision": progress.start_revision}))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                with patch("backend.main.save_device_channels"):
                    changed = await self.client.post("/api/device/channels/enabled",
                        json={"channel": "B", "enabled": False})
                self.assertEqual(changed.status_code, 200)
            finally:
                release.set()
                result = await asyncio.wait_for(flight, 2)
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()["code"], "preparation_start_stale")
        self.assertEqual(self.state.novel_session.to_state().status.value, "idle")
        self.assertEqual(self.state.safety.current, {"A": 0, "B": 0})
        fresh = await self.client.post(path, json={"start_operation_id": "new-explicit"})
        self.assertEqual(fresh.status_code, 200)
        self.assertEqual(self.state.llm.call_count, 1)

    async def test_early_analysis_corruption_revokes_public_ready(self):
        source_id, mapping = await self._ready_source()
        for path in (self.root / "analysis").glob("*.json"):
            path.write_bytes(b"{}")
        result = await self.client.post(
            f"/api/story/{source_id}/chapters/{mapping.chapters[0].id}/play",
            json={"start_operation_id": "corrupt"})
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()["code"], "preparation_cache_changed")
        public = (await self.client.get("/api/state")).json()["story"]
        self.assertEqual(public["preparation"]["status"], "failed")
        self.assertEqual(public["preparation"]["error_code"], "preparation_cache_changed")
        self.assertIsNone(self.state.story_prepared_book)
        self.assertEqual(self.state.safety.current, {"A": 0, "B": 0})
        self.assertEqual(self.llm.call_count, 1)

    async def test_early_analysis_and_identity_io_failure_revokes_ready(self):
        from unittest.mock import patch, AsyncMock
        source_id, mapping = await self._ready_source()
        book, progress = self.state.story_prepared_book, self.state.story_preparation_progress
        for target in ("_inspect_story_analysis_offloop", "_inspect_story_preparation_inputs"):
            with self.subTest(target=target):
                self.state.story_prepared_book = book
                self.state.story_preparation_progress = progress
                with patch.object(self.state, target, AsyncMock(side_effect=OSError("synthetic"))):
                    result = await self.client.post(
                        f"/api/story/{source_id}/chapters/{mapping.chapters[0].id}/play",
                        json={"start_operation_id": target})
                self.assertEqual(result.status_code, 409)
                self.assertEqual(result.json()["code"], "preparation_storage_failed")
                public = (await self.client.get("/api/state")).json()["story"]["preparation"]
                self.assertEqual((public["status"], public["error_code"]),
                    ("failed", "preparation_storage_failed"))
                self.assertIsNone(self.state.story_prepared_book)
                self.assertEqual(self.state.safety.current, {"A": 0, "B": 0})
        self.assertEqual(self.llm.call_count, 1)

    async def test_old_early_analysis_failure_preserves_new_ready_generation(self):
        from unittest.mock import patch
        source_id, mapping = await self._ready_source()
        original = self.state._inspect_story_analysis_offloop
        entered, release = asyncio.Event(), asyncio.Event()
        async def blocked(record, **kwargs):
            if record.source_id == source_id:
                entered.set()
                await release.wait()
                raise OSError("synthetic late failure")
            return await original(record, **kwargs)
        with patch.object(self.state, "_inspect_story_analysis_offloop", blocked):
            flight = asyncio.create_task(self.client.post(
                f"/api/story/{source_id}/chapters/{mapping.chapters[0].id}/play",
                json={"start_operation_id": "old"}))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                new_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
                result = await self.client.post(
                    f"/api/story/{new_id}/chapters/{mapping.chapters[0].id}/play",
                    json={"start_operation_id": "new"})
                self.assertEqual(result.status_code, 200)
                book, progress = self.state.story_prepared_book, self.state.story_preparation_progress
            finally:
                release.set()
                old = await asyncio.wait_for(flight, 2)
        self.assertEqual(old.status_code, 409)
        self.assertEqual(old.json()["code"], "preparation_storage_failed")
        self.assertIs(self.state.story_prepared_book, book)
        self.assertEqual(self.state.story_preparation_progress, progress)
        self.assertEqual(self.llm.call_count, 1)

    async def test_finish_publishes_fresh_start_identity_for_one_click_restart(self):
        from unittest.mock import AsyncMock
        source_id, mapping = await self._ready_source(two_chapters=True)
        def start_body(progress, operation):
            return {"start_operation_id": operation, "expected_task_id": progress["task_id"],
                "expected_generation": progress["generation"], "expected_start_revision": progress["start_revision"]}
        preparation_path = f"/api/story/{source_id}/preparation"
        before = (await self.client.get(preparation_path)).json()
        path = f"/api/story/{source_id}/chapters/{mapping.chapters[1].id}/play"
        forbidden = AsyncMock(side_effect=AssertionError("network forbidden after ready"))
        self.state.llm.complete_json = forbidden
        self.assertEqual((await self.client.post(path, json=start_body(before, "first"))).status_code, 200)
        self.assertEqual((await self.client.post("/api/story/finish")).status_code, 200)
        # Reload uses the real public app-state serializer, not internal fields.
        fresh = (await self.client.get("/api/state")).json()["story"]["preparation"]
        self.assertGreater(fresh["start_revision"], before["start_revision"])
        self.assertEqual((await self.client.get(preparation_path)).json(), fresh)
        duplicate_prepare = await self.client.post(preparation_path, json={"operation_id": "prepare"})
        self.assertEqual(duplicate_prepare.json()["start_revision"], fresh["start_revision"])
        stale = await self.client.post(path, json=start_body(before, "stale"))
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["code"], "preparation_start_stale")
        restarted = await self.client.post(path, json=start_body(fresh, "new"))
        self.assertEqual(restarted.status_code, 200)
        forbidden.assert_not_awaited()

    async def test_all_reader_actions_use_prepared_book_without_network(self):
        from unittest.mock import AsyncMock
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        mapping = self._save_two_chapter_two_unit_analysis(story)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        response = await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "prepare-1"})
        self.assertEqual(response.status_code, 202)
        await asyncio.wait_for(asyncio.shield(self.state.story_preparation_task), 2)
        ready = (await self.client.get(f"/api/story/{source_id}/preparation")).json()
        self.assertEqual((ready["status"], ready["completed_chapters"], ready["saved_units"]), ("ready", 2, 3))
        forbidden = AsyncMock(side_effect=AssertionError("network forbidden"))
        self.state.llm.complete_json = forbidden
        started = await self.client.post(f"/api/story/{source_id}/chapters/{mapping.chapters[0].id}/play", json={
            "speed": "standard", "start_operation_id": "start-1", "expected_task_id": ready["task_id"],
            "expected_generation": ready["generation"], "expected_start_revision": ready["start_revision"]})
        self.assertEqual(started.status_code, 200)
        self.assertEqual(started.json()["displayed_unit_count"], 1)
        for path, body in (("pause", {}), ("resume", {"from": "current"}), ("next", {}), ("next", {})):
            result = await self.client.post(f"/api/story/{path}", json=body)
            self.assertEqual(result.status_code, 200, path)
        self.assertEqual(result.json()["chapter_id"], mapping.chapters[1].id)
        self.assertEqual(result.json()["displayed_unit_count"], 1)
        self.assertFalse(result.json()["has_next"])
        self.assertEqual((await self.client.post("/api/story/finish", json={})).status_code, 200)
        self.assertEqual(len(self.harness.store.list()), 2)
        forbidden.assert_not_awaited()

    async def test_selected_second_chapter_still_requires_entire_prepared_book(self):
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        mapping = self._save_two_chapter_two_unit_analysis(story)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        path = f"/api/story/{source_id}/chapters/{mapping.chapters[1].id}/play"
        missing = await self.client.post(path, json={"start_operation_id": "missing"})
        self.assertEqual(missing.status_code, 409)
        self.assertEqual(self.llm.call_count, 0)
        await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "whole"})
        await asyncio.wait_for(asyncio.shield(self.state.story_preparation_task), 2)
        self.assertEqual(self.state.story_preparation_progress.saved_units, 3)
        self.assertEqual(set(self.state.story_prepared_book.plans), {c.id for c in mapping.chapters})
        started = await self.client.post(path, json={"start_operation_id": "second"})
        self.assertEqual(started.status_code, 200)
        self.assertEqual(started.json()["chapter_id"], mapping.chapters[1].id)
        self.assertEqual(self.llm.call_count, 2)

    async def test_all_stop_book_is_ready_with_both_channels_disabled(self):
        import json
        from unittest.mock import AsyncMock
        from tests.test_story_endpoints import RaisingStructuredClient
        class AllStopClient(RaisingStructuredClient):
            async def complete_json(client, _system, content, _schema, **kwargs):
                client.call_count += 1
                return {"scenes": [{"scene_id": scene["scene_id"], "channels": {
                    "A": {"mode": "stop"}, "B": {"mode": "stop"}}} for scene in json.loads(content)["scenes"]]}
        self.state.llm = AllStopClient()
        self.state.safety.set_channel_enabled("A", False)
        self.state.safety.set_channel_enabled("B", False)
        source_id, mapping = await self._ready_source(two_chapters=True)
        self.assertEqual(self.state.story_preparation_progress.status, "ready")
        forbidden = AsyncMock(side_effect=AssertionError("network forbidden"))
        self.state.llm.complete_json = forbidden
        started = await self.client.post(f"/api/story/{source_id}/chapters/{mapping.chapters[0].id}/play", json={"start_operation_id": "stop-only"})
        self.assertEqual(started.status_code, 200)
        self.assertEqual((await self.client.post("/api/story/next")).status_code, 200)
        self.assertEqual(self.state.safety.current, {"A": 0, "B": 0})
        forbidden.assert_not_awaited()

    async def test_restart_reimport_revalidates_all_cached_intents_with_new_seed(self):
        from unittest.mock import AsyncMock
        from backend.story import AnalysisStore
        from backend.story.preparation_store import PreparationStore
        source_id, mapping = await self._ready_source(two_chapters=True)
        old_progress = self.state.story_preparation_progress
        old_book = self.state.story_prepared_book
        fresh = endpoint_fixture.StoryEndpointTests()
        await fresh.asyncSetUp()
        try:
            fresh.state.story_analysis_store.close()
            fresh.state.story_preparation_store.close()
            fresh.state.story_analysis_store = AnalysisStore(self.root / "analysis")
            fresh.state.story_preparation_store = PreparationStore(self.root / "analysis" / "preparation")
            fresh.state.story_seed_factory = lambda: 99
            forbidden = AsyncMock(side_effect=AssertionError("network forbidden after restart"))
            fresh.state.llm.complete_json = forbidden
            self.assertIsNone(fresh.state.active_story_source_id)
            new_id = (await fresh._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
            self.assertNotEqual(new_id, source_id)
            public = (await fresh.client.get('/api/state')).json()['story']['preparation']
            self.assertEqual(public['status'], 'ready')
            self.assertEqual(public['completed_chapters'], 2)
            self.assertTrue(public['adjustments_path'])
            self.assertEqual(fresh.state.novel_session.to_state().status.value, 'idle')
            forbidden.assert_not_awaited()
            self.assertEqual(fresh.state.story_preparation_operations, {})
            self.assertEqual(fresh.state.story_start_operations, {})
            path = f"/api/story/{new_id}/chapters/{mapping.chapters[1].id}/play"
            stale = await fresh.client.post(path, json={"start_operation_id": "old", "expected_task_id": old_progress.task_id,
                "expected_generation": old_progress.generation, "expected_start_revision": old_progress.start_revision})
            self.assertEqual(stale.status_code, 409)
            started = await fresh.client.post(path, json={"start_operation_id": "fresh"})
            self.assertEqual(started.status_code, 200, started.text)
            new_book = fresh.state.story_prepared_book
            self.assertEqual(new_book.fingerprint, old_book.fingerprint)
            self.assertEqual(set(new_book.plans), {c.id for c in mapping.chapters})
            self.assertNotEqual(new_book.local_identities, old_book.local_identities)
            self.assertTrue(all(plan is not old_book.plans[key] for key, plan in new_book.plans.items()))
            forbidden.assert_not_awaited()
        finally:
            await fresh.asyncTearDown()
            fresh.state.story_preparation_store.close()
            fresh.state.story_analysis_store.close()
            while fresh._cleanups:
                cleanup, args, kwargs = fresh._cleanups.pop()
                cleanup(*args, **kwargs)

    async def test_enabled_during_archive_persists_and_prevents_next_start(self):
        import threading
        from unittest.mock import patch
        source_id, story_map = await self._ready_source(two_chapters=True)
        played = await self.client.post(f"/api/story/{source_id}/chapters/{story_map.chapters[0].id}/play",
            json={"start_operation_id": "start"})
        self.assertEqual(played.status_code, 200, played.text)
        entered, release = threading.Event(), threading.Event()
        original = self.harness.store.save
        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic barrier timeout")
            return original(*args, **kwargs)
        revision = self.state.story_preparation_start_revision
        with patch.object(self.harness.store, "save", blocked), patch("backend.main.save_device_channels") as persist:
            advancing = asyncio.create_task(self.client.post("/api/story/next"))
            try:
                await self._wait_for_thread_event(entered)
                changed = await asyncio.wait_for(self.client.post("/api/device/channels/enabled",
                    json={"channel": "B", "enabled": False}), 1)
                self.assertEqual(changed.status_code, 200, changed.text)
                self.assertFalse(self.state.safety.enabled["B"])
                self.assertEqual(self.state.safety.current, {"A": 0, "B": 0})
                persist.assert_called_once_with(self.state.cfg, {"B": {"enabled": False}})
                self.assertGreater(self.state.story_preparation_start_revision, revision)
                self.assertTrue(self.state.story_transition_interrupted)
                self.assertFalse(advancing.done())
            finally:
                release.set()
                result = await asyncio.wait_for(advancing, 2)
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(result.json()["code"], "story_transition_interrupted")
        self.assertEqual(self.state.novel_session.to_state().status.value, "idle")
        self.assertEqual(len(self.harness.store.list()), 1)
        self.assertEqual(self.llm.call_count, 2)
        self.assertIsNone(self.state.story_runtime_owner)

    async def _assert_old_local_read_cannot_publish_to_reimport(self, *, start_new):
        import threading
        from unittest.mock import patch
        import backend.main as main_module
        source_id, story_map = await self._ready_source()
        entered, release = threading.Event(), threading.Event()
        original = main_module._verify_story_source_file
        def blocked(record, *args):
            if record.source_id == source_id:
                entered.set()
                if not release.wait(5):
                    raise RuntimeError("synthetic barrier timeout")
            return original(record, *args)
        with patch.object(main_module, "_verify_story_source_file", blocked):
            old_play = asyncio.create_task(self.client.post(
                f"/api/story/{source_id}/chapters/{story_map.chapters[0].id}/play",
                json={"start_operation_id": "old"}))
            try:
                await self._wait_for_thread_event(entered)
                imported = await self._import("synthetic.txt", b"abcdefgh", "utf-8")
                self.assertEqual(imported.status_code, 200, imported.text)
                replacement_id = imported.json()["source"]["source_id"]
                if start_new:
                    played = await self.client.post(
                        f"/api/story/{replacement_id}/chapters/{story_map.chapters[0].id}/play",
                        json={"start_operation_id": "new"})
                    self.assertEqual(played.status_code, 200, played.text)
                new_progress = self.state.story_preparation_progress
                new_book = self.state.story_prepared_book
            finally:
                release.set()
                result = await asyncio.wait_for(old_play, 2)
        self.assertEqual(result.status_code, 409, result.text)
        self.assertEqual(self.state.story_preparation_progress, new_progress)
        self.assertIs(self.state.story_prepared_book, new_book)
        self.assertEqual(self.state.story_preparation_progress.source_id, replacement_id)
        self.assertEqual(self.llm.call_count, 1)

    async def test_old_local_read_failure_preserves_new_missing_source(self):
        await self._assert_old_local_read_cannot_publish_to_reimport(start_new=False)

    async def test_old_local_read_failure_preserves_new_ready_book(self):
        await self._assert_old_local_read_cannot_publish_to_reimport(start_new=True)

    async def _assert_cancel_waits_for_final_preparation_io(self, target):
        import threading
        from unittest.mock import patch
        import backend.main as main_module
        model = BlockingStructuredClient()
        self.state.llm = model
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        self._save_analysis(story)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        response = await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "cancel-final-io"})
        await asyncio.wait_for(model.started.wait(), 2)
        entered, release = threading.Event(), threading.Event()
        original = getattr(main_module, target)
        def blocked(*args, **kwargs):
            entered.set()
            if not release.wait(5):
                raise RuntimeError("synthetic barrier timeout")
            return original(*args, **kwargs)
        with patch.object(main_module, target, blocked):
            model.release.set()
            task = self.state.story_preparation_task
            owner = self.state.story_runtime_owner
            try:
                await self._wait_for_thread_event(entered)
                await self.client.post(f"/api/story/{source_id}/preparation/cancel", json={"task_id": response.json()["task_id"]})
                with self.assertRaises(asyncio.TimeoutError):
                    await asyncio.wait_for(asyncio.shield(task), 0.05)
                self.assertEqual(self.state.story_preparation_progress.status, "cancelling")
                self.assertIs(self.state.story_runtime_owner, owner)
                self.assertTrue(any(not io.done() for io in self.state.story_source_io_tasks))
            finally:
                release.set()
                await asyncio.wait_for(asyncio.shield(task), 2)
                await asyncio.gather(*tuple(self.state.story_source_io_tasks), return_exceptions=True)
        self.assertEqual(self.state.story_preparation_progress.status, "cancelled")
        self.assertIsNone(self.state.story_runtime_owner)
        self.assertIsNone(self.state.story_prepared_book)
        self.assertEqual(model.call_count, 1)

    async def test_cancel_final_analysis_keeps_owner_until_io_settles(self):
        await self._assert_cancel_waits_for_final_preparation_io("_inspect_import_story_analysis")

    async def test_cancel_final_runtime_identity_keeps_owner_until_io_settles(self):
        await self._assert_cancel_waits_for_final_preparation_io("_story_dlc_version_for_snapshot")

    async def test_cancel_final_fingerprint_keeps_owner_until_io_settles(self):
        await self._assert_cancel_waits_for_final_preparation_io("intent_fingerprint")

    async def test_import_partial_prefix_then_prepare_reuses_later_complete_chapter(self):
        from backend.story.preparation_models import PreparedBatch
        story = self._load_story("synthetic.txt", b"abcdefghijklmnop", "utf-8")
        story_map = self._save_two_chapter_two_unit_analysis(story)
        source_id = (await self._import("synthetic.txt", b"abcdefghijklmnop", "utf-8")).json()["source"]["source_id"]
        await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "full"})
        await asyncio.wait_for(asyncio.shield(self.state.story_preparation_task), 2)
        book, planner = self.state.story_prepared_book, self.state.chapter_planner
        chapter = story_map.chapters[0]
        lookup = self.state.story_preparation_store.inspect(book.fingerprint, story, chapter, planner)
        request = planner.build_batch_request(story, chapter, 0, 1, ())
        batch = PreparedBatch(0, 1, request.request_sha256, lookup.intents[:1])
        self.state.story_preparation_store.save(book.fingerprint, story, chapter, planner, (batch,))
        calls = self.llm.call_count
        imported = await self._import("synthetic.txt", b"abcdefghijklmnop", "utf-8")
        source_id = imported.json()["source"]["source_id"]
        progress = self.state.story_preparation_progress
        self.assertEqual(progress.saved_units, 1)
        self.assertEqual(progress.completed_chapters, 0)
        self.assertEqual(progress.status, "missing")
        self.assertEqual(self.llm.call_count, calls)
        await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "remaining"})
        await asyncio.wait_for(asyncio.shield(self.state.story_preparation_task), 2)
        self.assertEqual(self.state.story_preparation_progress.status, "ready")
        self.assertEqual(self.llm.call_count, calls + 1)

    async def test_http_disconnect_after_reservation_keeps_owned_preparation(self):
        import httpx
        model = BlockingStructuredClient()
        self.state.llm = model
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        self._save_analysis(story)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        response_started = asyncio.Event()
        async def disconnected_transport(scope, receive, send):
            async def blocked_send(message):
                if message["type"] == "http.response.start":
                    response_started.set()
                    await asyncio.Event().wait()
                await send(message)
            await self.app(scope, receive, blocked_send)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=disconnected_transport), base_url="http://testserver") as observer:
            request = asyncio.create_task(observer.post(f"/api/story/{source_id}/preparation", json={"operation_id": "http"}))
            await asyncio.wait_for(response_started.wait(), 2)
            await asyncio.wait_for(model.started.wait(), 2)
            task = self.state.story_preparation_task
            request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request
            self.assertFalse(task.done())
            self.assertFalse(model.cancelled.is_set())
            duplicate = await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "http"})
            self.assertEqual(duplicate.json()["task_id"], self.state.story_preparation.task_id)
            model.release.set()
            await asyncio.wait_for(asyncio.shield(task), 2)
        self.assertEqual(self.state.story_preparation_progress.status, "ready")
        self.assertEqual(model.call_count, 1)

    async def test_two_observers_disconnect_without_cancelling_preparation(self):
        from fastapi import WebSocketDisconnect
        from tests.test_session_endpoints import CapturingWebSocket
        import backend.main as main_module
        model = BlockingStructuredClient()
        self.state.llm = model
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        self._save_analysis(story)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        class Observer(CapturingWebSocket):
            def __init__(self):
                super().__init__()
                self.close = asyncio.Event()
            async def receive_text(self):
                await self.close.wait()
                raise WebSocketDisconnect()
        route = next(route.endpoint for route in self.app.routes if route.path == "/ws")
        self.state.broadcast = main_module.AppState.broadcast.__get__(self.state)
        first, second = Observer(), Observer()
        observers = [asyncio.create_task(route(socket)) for socket in (first, second)]
        await self._wait_for_condition(lambda: len(self.state.ws_clients) == 2, "observers not attached")
        await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "observers"})
        await asyncio.wait_for(model.started.wait(), 2)
        task = self.state.story_preparation_task
        first.close.set()
        await asyncio.wait_for(observers[0], 2)
        self.assertFalse(task.done())
        second.close.set()
        await asyncio.wait_for(observers[1], 2)
        self.assertFalse(model.cancelled.is_set())
        model.release.set()
        await asyncio.wait_for(asyncio.shield(task), 2)
        self.assertEqual(self.state.story_preparation_progress.status, "ready")
        self.assertEqual(model.call_count, 1)

    async def test_cancel_after_local_validation_before_ready_never_publishes_ready(self):
        from unittest.mock import patch
        import backend.main as main_module
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        self._save_analysis(story)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        validated = asyncio.Event()
        original = main_module.WholeBookPreparer.load_local
        async def hold_candidate(preparer, *args, **kwargs):
            candidate = await original(preparer, *args, **kwargs)
            validated.set()
            await asyncio.Event().wait()
            return candidate
        with patch.object(main_module.WholeBookPreparer, "load_local", hold_candidate):
            response = await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "cancel-ready"})
            task = self.state.story_preparation_task
            await asyncio.wait_for(validated.wait(), 2)
            await self.client.post(f"/api/story/{source_id}/preparation/cancel", json={"task_id": response.json()["task_id"]})
            await asyncio.wait_for(asyncio.shield(task), 2)
        self.assertEqual(self.state.story_preparation_progress.status, "cancelled")
        self.assertIsNone(self.state.story_prepared_book)
        self.assertIsNone(self.state.story_runtime_owner)

    async def test_start_failure_after_archive_does_not_archive_again(self):
        from unittest.mock import patch
        source_id, story_map = await self._ready_source(two_chapters=True)
        played = await self.client.post(f"/api/story/{source_id}/chapters/{story_map.chapters[0].id}/play", json={"start_operation_id": "start"})
        self.assertEqual(played.status_code, 200, played.text)
        with patch.object(self.state.novel_session, "start", side_effect=RuntimeError("synthetic start failure")):
            result = await self.client.post("/api/story/next")
        self.assertEqual(result.json()["code"], "story_transition_interrupted")
        self.assertIn("current chapter saved", result.json()["error"])
        self.assertEqual(len(self.harness.store.list()), 1)
        repeated = await self.client.post("/api/story/next")
        self.assertNotEqual(repeated.status_code, 200)
        self.assertEqual(len(self.harness.store.list()), 1)
        self.assertEqual(self.state.safety.current["A"], 0)
        self.assertEqual(self.state.safety.current["B"], 0)
        self.assertIsNone(self.state.story_runtime_owner)
        self.assertFalse(self.harness.controller.archive_persistence_pending)

    async def test_every_failed_progress_is_publicly_controlled(self):
        from unittest.mock import patch
        from backend.story.planner import ChapterPlanSafetyError
        import backend.main as main_module
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        self._save_analysis(story)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        observed = []
        async def observe():
            progress = self.state.story_preparation_progress
            if progress.status == "failed":
                observed.append(progress.error_code)
        self.state.broadcast = observe
        with patch.object(main_module.ChapterPlanner, "prepare_intents", side_effect=ChapterPlanSafetyError("synthetic")):
            await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "errors"})
            await asyncio.wait_for(asyncio.shield(self.state.story_preparation_task), 2)
        self.assertTrue(observed)
        self.assertEqual(set(observed), {"chapter_plan_safety_rejected"})

    async def test_reimport_restores_complete_cached_counts_and_ready(self):
        await self._ready_source(two_chapters=True)
        calls = self.llm.call_count
        imported = await self._import("synthetic.txt", b"abcdefgh", "utf-8")
        source_id = imported.json()["source"]["source_id"]
        progress = (await self.client.get(f"/api/story/{source_id}/preparation")).json()
        self.assertEqual(progress["saved_units"], 2)
        self.assertEqual(progress["completed_chapters"], 2)
        self.assertEqual(progress["status"], "ready")
        self.assertIsNotNone(self.state.story_prepared_book)
        self.assertEqual(self.llm.call_count, calls)

    async def test_import_cancels_owned_preparation_before_replacing_source(self):
        model = BlockingStructuredClient()
        self.state.llm = model
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        self._save_analysis(story)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "prepare"})
        await asyncio.wait_for(model.started.wait(), 1)
        replaced = await self._import("replacement.txt", b"ijklmnop", "utf-8")
        self.assertEqual(replaced.status_code, 200, replaced.text)
        self.assertTrue(model.cancelled.is_set())
        self.assertNotEqual(self.state.active_story_source_id, source_id)
        self.assertIsNone(self.state.story_preparation_task)
        self.assertIsNone(self.state.story_runtime_owner)

    async def test_cap_during_archive_starts_next_chapter_with_current_limit(self):
        import threading
        from unittest.mock import patch
        source_id, story_map = await self._ready_source(two_chapters=True)
        played = await self.client.post(f"/api/story/{source_id}/chapters/{story_map.chapters[0].id}/play", json={"start_operation_id": "start"})
        self.assertEqual(played.status_code, 200, played.text)
        entered, release = threading.Event(), threading.Event()
        save = self.harness.store.save
        def blocked_save(*args, **kwargs):
            entered.set()
            release.wait(3)
            return save(*args, **kwargs)
        with patch.object(self.harness.store, "save", side_effect=blocked_save):
            next_request = asyncio.create_task(self.client.post("/api/story/next"))
            try:
                await self._wait_for_thread_event(entered)
                response = await asyncio.wait_for(self.client.post("/api/device/channels/cap", json={"channel": "A", "value": 20}), 1)
                self.assertEqual(response.status_code, 200, response.text)
                self.assertEqual(self.state.safety.cap_for("A"), 20)
                self.assertEqual(self.state.safety.current["A"], 0)
                self.assertFalse(self.state.story_reader_identity_invalidated)
                self.assertFalse(next_request.done())
            finally:
                release.set()
                result = await asyncio.wait_for(next_request, 2)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(result.json()["chapter_id"], story_map.chapters[1].id)
        self.assertLessEqual(self.state.safety.current["A"], 20)
        self.assertEqual(len(self.harness.store.list()), 1)
        repeated = await self.client.post("/api/story/next")
        self.assertNotEqual(repeated.status_code, 200)
        self.assertEqual(len(self.harness.store.list()), 1)
        self.assertEqual(self.llm.call_count, 2)

    async def test_duplicate_prepare_has_one_owned_task_and_http_returns_early(self):
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        self._save_analysis(story, two_chapters=True)
        imported = await self._import("synthetic.txt", b"abcdefgh", "utf-8")
        source_id = imported.json()["source"]["source_id"]
        blocked = BlockingStructuredClient()
        self.state.llm = blocked
        path = f"/api/story/{source_id}/preparation"
        first = await self.client.post(path, json={"operation_id": "click-1"})
        self.assertEqual(first.status_code, 202)
        await asyncio.wait_for(blocked.started.wait(), 1)
        duplicate = await self.client.post(path, json={"operation_id": "click-1"})
        self.assertEqual(first.json()["task_id"], duplicate.json()["task_id"])
        self.assertEqual(blocked.call_count, 1)
        task = self.state.story_preparation_task
        cancelled = await self.client.post(path + "/cancel", json={"task_id": first.json()["task_id"]})
        self.assertIn(cancelled.json()["status"], ("cancelling", "cancelled"))
        await asyncio.wait_for(asyncio.shield(task), 1)
        self.assertEqual((await self.client.get(path)).json()["status"], "cancelled")
        self.assertIsNone(self.state.story_runtime_owner)

    async def test_play_without_complete_preparation_never_requests_model(self):
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        story_map = self._save_analysis(story, two_chapters=True)
        imported = await self._import("synthetic.txt", b"abcdefgh", "utf-8")
        source_id = imported.json()["source"]["source_id"]
        response = await self.client.post(f"/api/story/{source_id}/chapters/{story_map.chapters[0].id}/play",
            json={"speed": "standard", "start_operation_id": "start-1"})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()["code"], "preparation_incomplete")
        self.assertEqual(self.llm.call_count, 0)

    async def test_ready_play_next_resume_and_duplicate_start_are_local(self):
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        story_map = self._save_analysis(story, two_chapters=True)
        imported = await self._import("synthetic.txt", b"abcdefgh", "utf-8")
        source_id = imported.json()["source"]["source_id"]
        prepared = await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "prepare-1"})
        self.assertEqual(prepared.status_code, 202)
        await asyncio.wait_for(asyncio.shield(self.state.story_preparation_task), 2)
        progress = (await self.client.get(f"/api/story/{source_id}/preparation")).json()
        self.assertEqual(progress["status"], "ready", progress)
        calls = self.llm.call_count
        path = f"/api/story/{source_id}/chapters/{story_map.chapters[0].id}/play"
        body = {"speed": "standard", "start_operation_id": "start-1"}
        first = await self.client.post(path, json=body)
        self.assertEqual(first.status_code, 200, first.text)
        duplicate = await self.client.post(path, json=body)
        self.assertEqual(duplicate.json(), first.json())
        self.assertEqual((await self.client.post("/api/story/pause")).status_code, 200)
        resume = await self.client.post("/api/story/resume", json={"from": "current"})
        self.assertEqual(resume.status_code, 200, resume.text)
        following = await self.client.post("/api/story/next")
        self.assertEqual(following.status_code, 200, following.text)
        self.assertEqual(self.llm.call_count, calls)

    async def _ready_source(self, two_chapters=False):
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        story_map = self._save_analysis(story, two_chapters=two_chapters)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        response = await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "prepare"})
        self.assertEqual(response.status_code, 202)
        await asyncio.wait_for(asyncio.shield(self.state.story_preparation_task), 2)
        return source_id, story_map

    async def test_cap_changes_keep_reader_and_multiplier_active(self):
        self._replace_planner_client(endpoint_fixture.ChangingStrengthClient())
        source_id, story_map = await self._ready_source(two_chapters=True)
        calls = self.llm.call_count
        path = f"/api/story/{source_id}/chapters/{story_map.chapters[0].id}/play"
        played = await self.client.post(path, json={"start_operation_id": "start"})
        self.assertEqual(played.status_code, 200)
        original = self.state.safety.user_caps["A"]
        self.assertGreater(self.state.safety.current["A"], 20)
        unchanged_b = self.state.safety.current["B"]
        changed = await self.client.post("/api/device/channels/cap", json={"channel": "A", "value": 20})
        self.assertEqual(changed.status_code, 200)
        self.assertEqual(self.state.safety.current, {"A": 20, "B": unchanged_b})
        self.assertEqual(self.state.novel_session.to_state().status.value, "running")
        self.assertEqual(self.state.story_preparation_progress.status, "ready")
        session_id = self.state.timeline_session.to_state().session_id
        multiplier = await self.client.post(
            f"/api/story/sessions/{session_id}/output-multiplier",
            json={"channel": "A", "output_percent": 125})
        self.assertEqual(multiplier.status_code, 200, multiplier.text)
        self.assertEqual(multiplier.json()["output_percent"], {"A": 125, "B": 100})
        self.assertEqual(self.state.safety.current, {"A": 20, "B": unchanged_b})
        await self.client.post("/api/device/channels/cap", json={"channel": "A", "value": original})
        self.assertEqual(self.state.safety.current, {"A": 20, "B": unchanged_b})
        self.assertEqual((await self.client.post("/api/story/pause")).status_code, 200)
        resumed = await self.client.post("/api/story/resume", json={"from": "current"})
        self.assertEqual(resumed.status_code, 200, resumed.text)
        next_result = await self.client.post("/api/story/next")
        self.assertEqual(next_result.status_code, 200, next_result.text)
        self.assertFalse(self.state.story_reader_identity_invalidated)
        self.assertEqual(self.state.story_preparation_progress.status, "ready")
        self.assertEqual(self.llm.call_count, calls)
        self.assertEqual((await self.client.post("/api/story/finish")).status_code, 200)
        self.assertFalse(self.state.story_reader_identity_invalidated)
        restarted = await self.client.post(path, json={"start_operation_id": "after-finish"})
        self.assertEqual(restarted.status_code, 200)
        self.assertEqual(self.llm.call_count, calls)

    async def test_reimport_restores_complete_cache_prepared_at_old_caps(self):
        from dataclasses import replace
        from unittest.mock import patch

        def old_signature(*args, **kwargs):
            return replace(signature(*args, **kwargs), caps=(("A", 40), ("B", 43)))

        signature = self.state._story_runtime_signature
        with patch.object(self.state, "_story_runtime_signature", side_effect=old_signature):
            _, mapping = await self._ready_source(two_chapters=True)
            prepared = self.state.story_prepared_book
        for channel in ("A", "B"):
            response = await self.client.post("/api/device/channels/cap",
                json={"channel": channel, "value": 50})
            self.assertEqual(response.status_code, 200, response.text)
        calls = self.llm.call_count
        response = await self._import("synthetic.txt", b"abcdefgh", "utf-8")
        self.assertEqual(response.status_code, 200, response.text)
        source_id = response.json()["source"]["source_id"]
        self.assertEqual(self.state.story_preparation_progress.status, "ready")
        self.assertEqual(self.state.story_prepared_book.fingerprint, prepared.fingerprint)
        played = await self.client.post(
            f"/api/story/{source_id}/chapters/{mapping.chapters[0].id}/play",
            json={"start_operation_id": "legacy-caps"})
        self.assertEqual(played.status_code, 200, played.text)
        self.assertEqual(self.llm.call_count, calls)

    async def test_cancel_admitted_disk_write_keeps_owner_until_settled(self):
        import threading
        from unittest.mock import patch
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        self._save_analysis(story, two_chapters=True)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        entered, release = threading.Event(), threading.Event()
        save = self.state.story_preparation_store.save
        def blocked_save(*args):
            entered.set()
            if not release.wait(3):
                raise RuntimeError("test barrier timed out")
            return save(*args)
        path = f"/api/story/{source_id}/preparation"
        with patch.object(self.state.story_preparation_store, "save", side_effect=blocked_save):
            started = await self.client.post(path, json={"operation_id": "prepare"})
            task = self.state.story_preparation_task
            try:
                await self._wait_for_thread_event(entered)
                cancelled = await self.client.post(path + "/cancel", json={"task_id": started.json()["task_id"]})
                self.assertEqual(cancelled.json()["status"], "cancelling")
                self.assertIsNotNone(self.state.story_runtime_owner)
                busy = await self.client.post(path, json={"operation_id": "new"})
                self.assertEqual(busy.json()["code"], "story_runtime_busy")
                self.assertEqual(self.llm.call_count, 1)
            finally:
                release.set()
                await asyncio.wait_for(asyncio.shield(task), 2)
        self.assertEqual(self.state.story_preparation_progress.status, "cancelled")
        self.assertIsNone(self.state.story_prepared_book)
        self.assertIsNone(self.state.story_runtime_owner)
        self.assertEqual(self.llm.call_count, 1)

    async def test_enabled_during_prepare_preserves_fingerprint_but_rejects_stale_start(self):
        from unittest.mock import patch
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        story_map = self._save_analysis(story)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        blocked = BlockingStructuredClient()
        self.state.llm = blocked
        path = f"/api/story/{source_id}/preparation"
        first = (await self.client.post(path, json={"operation_id": "prepare"})).json()
        await asyncio.wait_for(blocked.started.wait(), 1)
        context = self.state.story_preparation
        fingerprint = context.fingerprint
        with patch("backend.main.save_device_channels"):
            enabled = await self.client.post("/api/device/channels/enabled", json={"channel": "A", "enabled": False})
        self.assertEqual(enabled.status_code, 200)
        self.assertIs(self.state.story_preparation, context)
        self.assertEqual(context.fingerprint, fingerprint)
        task = self.state.story_preparation_task
        blocked.release.set()
        await asyncio.wait_for(asyncio.shield(task), 2)
        progress = (await self.client.get(path)).json()
        self.assertEqual(progress["status"], "ready")
        self.assertGreater(progress["start_revision"], first["start_revision"])
        response = await self.client.post(f"/api/story/{source_id}/chapters/{story_map.chapters[0].id}/play",
            json={"start_operation_id": "auto", "expected_task_id": first["task_id"],
                  "expected_generation": first["generation"], "expected_start_revision": first["start_revision"]})
        self.assertEqual(response.json()["code"], "preparation_start_stale")
        self.assertEqual(blocked.call_count, 1)

    async def test_disabled_set_local_play_is_safety_rejected_without_model(self):
        from tests.test_story_endpoints import ManualTransitionClient
        from unittest.mock import patch
        client = ManualTransitionClient()
        self.state.llm = client
        source_id, story_map = await self._ready_source()
        fingerprint = self.state.story_prepared_book.fingerprint
        with patch("backend.main.save_device_channels"):
            await self.client.post("/api/device/channels/enabled", json={"channel": "A", "enabled": False})
        response = await self.client.post(f"/api/story/{source_id}/chapters/{story_map.chapters[0].id}/play",
            json={"start_operation_id": "explicit"})
        self.assertEqual(response.status_code, 422)
        self.assertEqual(response.json()["code"], "chapter_plan_safety_rejected")
        self.assertEqual(client.call_count, 1)
        self.assertEqual(self.state.novel_session.to_state().status.value, "idle")
        self.assertEqual(self.state.safety.current["A"], 0)

    async def test_reimport_clears_operation_snapshots_and_requires_local_start(self):
        source_id, story_map = await self._ready_source()
        progress = self.state.story_preparation_progress
        self.assertEqual(progress.status, "ready")
        imported = await self._import("synthetic.txt", b"abcdefgh", "utf-8")
        new_id = imported.json()["source"]["source_id"]
        self.assertNotEqual(new_id, source_id)
        self.assertIsNotNone(self.state.story_prepared_book)
        self.assertEqual(self.state.story_preparation_operations, {})
        current = (await self.client.get(f"/api/story/{new_id}/preparation")).json()
        self.assertEqual(current["status"], "ready")
        local = await self.client.post(f"/api/story/{new_id}/chapters/{story_map.chapters[0].id}/play",
            json={"start_operation_id": "local"})
        self.assertEqual(local.status_code, 200, local.text)
        self.assertEqual(self.llm.call_count, 1)

    async def test_changed_source_file_cannot_publish_ready(self):
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        self._save_analysis(story)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        blocked = BlockingStructuredClient()
        self.state.llm = blocked
        await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "prepare"})
        await asyncio.wait_for(blocked.started.wait(), 1)
        task = self.state.story_preparation_task
        self.state.story_sources[source_id].storage_path.write_bytes(b"changed")
        blocked.release.set()
        await asyncio.wait_for(asyncio.shield(task), 2)
        self.assertEqual(self.state.story_preparation_progress.status, "failed")
        self.assertEqual(self.state.story_preparation_progress.error_code, "preparation_cache_changed")
        self.assertIsNone(self.state.story_prepared_book)

    async def test_reenable_preserves_existing_plan_until_explicit_resume(self):
        from tests.test_story_endpoints import ManualTransitionClient
        from unittest.mock import patch
        model = ManualTransitionClient()
        self.state.llm = model
        source_id, story_map = await self._ready_source()
        response = await self.client.post(f"/api/story/{source_id}/chapters/{story_map.chapters[0].id}/play", json={"start_operation_id": "start"})
        self.assertEqual(response.status_code, 200)
        original_plan = self.state.novel_session.plan
        with patch("backend.main.save_device_channels"):
            await self.client.post("/api/device/channels/enabled", json={"channel": "A", "enabled": False})
            rejected = await self.client.post("/api/story/resume", json={"from": "current"})
            self.assertEqual(rejected.json()["code"], "chapter_plan_safety_rejected")
            await self.client.post("/api/device/channels/enabled", json={"channel": "A", "enabled": True})
        self.assertEqual(self.state.safety.current["A"], 0)
        resumed = await self.client.post("/api/story/resume", json={"from": "current"})
        self.assertEqual(resumed.status_code, 200, resumed.text)
        self.assertIs(self.state.novel_session.plan, original_plan)
        self.assertEqual(model.call_count, 1)

    async def test_shutdown_cancels_owned_request_before_closing_client(self):
        from tests.test_story_endpoints import CloseAwareStructuredClient
        import backend.main as main_module
        model = CloseAwareStructuredClient(blocked=True)
        self.state.llm = model
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        self._save_analysis(story)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "prepare"})
        await asyncio.wait_for(model.started.wait(), 1)
        await asyncio.wait_for(main_module.AppState.shutdown(self.state), 2)
        self.assertTrue(model.cancelled.is_set())
        self.assertTrue(model.closed)
        self.assertIsNone(self.state.story_runtime_owner)
        self.assertIsNone(self.state.story_preparation_task)
        self.assertFalse(self.state.story_source_io_tasks)

    async def test_mutated_waveform_bytes_invalidates_same_named_plan(self):
        source_id, story_map = await self._ready_source()
        response = await self.client.post(f"/api/story/{source_id}/chapters/{story_map.chapters[0].id}/play", json={"start_operation_id": "start"})
        self.assertEqual(response.status_code, 200)
        pattern = next(iter(self.state.safety.presets))
        self.state.safety.presets[pattern] = ["0102030405060708"]
        await self.client.post("/api/story/pause")
        rejected = await self.client.post("/api/story/resume", json={"from": "current"})
        self.assertEqual(rejected.status_code, 409)
        self.assertEqual(rejected.json()["code"], "preparation_conditions_changed")
        self.assertEqual(self.llm.call_count, 1)

    async def test_planner_and_fingerprint_work_leave_transition_lock_and_loop(self):
        import threading
        from unittest.mock import patch
        import backend.main as main_module
        story = self._load_story("synthetic.txt", b"abcdefgh", "utf-8")
        story_map = self._save_analysis(story, two_chapters=True)
        source_id = (await self._import("synthetic.txt", b"abcdefgh", "utf-8")).json()["source"]["source_id"]
        loop_thread = threading.get_ident()
        observations = []
        build = self.state._build_story_planner
        fingerprint = main_module.intent_fingerprint
        def guarded_build(*args, **kwargs):
            observations.append(("planner", threading.get_ident(), self.state.timeline_transition_lock.locked()))
            return build(*args, **kwargs)
        def guarded_fingerprint(*args, **kwargs):
            observations.append(("fingerprint", threading.get_ident(), self.state.timeline_transition_lock.locked()))
            return fingerprint(*args, **kwargs)
        with patch.object(self.state, "_build_story_planner", side_effect=guarded_build), patch.object(main_module, "intent_fingerprint", side_effect=guarded_fingerprint):
            started = await self.client.post(f"/api/story/{source_id}/preparation", json={"operation_id": "prepare"})
            self.assertEqual(started.status_code, 202)
            await asyncio.wait_for(asyncio.shield(self.state.story_preparation_task), 2)
            played = await self.client.post(f"/api/story/{source_id}/chapters/{story_map.chapters[0].id}/play", json={"start_operation_id": "start"})
            self.assertEqual(played.status_code, 200, played.text)
            await self.client.post("/api/story/pause")
            resumed = await self.client.post("/api/story/resume", json={"from": "current"})
            self.assertEqual(resumed.status_code, 200, resumed.text)
            following = await self.client.post("/api/story/next")
            self.assertEqual(following.status_code, 200, following.text)
        self.assertTrue(observations)
        self.assertTrue(all(thread != loop_thread and not locked for _, thread, locked in observations),
            "planner/fingerprint computation ran on loop or under transition lock")
