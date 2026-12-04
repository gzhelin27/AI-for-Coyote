import csv
import io
from pathlib import Path
from unittest.mock import AsyncMock
from tests.test_story_endpoints import StoryEndpointTests


class AdjustmentEndpointTests(StoryEndpointTests):
    from tests.test_story_preparation_endpoints import PreparationEndpointTests
    _ready_source = PreparationEndpointTests._ready_source

    async def test_csv_export_load_and_local_start_without_model(self):
        source_id, mapping = await self._ready_source(two_chapters=True)
        public = (await self.client.get('/api/state')).json()['story']['preparation']
        path = Path(public['adjustments_path'])
        self.assertTrue(path.is_relative_to(self.root))
        rows = list(csv.reader(io.StringIO(path.read_text(encoding='utf-8-sig'))))
        for row in rows[1:]:
            row[-2:] = ['3', '0']
        with path.open('w', encoding='utf-8-sig', newline='') as handle:
            csv.writer(handle).writerows(rows)
        self.state.llm.complete_json = AsyncMock(side_effect=AssertionError('model forbidden'))
        before = self.state.story_prepared_book
        response = await self.client.post(f'/api/story/{source_id}/adjustments/load', files={'file': ('edited.csv', path.read_bytes(), 'text/csv')})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIsNot(self.state.story_prepared_book, before)
        for plan in self.state.story_prepared_book.plans.values():
            self.assertTrue(all(e.channels['A'].resolved_strength == 3 for e in plan.plot_events))
        started = await self.client.post(f'/api/story/{source_id}/chapters/{mapping.chapters[0].id}/play', json={'start_operation_id':'csv-start'})
        self.assertEqual(started.status_code, 200, started.text)
        self.assertEqual(self.state.novel_session.plan.plot_events[0].channels['A'].resolved_strength, 3)
        busy = await self.client.post(f'/api/story/{source_id}/adjustments/load', files={'file': ('edited.csv', path.read_bytes(), 'text/csv')})
        self.assertEqual(busy.status_code, 409)
        self.state.llm.complete_json.assert_not_awaited()

    async def test_invalid_csv_preserves_entire_ready_book(self):
        source_id, _ = await self._ready_source()
        progress = self.state.story_preparation_progress
        path = Path(progress.adjustments_path)
        book = self.state.story_prepared_book
        path.write_bytes(b'bad csv')
        response = await self.client.post(f'/api/story/{source_id}/adjustments/load', files={'file': ('edited.csv', path.read_bytes(), 'text/csv')})
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json()['code'], 'adjustments_invalid')
        self.assertIs(self.state.story_prepared_book, book)
        self.assertEqual(self.state.story_preparation_progress, progress)

    async def test_loaded_values_restore_on_renamed_reimport_and_ignore_external_edits(self):
        source_id, mapping = await self._ready_source()
        path = Path(self.state.story_preparation_progress.adjustments_path)
        rows = list(csv.reader(io.StringIO(path.read_text(encoding='utf-8-sig'))))
        for row in rows[1:]:
            row[-2:] = ['2', '0']
        output = io.StringIO(newline='')
        csv.writer(output).writerows(rows)
        response = await self.client.post(f'/api/story/{source_id}/adjustments/load', files={'file': ('edited.csv', output.getvalue().encode('utf-8-sig'), 'text/csv')})
        self.assertEqual(response.status_code, 200, response.text)
        path.write_bytes(b'external file was edited later')
        self.state.llm.complete_json = AsyncMock(side_effect=AssertionError('model forbidden'))
        imported = await self._import('renamed.txt', b'abcdefgh', 'utf-8')
        self.assertEqual(imported.status_code, 200, imported.text)
        new_id = imported.json()['source']['source_id']
        played = await self.client.post(f'/api/story/{new_id}/chapters/{mapping.chapters[0].id}/play', json={'start_operation_id':'restore'})
        self.assertEqual(played.status_code, 200, played.text)
        self.assertEqual(self.state.novel_session.plan.plot_events[0].channels['A'].resolved_strength, 2)
        self.assertGreater(self.state.story_preparation_progress.adjusted_units, 0)
        self.state.llm.complete_json.assert_not_awaited()
    async def test_restore_error_blocks_start_but_current_csv_can_repair(self):
        source_id, mapping = await self._ready_source()
        path = Path(self.state.story_preparation_progress.adjustments_path)
        payload = path.read_bytes()
        loaded = await self.client.post(f'/api/story/{source_id}/adjustments/load', files={'file': ('edits.csv', payload, 'text/csv')})
        self.assertEqual(loaded.status_code, 200)
        saved = next((self.root / 'analysis' / 'preparation').glob('adjustments-loaded-*.json'))
        saved.write_bytes(b'{}')
        imported = await self._import('renamed.txt', b'abcdefgh', 'utf-8')
        self.assertEqual(imported.status_code, 200, imported.text)
        new_id = imported.json()['source']['source_id']
        play_path = f'/api/story/{new_id}/chapters/{mapping.chapters[0].id}/play'
        blocked = await self.client.post(play_path, json={'start_operation_id':'blocked'})
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()['code'], 'adjustments_invalid')
        self.assertEqual(self.state.story_preparation_progress.status, 'ready')
        self.assertEqual(self.state.story_preparation_progress.adjustments_error, 'adjustments_invalid')
        repaired = await self.client.post(f'/api/story/{new_id}/adjustments/load', files={'file': ('current.csv', payload, 'text/csv')})
        self.assertEqual(repaired.status_code, 200, repaired.text)
        self.assertIsNone(self.state.story_preparation_progress.adjustments_error)
        self.assertEqual((await self.client.post(play_path, json={'start_operation_id':'repaired'})).status_code, 200)

    async def test_source_change_during_csv_validation_cannot_commit(self):
        import asyncio
        import threading
        from unittest.mock import patch
        import backend.main as main
        source_id, _ = await self._ready_source()
        payload = Path(self.state.story_preparation_progress.adjustments_path).read_bytes()
        entered, release = threading.Event(), threading.Event()
        original = main.apply_adjustments
        def blocked(*args):
            entered.set()
            if not release.wait(3):
                raise AssertionError('test timeout')
            return original(*args)
        with patch.object(main, 'apply_adjustments', blocked):
            loading = asyncio.create_task(self.client.post(f'/api/story/{source_id}/adjustments/load', files={'file': ('edit.csv', payload, 'text/csv')}))
            try:
                self.assertTrue(await asyncio.to_thread(entered.wait, 2))
                # Simulate an identity change while the candidate is being constructed.
                async with self.state.timeline_transition_lock:
                    self.state.story_source_generation += 1
            finally:
                release.set()
            result = await loading
        self.assertEqual(result.status_code, 409)
        self.assertEqual(list((self.root / 'analysis' / 'preparation').glob('adjustments-loaded-*.json')), [])
        self.assertEqual(self.state.story_prepared_book.adjusted_units, 0)

    async def test_failed_save_preserves_live_and_persisted_values(self):
        from unittest.mock import patch
        from backend.story.adjustments import AdjustmentError
        source_id, _ = await self._ready_source()
        payload = Path(self.state.story_preparation_progress.adjustments_path).read_bytes()
        endpoint = f'/api/story/{source_id}/adjustments/load'
        self.assertEqual((await self.client.post(endpoint, files={'file': ('edit.csv', payload, 'text/csv')})).status_code, 200)
        book, progress = self.state.story_prepared_book, self.state.story_preparation_progress
        path = next((self.root / 'analysis' / 'preparation').glob('adjustments-loaded-*.json'))
        persisted = path.read_bytes()
        with patch('backend.main.save_adjustments', side_effect=AdjustmentError('adjustments_storage_failed')):
            failed = await self.client.post(endpoint, files={'file': ('edit.csv', payload, 'text/csv')})
        self.assertEqual(failed.status_code, 409)
        self.assertIs(self.state.story_prepared_book, book)
        self.assertEqual(self.state.story_preparation_progress, progress)
        self.assertEqual(path.read_bytes(), persisted)
