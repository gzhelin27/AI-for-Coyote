import asyncio
import json
import unittest
from dataclasses import replace
from unittest.mock import AsyncMock, patch

from backend.llm import StructuredResponseError
from backend.story import planner as planner_module
from backend.timeline.models import DirectiveMode
from tests.preparation_helpers import make_preparation_story, make_preparation_planner, SyntheticClient


class PreparationTests(unittest.IsolatedAsyncioTestCase):
    async def test_compatibility_plan_splits_oversize_request_before_network(self):
        story, mapping = make_preparation_story((20,))
        client = SyntheticClient()
        with patch.object(planner_module, "_MAX_CANONICAL_REQUEST_BYTES", 2400):
            plan = await make_preparation_planner(client).plan(
                story, mapping, mapping.chapters[0].id, speed="standard", seed=1)
        self.assertEqual(len(plan.plot_events), 20)
        self.assertGreater(len(client.requests), 1)

    async def prepare(self, planner, story, mapping, **options):
        from backend.story.preparation_models import PreparationBudget
        defaults = dict(prefix=(), budget=PreparationBudget(), checkpoint=AsyncMock(), commit=AsyncMock(), report=AsyncMock())
        defaults.update(options)
        return await planner.prepare_intents(story, mapping, mapping.chapters[0].id, **defaults)

    async def test_single_scene_length_has_no_partial_commit(self):
        from backend.story.preparation_models import PreparationError
        story, mapping = make_preparation_story((1,))
        client = SyntheticClient()
        client.complete_json = AsyncMock(side_effect=StructuredResponseError(code="output_truncated"))
        commit = AsyncMock()
        with self.assertRaisesRegex(PreparationError, "preparation_scene_too_large"):
            await self.prepare(make_preparation_planner(client), story, mapping, commit=commit)
        self.assertEqual(client.complete_json.await_count, 1)
        commit.assert_not_awaited()

    async def test_third_transient_failure_terminates_and_uses_one_three_backoff(self):
        from backend.story.preparation_models import PreparationBudget
        story, mapping = make_preparation_story((1,))
        client = SyntheticClient()
        client.complete_json = AsyncMock(side_effect=StructuredResponseError(code="transient"))
        sleep, commit, report = AsyncMock(), AsyncMock(), AsyncMock()
        budget = PreparationBudget(sleep=sleep)
        with self.assertRaises(StructuredResponseError) as caught:
            await self.prepare(make_preparation_planner(client), story, mapping, budget=budget, commit=commit, report=report)
        self.assertEqual(caught.exception.code, "transient")
        self.assertEqual(budget.requests, 3)
        self.assertEqual([c.args[0] for c in sleep.await_args_list], [1, 3])
        self.assertEqual([c.args[0].phase for c in report.await_args_list],
                         ["requesting", "retrying", "requesting", "retrying", "requesting"])
        commit.assert_not_awaited()

    async def test_request_body_limit_splits_before_counting_network(self):
        from backend.story.preparation_models import PreparationBudget
        story, mapping = make_preparation_story((20,))
        client = SyntheticClient()
        planner = make_preparation_planner(client)
        commits = []
        async def commit(batches):
            commits.append(batches)
        budget = PreparationBudget()
        with patch.object(planner_module, "_MAX_CANONICAL_REQUEST_BYTES", 2400):
            intents = await self.prepare(planner, story, mapping, budget=budget, commit=commit)
        self.assertEqual(len(intents), 20)
        self.assertEqual(budget.requests, len(client.requests))
        self.assertGreater(len(client.requests), 1)
        self.assertTrue(all(len(r["scenes"]) < 20 for r in client.requests))
        self.assertEqual(commits[-1][-1].end, 20)

    async def test_restart_prefix_rebuilds_identical_request_and_rejects_tampering(self):
        from backend.story.planner import ChapterPlanError
        story, mapping = make_preparation_story((21,))
        client, commits = SyntheticClient(), []
        async def commit(batches):
            commits.append(batches)
        planner = make_preparation_planner(client)
        intents = await self.prepare(planner, story, mapping, commit=commit)
        resumed_client = SyntheticClient()
        resumed = make_preparation_planner(resumed_client)
        result = await self.prepare(resumed, story, mapping, prefix=commits[0])
        self.assertEqual(result, intents)
        self.assertEqual(resumed_client.requests, [client.requests[1]])
        for invalid in ((replace(commits[0][0], start=1),),
                        (replace(commits[0][0], request_sha256="0" * 64),),
                        (replace(commits[0][0], intents=()),)):
            with self.assertRaises(ChapterPlanError):
                await self.prepare(resumed, story, mapping, prefix=invalid)
        self.assertEqual(len(resumed_client.requests), 1)

    async def test_failed_commit_prevents_right_request_and_bad_batch_is_atomic(self):
        from backend.story.planner import ChapterPlanError
        story, mapping = make_preparation_story((21,))
        client = SyntheticClient()
        with self.assertRaises(OSError):
            await self.prepare(make_preparation_planner(client), story, mapping,
                               commit=AsyncMock(side_effect=OSError("synthetic failure")))
        self.assertEqual(len(client.requests), 1)
        actual = client.complete_json
        async def malformed(*args, **kwargs):
            response = await actual(*args, **kwargs)
            response["scenes"][-1]["channels"]["A"] = {"mode": "set", "base_strength": 41}
            return response
        client.complete_json = malformed
        commit = AsyncMock()
        with self.assertRaises(ChapterPlanError):
            await self.prepare(make_preparation_planner(client), story, mapping, commit=commit)
        commit.assert_not_awaited()

    async def test_initial_keep_remains_stopped_and_revalidation_uses_same_events(self):
        from backend.story.preparation_models import ChannelIntent, SceneIntent
        from backend.story.planner import ChapterPlanError
        story, mapping = make_preparation_story((1,))
        client = SyntheticClient()
        planner = make_preparation_planner(client)
        intents = (SceneIntent(mapping.chapters[0].scenes[0].id,
                               {c: ChannelIntent(DirectiveMode.KEEP) for c in ("A", "B")}),)
        plan = planner.resolve_intents(story, mapping, mapping.chapters[0].id, intents, speed="standard", seed=1)
        self.assertTrue(all(d.mode is DirectiveMode.KEEP and d.resolved_strength is None
                            for d in plan.plot_events[0].channels.values()))
        with patch.object(planner_module, "TimelineResolver", side_effect=AssertionError("reroll forbidden")):
            planner.validate_plan(plan)
        self.assertEqual(client.requests, [])
        invalid = (replace(intents[0], channels={"A": ChannelIntent(DirectiveMode.SET, 41), "B": ChannelIntent(DirectiveMode.STOP)}),)
        with self.assertRaises(ChapterPlanError):
            planner.resolve_intents(story, mapping, mapping.chapters[0].id, invalid, speed="standard", seed=1)

    async def test_wall_clock_expiry_after_response_prevents_commit(self):
        from backend.story.preparation_models import PreparationBudget, PreparationError
        story, mapping = make_preparation_story((1,))
        now, client = [0], SyntheticClient()
        actual = client.complete_json
        async def response(*args, **kwargs):
            now[0] = 3600
            return await actual(*args, **kwargs)
        client.complete_json = response
        commit = AsyncMock()
        with self.assertRaisesRegex(PreparationError, "preparation_budget_exhausted"):
            await self.prepare(make_preparation_planner(client), story, mapping,
                               budget=PreparationBudget(clock=lambda: now[0]), commit=commit)
        commit.assert_not_awaited()

    async def test_split_waits_for_left_commit_and_uses_folded_keep(self):
        self.assertTrue(hasattr(planner_module.ChapterPlanner, "prepare_intents"))
        from backend.story.preparation_models import PreparationBudget
        story, mapping = make_preparation_story((20,))
        client, commits = SyntheticClient(), []
        actual = client.complete_json
        async def limited(system, content, schema, **options):
            request = json.loads(content)
            if len(request["scenes"]) > 10:
                raise StructuredResponseError(code="output_truncated")
            if request["scenes"][0]["index"] == 10:
                self.assertEqual(len(commits), 1)
                self.assertEqual(request["preceding_scene"]["channels"]["A"], {"mode": "set", "base_strength": 10})
            return await actual(system, content, schema, **options)
        client.complete_json = limited
        planner = make_preparation_planner(client)
        async def commit(batches):
            commits.append(batches)
        intents = await planner.prepare_intents(story, mapping, mapping.chapters[0].id,
            prefix=(), budget=PreparationBudget(), checkpoint=AsyncMock(), commit=commit, report=AsyncMock())
        self.assertEqual([(b.start, b.end) for b in commits[-1]], [(0, 10), (10, 20)])
        self.assertEqual(len(intents), 20)
        client.complete_json = AsyncMock(side_effect=AssertionError("network forbidden"))
        plan = planner.resolve_intents(story, mapping, mapping.chapters[0].id, intents, speed="standard", seed=71)
        self.assertEqual(len(plan.plot_events), 20)
        planner.validate_plan(plan)
        client.complete_json.assert_not_awaited()

    async def test_budget_limits_and_retry_delays(self):
        self.assertTrue(hasattr(planner_module, "PreparationBudget"))
        from backend.story.preparation_models import PreparationBudget, PreparationError
        now, slept = [0.0], []
        async def sleep(delay):
            slept.append(delay)
            now[0] += delay
        budget = PreparationBudget(clock=lambda: now[0], sleep=sleep)
        for _ in range(200):
            self.assertEqual(budget.before_request(), 120)
        with self.assertRaisesRegex(PreparationError, "preparation_budget_exhausted"):
            budget.before_request()
        self.assertEqual(budget.requests, 200)
        budget = PreparationBudget(clock=lambda: now[0], sleep=sleep)
        await budget.wait_retry(1, None)
        await budget.wait_retry(2, None)
        await budget.wait_retry(1, 30)
        self.assertEqual(slept, [1, 3, 30])
        for delay in (31, 3600):
            with self.assertRaisesRegex(PreparationError, "preparation_retry_later"):
                await budget.wait_retry(1, delay)
        now[0] = 3599
        with self.assertRaisesRegex(PreparationError, "preparation_retry_later"):
            await budget.wait_retry(1, 1)
        with self.assertRaisesRegex(PreparationError, "preparation_budget_exhausted"):
            await budget.wait_retry(1, None)
        now[0] = 3600
        with self.assertRaisesRegex(PreparationError, "preparation_budget_exhausted"):
            budget.before_request()

    async def test_shared_budget_stops_before_actual_request_201(self):
        from backend.story.preparation_models import PreparationBudget, PreparationError
        story, mapping = make_preparation_story((1,))
        client = SyntheticClient()
        planner = make_preparation_planner(client)
        budget = PreparationBudget(clock=lambda: 0)
        for _ in range(200):
            await self.prepare(planner, story, mapping, budget=budget)
        with self.assertRaisesRegex(PreparationError, "preparation_budget_exhausted"):
            await self.prepare(planner, story, mapping, budget=budget)
        self.assertEqual(len(client.requests), 200)

    async def test_request_timeout_retries_with_remaining_transport_limit(self):
        from backend.story.preparation_models import PreparationBudget
        story, mapping = make_preparation_story((1,))
        client = SyntheticClient()
        actual = client.complete_json
        options_seen, slept = [], []
        async def timed(*args, **options):
            options_seen.append(options)
            if len(options_seen) == 1:
                raise TimeoutError()
            return await actual(*args, **options)
        async def sleep(delay):
            slept.append(delay)
        client.complete_json = timed
        intents = await self.prepare(make_preparation_planner(client), story, mapping,
            budget=PreparationBudget(clock=lambda: 0, max_seconds=60, sleep=sleep))
        self.assertEqual(len(intents), 1)
        self.assertEqual(slept, [1])
        self.assertEqual(options_seen, [{"max_tokens": 12000, "timeout_s": 60}] * 2)

    async def test_cancelling_request_prevents_commit(self):
        story, mapping = make_preparation_story((1,))
        client = SyntheticClient()
        entered = asyncio.Event()
        async def pending(*args, **options):
            entered.set()
            await asyncio.Event().wait()
        client.complete_json = pending
        commit = AsyncMock()
        task = asyncio.create_task(self.prepare(make_preparation_planner(client), story, mapping, commit=commit))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task
        commit.assert_not_awaited()

    async def test_retry_sleep_can_be_cancelled(self):
        self.assertTrue(hasattr(planner_module, "PreparationBudget"))
        from backend.story.preparation_models import PreparationBudget
        entered = asyncio.Event()
        async def sleep(delay):
            entered.set()
            await asyncio.Event().wait()
        task = asyncio.create_task(PreparationBudget(sleep=sleep).wait_retry(1, None))
        await entered.wait()
        task.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await task


