import asyncio
import csv
import io
from pathlib import Path
from unittest.mock import AsyncMock
from tests import test_story_endpoints as fixture
from tests.test_pptx_source import make_pptx


class PptxEndpointTests(fixture.StoryEndpointTests):
    async def import_presentation(self, filename='synthetic.pptx'):
        return await self.client.post('/api/story/import', files={'file': (filename, make_pptx().getvalue(), 'application/vnd.openxmlformats-officedocument.presentationml.presentation')}, data={'encoding': 'auto'})

    async def test_pptx_import_map_prepare_previous_next_csv_and_restore(self):
        imported = await self.import_presentation()
        self.assertEqual(imported.status_code, 200, imported.text)
        self.assertEqual(imported.json()['analysis']['status'], 'ready')
        source = imported.json()['source']
        self.assertEqual(source['extension'], '.pptx')
        self.assertEqual(source['snapshot_extension'], '.txt')
        self.assertEqual(source['page_count'], 2)
        source_id = source['source_id']
        self.assertEqual(self.llm.call_count, 0)
        prepare = await self.client.post(f'/api/story/{source_id}/preparation', json={'operation_id': 'pptx-prepare'})
        self.assertEqual(prepare.status_code, 202)
        await asyncio.wait_for(asyncio.shield(self.state.story_preparation_task), 3)
        self.assertEqual(self.state.story_preparation_progress.total_units, 2)
        self.assertEqual(self.state.story_preparation_progress.status, 'ready')
        path = Path(self.state.story_preparation_progress.adjustments_path)
        rows = list(csv.reader(io.StringIO(path.read_text(encoding='utf-8-sig'))))
        self.assertEqual(len(rows), 3)
        rows[1][-2:] = ['3', '0']; rows[2][-2:] = ['5', '0']
        out = io.StringIO(newline=''); csv.writer(out).writerows(rows)
        load = await self.client.post(f'/api/story/{source_id}/adjustments/load', files={'file': ('pages.csv', out.getvalue().encode('utf-8-sig'), 'text/csv')})
        self.assertEqual(load.status_code, 200, load.text)
        self.state.llm.complete_json = AsyncMock(side_effect=AssertionError('no model after prepare'))
        chapter_id = next(iter(self.state.story_prepared_book.plans))
        play = await self.client.post(f'/api/story/{source_id}/chapters/{chapter_id}/play', json={'start_operation_id': 'pptx-start'})
        self.assertEqual(play.status_code, 200, play.text)
        self.assertEqual(play.json()['current_unit_index'], 0)
        previous = await self.client.post('/api/story/previous')
        self.assertEqual(previous.status_code, 409)
        self.assertEqual(previous.json()['code'], 'story_at_first_page')
        next_page = await self.client.post('/api/story/next')
        self.assertEqual(next_page.status_code, 200, next_page.text)
        self.assertEqual(next_page.json()['current_unit_index'], 1)
        previous = await self.client.post('/api/story/previous')
        self.assertEqual(previous.status_code, 200, previous.text)
        self.assertEqual(previous.json()['current_unit_index'], 0)
        reader = (await self.client.get('/api/story/reader')).json()
        self.assertEqual(reader['session']['current_unit_index'], 0)
        self.assertEqual((await self.client.post('/api/story/finish')).status_code, 200)
        again = await self.import_presentation('renamed.pptx')
        self.assertEqual(again.status_code, 200)
        new_id = again.json()['source']['source_id']
        restored = await self.client.post(f'/api/story/{new_id}/chapters/{chapter_id}/play', json={'start_operation_id': 'pptx-restored'})
        self.assertEqual(restored.status_code, 200, restored.text)
        self.assertEqual(self.state.novel_session.plan.plot_events[0].channels['A'].resolved_strength, 3)
        self.assertEqual(self.state.story_preparation_progress.adjusted_units, 2)
        self.state.llm.complete_json.assert_not_awaited()
    async def start_presentation(self):
        imported = await self.import_presentation()
        source_id = imported.json()['source']['source_id']
        await self.client.post(f'/api/story/{source_id}/preparation', json={'operation_id': 'prepare'})
        await self.state.story_preparation_task
        chapter_id = next(iter(self.state.story_prepared_book.plans))
        path = f'/api/story/{source_id}/chapters/{chapter_id}/play'
        self.assertEqual((await self.client.post(path, json={'start_operation_id': 'start'})).status_code, 200)
        self.assertEqual((await self.client.post('/api/story/next')).status_code, 200)
        return path

    async def test_previous_rejects_session_restarted_during_local_read(self):
        from unittest.mock import patch
        path = await self.start_presentation()
        original = self.state._prepared_chapter_local
        entered, release = asyncio.Event(), asyncio.Event()
        first = True
        async def blocked(*args, **kwargs):
            nonlocal first
            plan = await original(*args, **kwargs)
            if first:
                first = False
                entered.set()
                await release.wait()
            return plan
        with patch.object(self.state, '_prepared_chapter_local', blocked):
            previous = asyncio.create_task(self.client.post('/api/story/previous'))
            try:
                await asyncio.wait_for(entered.wait(), 2)
                self.assertEqual((await self.client.post('/api/story/finish')).status_code, 200)
                self.assertEqual((await self.client.post(path, json={'start_operation_id': 'restart'})).status_code, 200)
                new_session = self.state.timeline_session.to_state().session_id
            finally:
                release.set()
            result = await previous
        self.assertEqual(result.status_code, 409)
        self.assertEqual(result.json()['code'], 'story_next_stale')
        self.assertEqual(self.state.timeline_session.to_state().session_id, new_session)
        self.assertEqual(self.state.novel_session.to_state().cursor, 0)

    async def test_previous_resume_failure_and_cancellation_remain_cleared(self):
        from unittest.mock import patch
        await self.start_presentation()
        timeline = self.state.novel_session.session_controller
        with patch.object(timeline, 'resume_planned', AsyncMock(side_effect=RuntimeError('synthetic'))):
            result = await self.client.post('/api/story/previous')
        self.assertGreaterEqual(result.status_code, 400)
        self.assertEqual(self.state.novel_session.to_state().status.value, 'paused')
        self.assertEqual(self.state.safety.current, {'A': 0, 'B': 0})
        self.assertEqual((await self.client.post('/api/story/resume', json={'from': 'current'})).status_code, 200)
        entered = asyncio.Event()
        async def blocked(cursor):
            entered.set()
            await asyncio.Event().wait()
        with patch.object(timeline, 'resume_planned', blocked):
            flight = asyncio.create_task(self.client.post('/api/story/previous'))
            await asyncio.wait_for(entered.wait(), 2)
            flight.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await flight
        self.assertEqual(self.state.novel_session.to_state().status.value, 'paused')
        self.assertEqual(self.state.safety.current, {'A': 0, 'B': 0})
    async def test_large_pptx_uses_seekable_spool_not_upload_read_or_general_limit(self):
        from unittest.mock import patch
        from starlette.datastructures import UploadFile
        import os
        payload = make_pptx(extra={'ppt/media/image.bin': os.urandom(2 * 1024 * 1024)}).getvalue()
        self.assertGreater(len(payload), self.state.story_source_max_bytes)
        with patch.object(UploadFile, 'read', AsyncMock(side_effect=AssertionError('PPTX must not read the full upload'))):
            imported = await self.client.post('/api/story/import', files={'file': ('large.pptx', payload, 'application/octet-stream')}, data={'encoding': 'auto'})
        self.assertEqual(imported.status_code, 200, imported.text)
        record = self.state.story_sources[imported.json()['source']['source_id']]
        self.assertLess(len(record.story.original_bytes), 100)
        self.assertEqual(record.storage_path.suffix, '.txt')
        self.assertEqual(record.storage_path.read_bytes(), record.story.text.encode('utf-8'))
        rejected = await self.client.post('/api/story/import', files={'file': ('large.txt', b'x' * (self.state.story_source_max_bytes + 1), 'text/plain')}, data={'encoding': 'utf-8'})
        self.assertEqual(rejected.status_code, 400)
    async def test_previous_pause_failure_does_not_resume_or_change_page(self):
        from unittest.mock import patch
        await self.start_presentation()
        timeline = self.state.novel_session.session_controller
        original = timeline.pause
        async def pause_then_fail():
            await original()
            raise RuntimeError('synthetic pause completion failure')
        with patch.object(timeline, 'pause', pause_then_fail), patch.object(timeline, 'resume_planned', AsyncMock()) as resume:
            result = await self.client.post('/api/story/previous')
        self.assertGreaterEqual(result.status_code, 400)
        resume.assert_not_awaited()
        self.assertEqual(self.state.novel_session.to_state().cursor, 1)
        self.assertEqual(self.state.novel_session.to_state().status.value, 'paused')
        self.assertEqual(self.state.safety.current, {'A': 0, 'B': 0})
    async def test_previous_actual_dispatch_failure_rolls_back_page_and_text_together(self):
        from unittest.mock import patch
        self.state.llm = fixture.ManualTransitionClient()
        await self.start_presentation()
        timeline = self.state.novel_session.session_controller
        original_install = timeline._install_runner
        before = self.state.novel_session.to_state()
        def failing_install(channel):
            runner = original_install(channel)
            runner.submit = AsyncMock(side_effect=RuntimeError('synthetic submit failure'))
            return runner
        with patch.object(timeline, '_install_runner', failing_install):
            result = await self.client.post('/api/story/previous')
        self.assertGreaterEqual(result.status_code, 400)
        after = self.state.novel_session.to_state()
        self.assertEqual(after.status.value, 'paused')
        self.assertEqual(after.cursor, before.cursor)
        self.assertEqual(after.current_scene_id, before.current_scene_id)
        self.assertEqual(after.reader_start_offset, before.reader_start_offset)
        self.assertEqual(self.state.safety.current, {'A': 0, 'B': 0})
