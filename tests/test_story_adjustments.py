import csv
import io
import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from backend.story.adjustments import encode_adjustments, apply_adjustments, ensure_adjustments_file, save_adjustments, restore_adjustments, AdjustmentError
from backend.story.preparation_models import PreparedBook, SceneIntent, ChannelIntent
from backend.story.preparation_store import PreparationStore
from backend.timeline.models import DirectiveMode
from tests.preparation_helpers import make_preparation_story, make_preparation_planner, SyntheticClient


class AdjustmentTests(unittest.TestCase):
    def setUp(self):
        self.story, self.mapping = make_preparation_story((3, 2))
        self.planner = make_preparation_planner(SyntheticClient())
        plans = {}
        for chapter in self.mapping.chapters:
            intents = tuple(SceneIntent(s.id, {'A': ChannelIntent(DirectiveMode.SET, 20),
                'B': ChannelIntent(DirectiveMode.STOP)}, 'attacked') for s in chapter.scenes)
            plans[chapter.id] = self.planner.resolve_intents(self.story, self.mapping, chapter.id, intents, speed='standard', seed=42)
        self.book = PreparedBook('f' * 64, plans, {}, {})

    def edited(self, mutate):
        rows = list(csv.reader(io.StringIO(encode_adjustments(self.story, self.mapping, self.book).decode('utf-8-sig'))))
        mutate(rows)
        out = io.StringIO(newline='')
        csv.writer(out).writerows(rows)
        return out.getvalue().encode('utf-8-sig')

    def test_roundtrip_and_exact_manual_values_stop_and_waveforms(self):
        data = self.edited(lambda rows: [r.__setitem__(slice(-2, None), ['3', '0']) for r in rows[1:]])
        result = apply_adjustments(data, self.story, self.mapping, self.book, self.planner)
        for cid, plan in result.plans.items():
            for original, event in zip(self.book.plans[cid].plot_events, plan.plot_events):
                self.assertEqual(event.channels['A'].resolved_strength, 3)
                self.assertEqual(event.channels['A'].pattern, original.channels['A'].pattern)
                self.assertEqual(event.channels['B'].mode, DirectiveMode.STOP)
            self.assertEqual(plan.timeline_request.plot_events, plan.plot_events)
        self.assertNotEqual(result.plans, self.book.plans)

    def test_enable_previously_stopped_channel(self):
        data = self.edited(lambda rows: rows[1].__setitem__(-1, '4'))
        result = apply_adjustments(data, self.story, self.mapping, self.book, self.planner)
        event = next(iter(result.plans.values())).plot_events[0]
        self.assertEqual(event.channels['B'].resolved_strength, 4)
        self.assertEqual(event.channels['B'].pattern, 'wave-a')

    def test_reject_whole_file_for_bad_rows(self):
        mutations = [lambda r: r.pop(), lambda r: r.append(r[1]),
            lambda r: r[1].__setitem__(0, 'wrong-book'),
            lambda r: r[1].__setitem__(1, 'wrong-scene')]
        for value in ['-1', '201', '1.5', '=10', '', 'NaN', '1e1']:
            mutations.append(lambda r, v=value: r[-1].__setitem__(-1, v))
        for mutate in mutations:
            with self.subTest(mutate=mutate), self.assertRaises(AdjustmentError):
                apply_adjustments(self.edited(mutate), self.story, self.mapping, self.book, self.planner)
        self.assertTrue(all(e.channels['A'].resolved_strength >= 20 for p in self.book.plans.values() for e in p.plot_events))

    def test_excel_bom_preview_is_text_and_rows_can_be_sorted(self):
        story = replace(self.story, text='=+@-中')
        data = encode_adjustments(story, self.mapping, self.book)
        self.assertTrue(data.startswith(b'\xef\xbb\xbf'))
        rows = list(csv.reader(io.StringIO(data.decode('utf-8-sig'))))
        self.assertTrue(all(row[2].startswith("'") for row in rows[1:]))
        result = apply_adjustments(self.edited(lambda r: r.__setitem__(slice(1, None), r[:0:-1])), self.story, self.mapping, self.book, self.planner)
        self.assertEqual(set(result.plans), set(self.book.plans))

    def test_local_file_does_not_overwrite_excel_edits_and_is_bounded(self):
        with tempfile.TemporaryDirectory() as directory:
            store = PreparationStore(Path(directory))
            try:
                path = ensure_adjustments_file(store, self.story, self.mapping, self.book)
                edited = self.edited(lambda r: r[1].__setitem__(-1, '4'))
                Path(path).write_bytes(edited)
                self.assertEqual(ensure_adjustments_file(store, self.story, self.mapping, self.book), path)
                self.assertEqual(Path(path).read_bytes(), edited)
            finally:
                store.close()

    def test_persisted_manual_values_survive_filename_planner_and_seed_changes(self):
        with tempfile.TemporaryDirectory() as directory:
            store = PreparationStore(Path(directory))
            try:
                changed = apply_adjustments(self.edited(lambda r: [x.__setitem__(-2, '2') for x in r[1:]]), self.story, self.mapping, self.book, self.planner)
                save_adjustments(store, self.story, self.mapping, changed)
                renamed = replace(self.story, filename='renamed.txt')
                new_book = replace(self.book, fingerprint='a' * 64)
                restored = restore_adjustments(store, renamed, self.mapping, new_book, self.planner)
                self.assertEqual(restored.adjusted_units, 5)
                self.assertTrue(all(e.channels['A'].resolved_strength == 2 for p in restored.plans.values() for e in p.plot_events))
                chapter = self.mapping.chapters[0]
                changed_map = replace(self.mapping, chapters=(replace(chapter, scenes=(replace(chapter.scenes[0], end_offset=chapter.end_offset),)), *self.mapping.chapters[1:]))
                with self.assertRaisesRegex(AdjustmentError, 'adjustments_identity_changed'):
                    restore_adjustments(store, self.story, changed_map, new_book, self.planner)
            finally:
                store.close()

    def test_interrupted_export_leaves_no_partial_csv_and_can_retry(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            store = PreparationStore(Path(directory))
            try:
                with patch('backend.story.analysis_store.os.fsync', side_effect=OSError('synthetic failure')):
                    with self.assertRaises(AdjustmentError):
                        ensure_adjustments_file(store, self.story, self.mapping, self.book)
                self.assertEqual(list(Path(directory).glob('*.csv')), [])
                path = ensure_adjustments_file(store, self.story, self.mapping, self.book)
                self.assertEqual(Path(path).read_bytes(), encode_adjustments(self.story, self.mapping, self.book))
            finally:
                store.close()

    def test_manual_values_still_obey_runtime_safety(self):
        from backend.story.planner import ChapterPlanSafetyError
        from unittest.mock import patch
        data = self.edited(lambda r: [x.__setitem__(-2, '200') for x in r[1:]])
        safety = self.planner._safety
        result = apply_adjustments(data, self.story, self.mapping, self.book, self.planner)
        self.assertEqual(next(iter(result.plans.values())).plot_events[0].channels['A'].resolved_strength, 200)
        ok, _, command = safety.validate({'op':'hold_strength', 'channel':'A', 'value':200})
        self.assertTrue(ok)
        self.assertLessEqual(command['value'], 40)
        safety.max_step = 5
        ok, _, command = safety.validate({'op':'hold_strength', 'channel':'A', 'value':200})
        self.assertTrue(ok)
        self.assertLessEqual(command['value'], 5)
        safety.overheat['A'] = True
        ok, _, command = safety.validate({'op':'hold_strength', 'channel':'A', 'value':200})
        self.assertTrue(ok)
        self.assertLessEqual(command['value'], safety.overheat_reduce_to)
        safety.enabled['A'] = False
        with self.assertRaises(ChapterPlanSafetyError):
            apply_adjustments(data, self.story, self.mapping, self.book, self.planner)
        stopped = self.edited(lambda r: [x.__setitem__(-2, '0') for x in r[1:]])
        apply_adjustments(stopped, self.story, self.mapping, self.book, self.planner)

    def test_saved_record_survives_precommit_failure_and_postcommit_flush_error(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            store = PreparationStore(Path(directory))
            try:
                def candidate(value):
                    return apply_adjustments(self.edited(lambda r: [x.__setitem__(-2, str(value)) for x in r[1:]]), self.story, self.mapping, self.book, self.planner)
                save_adjustments(store, self.story, self.mapping, candidate(2))
                with patch('backend.story.analysis_store.os.fsync', side_effect=OSError('before commit')):
                    with self.assertRaises(AdjustmentError):
                        save_adjustments(store, self.story, self.mapping, candidate(3))
                restored = restore_adjustments(store, self.story, self.mapping, self.book, self.planner)
                self.assertEqual(next(iter(restored.plans.values())).plot_events[0].channels['A'].resolved_strength, 2)
                with patch.object(store._files, '_fsync_directory', side_effect=OSError('after commit')):
                    save_adjustments(store, self.story, self.mapping, candidate(3))
                restored = restore_adjustments(store, self.story, self.mapping, self.book, self.planner)
                self.assertEqual(next(iter(restored.plans.values())).plot_events[0].channels['A'].resolved_strength, 3)
            finally:
                store.close()

    def test_concurrent_file_creation_during_export_preserves_user_file(self):
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as directory:
            store = PreparationStore(Path(directory))
            try:
                original = store._files._install_relative
                def install(descriptor, temporary_name, target_name):
                    (Path(directory) / target_name).write_bytes(b'concurrent user edits')
                    return original(descriptor, temporary_name, target_name)
                with patch.object(store._files, '_install_relative', side_effect=install):
                    path = ensure_adjustments_file(store, self.story, self.mapping, self.book)
                self.assertEqual(Path(path).read_bytes(), b'concurrent user edits')
                self.assertEqual(list(Path(directory).glob('*.tmp')), [])
            finally:
                store.close()

    def test_multiwave_fallback_is_repeatable_varied_and_preserves_existing_patterns(self):
        import random
        from copy import deepcopy
        self.planner._waveforms = ('wave-a', 'wave-b', 'wave-c', 'wave-d')
        for name in self.planner._waveforms:
            self.planner._safety.presets[name] = deepcopy(self.planner._safety.presets['wave-a'])
        data = self.edited(lambda rows: [row.__setitem__(-1, '4') for row in rows[1:]])
        before = random.getstate()
        first = apply_adjustments(data, self.story, self.mapping, self.book, self.planner)
        again = apply_adjustments(data, self.story, self.mapping, first, self.planner)
        self.assertEqual(first.plans, again.plans)
        self.assertEqual(random.getstate(), before)
        selected = []
        for cid, plan in first.plans.items():
            for original, event in zip(self.book.plans[cid].plot_events, plan.plot_events):
                self.assertEqual(event.channels['A'].pattern, original.channels['A'].pattern)
                self.assertEqual(event.channels['B'].resolved_strength, 4)
                selected.append(event.channels['B'].pattern)
        self.assertGreater(len(set(selected)), 1)
        with tempfile.TemporaryDirectory() as directory:
            store = PreparationStore(Path(directory))
            try:
                save_adjustments(store, self.story, self.mapping, first)
                restored = restore_adjustments(store, self.story, self.mapping, self.book, self.planner)
                self.assertEqual(restored.plans, first.plans)
            finally:
                store.close()

    def test_fallback_varies_independently_by_seed_scene_and_channel(self):
        self.planner._waveforms = ('wave-a', 'wave-b', 'wave-c', 'wave-d')
        choose = self.planner.default_adjustment_pattern
        self.assertGreater(len({choose(seed=i, scene_id='scene-1', channel='A') for i in range(32)}), 1)
        self.assertGreater(len({choose(seed=42, scene_id=f'scene-{i}', channel='A') for i in range(32)}), 1)
        self.assertTrue(any(choose(seed=42, scene_id=f'scene-{i}', channel='A') !=
                            choose(seed=42, scene_id=f'scene-{i}', channel='B') for i in range(32)))

    def test_zero_targets_do_not_request_fallback(self):
        from unittest.mock import patch
        data = self.edited(lambda rows: [row.__setitem__(slice(-2, None), ['0', '0']) for row in rows[1:]])
        with patch.object(self.planner, 'default_adjustment_pattern', side_effect=AssertionError('zero needs no waveform')):
            apply_adjustments(data, self.story, self.mapping, self.book, self.planner)