class WholeBookPreparationTests(unittest.IsolatedAsyncioTestCase):
    async def test_ready_waits_for_all_persisted_chapters_and_reuses_same_plan(self):
        import importlib.util
        self.assertIsNotNone(importlib.util.find_spec('backend.story.preparation'),
                             'whole-book coordinator is missing')
        import tempfile
        from pathlib import Path
        from backend.story.models import AnalysisKey
        from backend.story.intent_identity import intent_fingerprint
        from backend.story.preparation import WholeBookPreparer
        from backend.story.preparation_models import PreparationProgress, PreparationBudget
        from backend.story.preparation_store import PreparationStore
        story, mapping = make_preparation_story((21, 2))
        client = SyntheticClient()
        planner = make_preparation_planner(client)
        fingerprint = intent_fingerprint(story, mapping, AnalysisKey(story.source_sha256, 'offline', 'v1', 'synthetic-dlc'), planner)
        progress = PreparationProgress('task-1', 'source-1', 1, 0, 'preparing', 2, 0, 23, 0, None, None, None, 'idle', 0, None)
        with tempfile.TemporaryDirectory() as directory:
            store = PreparationStore(Path(directory))
            committed, published, seeds = {}, [], []
            async def read(chapter):
                return store.inspect(fingerprint, story, chapter, planner)
            async def commit(chapter, batches):
                result = store.save(fingerprint, story, chapter, planner, batches)
                committed[chapter.id] = result.saved_units
                return result
            async def publish(item):
                self.assertLessEqual(item.saved_units, sum(committed.values()))
                if published:
                    self.assertGreaterEqual(item.saved_units, published[-1].saved_units)
                    self.assertGreaterEqual(item.completed_chapters, published[-1].completed_chapters)
                published.append(item)
            def seed_factory():
                seeds.append(71)
                return 71
            try:
                worker = WholeBookPreparer(story=story, story_map=mapping, fingerprint=fingerprint, planner=planner,
                    store=store, seed_factory=seed_factory, checkpoint=AsyncMock(), commit=commit, publish=publish, read=read, progress=progress)
                book = await worker.prepare(PreparationBudget())
                self.assertEqual([len(r['scenes']) for r in client.requests], [20, 1, 2])
                self.assertNotIn('preceding_scene', client.requests[-1])
                self.assertEqual(published[-1].status, 'validating')
                self.assertEqual((published[-1].saved_units, published[-1].completed_chapters), (23, 2))
                self.assertNotIn('ready', [p.status for p in published])
                self.assertEqual(seeds, [71, 71])
                client.complete_json = AsyncMock(side_effect=AssertionError('network forbidden'))
                local = await worker.load_local(existing=book)
                for chapter in mapping.chapters:
                    self.assertIs(local.plans[chapter.id], book.plans[chapter.id])
                self.assertEqual(seeds, [71, 71])
                with self.assertRaises(TypeError):
                    book.plans['other'] = book.plans[mapping.chapters[0].id]
                client.complete_json.assert_not_awaited()
            finally:
                store.close()

    def make_worker(self, counts=(21, 2), client=None):
        import tempfile
        from pathlib import Path
        from backend.story.models import AnalysisKey
        from backend.story.intent_identity import intent_fingerprint
        from backend.story.preparation import WholeBookPreparer
        from backend.story.preparation_models import PreparationProgress
        from backend.story.preparation_store import PreparationStore
        story, mapping = make_preparation_story(counts)
        client = client or SyntheticClient()
        planner = make_preparation_planner(client)
        fingerprint = intent_fingerprint(story, mapping, AnalysisKey(story.source_sha256, 'offline', 'v1', 'synthetic-dlc'), planner)
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = PreparationStore(Path(directory.name))
        self.addCleanup(store.close)
        published, seeds = [], []
        async def read(chapter):
            self.assertIs(chapter, mapping.chapters[chapter.index])
            return store.inspect(fingerprint, story, chapter, planner)
        async def commit(chapter, batches):
            self.assertIs(chapter, mapping.chapters[chapter.index])
            return store.save(fingerprint, story, chapter, planner, batches)
        async def publish(progress):
            published.append(progress)
        def seed_factory():
            seeds.append(71 + len(seeds))
            return seeds[-1]
        progress = PreparationProgress('task-1', 'source-1', 1, 0, 'preparing', len(counts), 0,
                                       sum(counts), 0, None, None, None, 'idle', 0, None)
        worker = WholeBookPreparer(story=story, story_map=mapping, fingerprint=fingerprint, planner=planner,
            store=store, seed_factory=seed_factory, checkpoint=AsyncMock(), commit=commit,
            publish=publish, read=read, progress=progress)
        return worker, client, published, seeds

    async def cache_chapter(self, worker, index, prefix_only=False):
        from backend.story.preparation_models import PreparationBudget
        chapter = worker.story_map.chapters[index]
        async def commit(batches):
            await worker.commit(chapter, batches)
            if prefix_only:
                raise asyncio.CancelledError()
        try:
            await worker.planner.prepare_intents(worker.story, worker.story_map, chapter.id,
                prefix=(), budget=PreparationBudget(), checkpoint=AsyncMock(), commit=commit, report=AsyncMock())
        except asyncio.CancelledError:
            if not prefix_only:
                raise

    async def test_complete_later_chapter_survives_missing_or_corrupt_first(self):
        from backend.story.preparation_models import PreparationBudget
        for corrupt in (False, True):
            with self.subTest(corrupt=corrupt):
                worker, client, published, seeds = self.make_worker((21, 2))
                await self.cache_chapter(worker, 1)
                if corrupt:
                    await self.cache_chapter(worker, 0)
                    name = worker.store._name(worker.fingerprint, worker.story, worker.story_map.chapters[0])
                    path = worker.store._files._directory / name
                    path.write_bytes(b'{bad synthetic cache')
                client.requests.clear()
                book = await worker.prepare(PreparationBudget())
                self.assertEqual([len(r['scenes']) for r in client.requests], [20, 1])
                self.assertEqual(len(book.plans), 2)
                self.assertEqual((published[-1].saved_units, published[-1].completed_chapters), (23, 2))
                self.assertEqual(seeds, [71, 72])

    async def test_committed_half_chapter_resumes_without_repeating_batch(self):
        from backend.story.preparation_models import PreparationBudget
        worker, client, published, _ = self.make_worker((21, 2))
        await self.cache_chapter(worker, 0, prefix_only=True)
        client.requests.clear()
        book = await worker.prepare(PreparationBudget())
        self.assertEqual([len(r['scenes']) for r in client.requests], [1, 2])
        self.assertEqual(client.requests[0]['scenes'][0]['index'], 20)
        self.assertEqual(len(book.plans), 2)
        self.assertEqual(published[0].saved_units, 20)

    async def test_load_missing_chapter_fails_before_seed_resolution_or_network(self):
        from backend.story.preparation_models import PreparationError
        worker, client, published, seeds = self.make_worker((1, 1))
        await self.cache_chapter(worker, 0)
        client.complete_json = AsyncMock(side_effect=AssertionError('network forbidden'))
        with patch.object(worker.planner, 'resolve_intents', side_effect=AssertionError('partial book resolution forbidden')):
            with self.assertRaisesRegex(PreparationError, 'preparation_incomplete'):
                await worker.load_local()
        self.assertEqual((published, seeds), ([], []))
        client.complete_json.assert_not_awaited()

    async def test_safety_failure_stops_next_chapter_and_publishes_failed(self):
        from backend.story.preparation_models import PreparationBudget
        from backend.story.planner import ChapterPlanError
        for fail_index in (0, 1):
            with self.subTest(fail_index=fail_index):
                worker, client, published, _ = self.make_worker((1, 1))
                actual = worker.planner.resolve_intents
                def resolve(story, mapping, chapter_id, intents, **options):
                    if chapter_id == mapping.chapters[fail_index].id:
                        raise ChapterPlanError('synthetic safety rejection')
                    return actual(story, mapping, chapter_id, intents, **options)
                with patch.object(worker.planner, 'resolve_intents', side_effect=resolve):
                    with self.assertRaises(ChapterPlanError):
                        await worker.prepare(PreparationBudget())
                self.assertEqual(len(client.requests), fail_index + 1)
                self.assertEqual(published[-1].status, 'failed')
                self.assertNotIn('ready', [p.status for p in published])
                self.assertNotIn('synthetic safety rejection', str(published[-1]))

    async def test_disk_failure_has_no_saved_progress_or_next_request(self):
        from backend.story.preparation_models import PreparationBudget
        from backend.story.preparation_store import PreparationStorageError
        worker, client, published, seeds = self.make_worker((21, 2))
        with patch.object(worker.store._files, '_write_atomically', side_effect=OSError('synthetic disk failure')):
            with self.assertRaises(PreparationStorageError):
                await worker.prepare(PreparationBudget())
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(published[-1].status, 'failed')
        self.assertEqual(published[-1].error_code, 'preparation_storage_failed')
        self.assertTrue(all(p.saved_units == 0 for p in published))
        self.assertEqual(seeds, [])

    async def test_all_saved_readback_failure_is_failed_not_ready(self):
        from backend.story.preparation_models import PreparationBudget, PreparationError
        from backend.story.preparation_store import PrefixLookup
        worker, _, published, _ = self.make_worker((1, 1))
        actual = worker.read
        async def read(chapter):
            if worker.progress.completed_chapters == 2 and chapter.index == 0:
                return PrefixLookup('missing', (), None)
            return await actual(chapter)
        worker.read = read
        with self.assertRaisesRegex(PreparationError, 'preparation_cache_changed'):
            await worker.prepare(PreparationBudget())
        self.assertEqual((published[-1].status, published[-1].saved_units), ('failed', 2))
        self.assertNotIn('ready', [p.status for p in published])

    async def test_all_saved_final_safety_failure_is_failed_not_ready(self):
        from backend.story.preparation_models import PreparationBudget
        from backend.story.planner import ChapterPlanError
        worker, _, published, _ = self.make_worker((1, 1))
        with patch.object(worker.planner, 'validate_plan', side_effect=ChapterPlanError('synthetic final safety failure')):
            with self.assertRaises(ChapterPlanError):
                await worker.prepare(PreparationBudget())
        self.assertEqual((published[-1].status, published[-1].saved_units), ('failed', 2))
        self.assertNotIn('ready', [p.status for p in published])

    async def test_split_progress_keeps_current_batch_and_monotone_counts(self):
        from backend.story.preparation_models import PreparationBudget
        worker, client, published, _ = self.make_worker((21, 2))
        actual = client.complete_json
        async def limited(system, content, schema, **options):
            if len(json.loads(content)['scenes']) > 10:
                raise StructuredResponseError(code='output_truncated')
            return await actual(system, content, schema, **options)
        client.complete_json = limited
        await worker.prepare(PreparationBudget())
        self.assertTrue(any(p.phase == 'splitting' and p.current_chapter_index == 0 for p in published))
        self.assertEqual([p.saved_units for p in published], sorted(p.saved_units for p in published))
        self.assertEqual([p.completed_chapters for p in published], sorted(p.completed_chapters for p in published))
        saved_ten = next(p for p in published if p.saved_units == 10)
        self.assertEqual((saved_ten.batch_start, saved_ten.batch_end, saved_ten.phase), (0, 10, 'requesting'))
        second = next(p for p in published if p.phase == 'requesting' and p.current_chapter_index == 1)
        self.assertEqual((second.saved_units, second.completed_chapters, second.batch_start, second.batch_end), (21, 1, 0, 2))

    async def test_last_allowed_request_can_finish_but_next_chapter_cannot_request(self):
        from backend.story.preparation_models import PreparationBudget, PreparationError
        worker, client, _, _ = self.make_worker((1,))
        book = await worker.prepare(PreparationBudget(max_requests=1))
        self.assertEqual(len(book.plans), 1)
        self.assertEqual(len(client.requests), 1)
        worker, client, published, _ = self.make_worker((1, 1))
        with self.assertRaisesRegex(PreparationError, 'preparation_budget_exhausted'):
            await worker.prepare(PreparationBudget(max_requests=1))
        self.assertEqual(len(client.requests), 1)
        self.assertEqual(published[-1].status, 'failed')

    async def test_wall_budget_is_checked_between_cached_reads_and_after_commit(self):
        from backend.story.preparation_models import PreparationBudget, PreparationError
        for boundary in ('read', 'commit', 'resolve', 'validate'):
            with self.subTest(boundary=boundary):
                worker, client, published, _ = self.make_worker((1, 1))
                now, reads = [0], []
                actual_read, actual_commit = worker.read, worker.commit
                async def read(chapter):
                    reads.append(chapter.index)
                    result = await actual_read(chapter)
                    if boundary == 'read':
                        now[0] = 3600
                    return result
                async def commit(chapter, batches):
                    result = await actual_commit(chapter, batches)
                    if boundary == 'commit':
                        now[0] = 3600
                    return result
                worker.read, worker.commit = read, commit
                original = getattr(worker.planner, 'resolve_intents' if boundary == 'resolve' else 'validate_plan')
                def expire(*args, **kwargs):
                    result = original(*args, **kwargs)
                    if boundary in ('resolve', 'validate'):
                        now[0] = 3600
                    return result
                with patch.object(worker.planner, 'resolve_intents' if boundary == 'resolve' else 'validate_plan', side_effect=expire):
                    with self.assertRaisesRegex(PreparationError, 'preparation_budget_exhausted'):
                        await worker.prepare(PreparationBudget(clock=lambda: now[0]))
                if boundary == 'read':
                    self.assertEqual(reads, [0])
                    self.assertEqual(client.requests, [])
                self.assertEqual(published[-1].status, 'failed')

    async def test_existing_book_rejects_changed_file_and_wrong_chapter_coverage(self):
        from backend.story.preparation_models import PreparationBudget, PreparationError
        from backend.story.preparation_store import PrefixLookup
        worker, client, _, seeds = self.make_worker((1, 1))
        book = await worker.prepare(PreparationBudget())
        lookups = await worker.inspect_prefixes()
        first, second = worker.story_map.chapters
        first_plan = book.plans[first.id]
        wrong_books = (
            replace(book, plans={first.id: first_plan}),
            replace(book, plans={first.id: first_plan, second.id: first_plan}),
            replace(book, file_hashes={first.id: book.file_hashes[first.id]}),
            replace(book, local_identities={first.id: book.local_identities[first.id]}),
            replace(book, plans={**book.plans, first.id: replace(first_plan, source_hash='other')}),
        )
        for candidate in wrong_books:
            with self.assertRaisesRegex(PreparationError, 'preparation_cache_changed'):
                worker.verify_ready_files(candidate, lookups)
        with self.assertRaisesRegex(PreparationError, 'preparation_cache_changed'):
            worker.verify_ready_files(book, tuple(reversed(lookups)))
        actual = worker.read
        async def changed(chapter):
            result = await actual(chapter)
            return replace(result, file_sha256='0' * 64)
        worker.read = changed
        client.complete_json = AsyncMock(side_effect=AssertionError('network forbidden'))
        with self.assertRaisesRegex(PreparationError, 'preparation_cache_changed'):
            await worker.load_local(existing=book)
        self.assertEqual(seeds, [71, 72])
        client.complete_json.assert_not_awaited()

    async def test_later_cached_keep_starts_from_stop_in_local_load(self):
        client = SyntheticClient()
        actual = client.complete_json
        async def keep_second(*args, **options):
            response = await actual(*args, **options)
            if len(client.requests) == 2:
                response['scenes'][0]['channels']['A'] = {'mode': 'keep'}
            return response
        client.complete_json = keep_second
        worker, _, published, seeds = self.make_worker((1, 1), client=client)
        await self.cache_chapter(worker, 0)
        await self.cache_chapter(worker, 1)
        client.complete_json = AsyncMock(side_effect=AssertionError('network forbidden'))
        book = await worker.load_local()
        second = book.plans[worker.story_map.chapters[1].id]
        directive = second.plot_events[0].channels['A']
        self.assertIs(directive.mode, DirectiveMode.KEEP)
        self.assertIsNone(directive.resolved_strength)
        self.assertEqual((published, seeds), ([], [71, 72]))
        client.complete_json.assert_not_awaited()

    async def test_publish_failure_does_not_install_unaccepted_snapshot(self):
        worker, _, _, _ = self.make_worker((1,))
        initial = worker.progress
        async def reject(progress):
            raise asyncio.CancelledError()
        worker._publish_callback = reject
        with self.assertRaises(asyncio.CancelledError):
            await worker.publish(replace(initial, saved_units=1))
        self.assertIs(worker.progress, initial)

    async def test_local_load_rechecks_safety_after_final_file_readback(self):
        from backend.story.planner import ChapterPlanSafetyError
        worker, client, published, _ = self.make_worker((1,))
        await self.cache_chapter(worker, 0)
        actual_read, actual_validate = worker.read, worker.planner.validate_plan
        reads, reject = [], [False]
        async def read(chapter):
            result = await actual_read(chapter)
            reads.append(chapter.index)
            if len(reads) == 2:
                reject[0] = True
            return result
        def validate(plan):
            if reject[0]:
                raise ChapterPlanSafetyError('synthetic local safety changed')
            actual_validate(plan)
        worker.read = read
        with patch.object(worker.planner, 'validate_plan', side_effect=validate):
            with self.assertRaises(ChapterPlanSafetyError):
                await worker.load_local()
        self.assertEqual(published, [])
        self.assertEqual(len(client.requests), 1)

    async def test_inspection_rejects_lookup_from_another_map_chapter(self):
        from backend.story.preparation_models import PreparationError
        worker, _, published, seeds = self.make_worker((1, 1))
        await self.cache_chapter(worker, 0)
        first_lookup = await worker.read(worker.story_map.chapters[0])
        async def read(chapter):
            return first_lookup
        worker.read = read
        with self.assertRaisesRegex(PreparationError, 'preparation_cache_changed'):
            await worker.inspect_prefixes()
        self.assertEqual((published, seeds), ([], []))

    async def test_same_task_progress_never_regresses_on_changed_prefix(self):
        from backend.story.preparation_models import PreparationBudget, PreparationError
        worker, client, published, _ = self.make_worker((1, 1))
        worker.progress = replace(worker.progress, saved_units=1, completed_chapters=1)
        with self.assertRaisesRegex(PreparationError, 'preparation_cache_changed'):
            await worker.prepare(PreparationBudget())
        self.assertTrue(all(p.saved_units >= 1 and p.completed_chapters >= 1 for p in published))
        self.assertEqual(client.requests, [])

    async def test_confirmed_initial_progress_remains_monotone_while_revalidating_prefix(self):
        from backend.story.preparation_models import PreparationBudget
        worker, client, published, _ = self.make_worker((1, 1))
        await self.cache_chapter(worker, 0)
        client.requests.clear()
        worker.progress = replace(worker.progress, saved_units=1, completed_chapters=1)
        try:
            book = await worker.prepare(PreparationBudget())
        except Exception as error:
            self.fail(f'valid persisted initial progress must be reusable: {type(error).__name__}')
        self.assertEqual(len(book.plans), 2)
        self.assertTrue(all(p.saved_units >= 1 and p.completed_chapters >= 1 for p in published))
        self.assertEqual(len(client.requests), 1)
