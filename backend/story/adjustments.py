"""Local numeric edits to an already resolved book; never calls the model."""
import csv
from dataclasses import replace
import io
import json
import re

from backend.timeline.models import ChannelDirective, DirectiveMode
from .analysis_store import _cache_key_lock, _read_bounded, _CacheValidationError
from .preparation_models import PreparationError
from .intent_identity import canonical_sha256

HEADER = ('book_id', 'paragraph_id', 'preview', 'A_target', 'B_target')
MAX_BYTES = 16 * 1024 * 1024


class AdjustmentError(PreparationError):
    def __init__(self, code='adjustments_invalid'):
        super().__init__(code)


def book_identity(story, story_map):
    return canonical_sha256({'source_hash': story.source_sha256,
        'paragraphs': [(c.id, s.id, s.start_offset, s.end_offset)
                       for c in story_map.chapters for s in c.scenes]})


def _rows(story, story_map, book):
    for chapter in story_map.chapters:
        current = {'A': (None, 0), 'B': (None, 0)}
        plan = (book.original_plans or book.plans)[chapter.id]
        if tuple(e.scene_id for e in plan.plot_events) != tuple(s.id for s in chapter.scenes):
            raise AdjustmentError()
        for scene, event in zip(chapter.scenes, plan.plot_events):
            for ch in ('A', 'B'):
                directive = event.channels[ch]
                if directive.mode is DirectiveMode.SET:
                    current[ch] = (directive.pattern, directive.resolved_strength)
                elif directive.mode is DirectiveMode.STOP:
                    current[ch] = (current[ch][0], 0)
            # Always prefix, including whitespace/control-led formulas. Preview is informational.
            preview = "'" + ' '.join(story.text[scene.start_offset:scene.end_offset].split())[:120]
            yield chapter.id, event, preview, dict(current)


def encode_adjustments(story, story_map, book):
    output = io.StringIO(newline='')
    writer = csv.writer(output)
    writer.writerow(HEADER)
    identity = book_identity(story, story_map)
    for _, event, preview, current in _rows(story, story_map, book):
        writer.writerow((identity, event.scene_id, preview, current['A'][1], current['B'][1]))
    payload = output.getvalue().encode('utf-8-sig')
    if len(payload) > MAX_BYTES:
        raise AdjustmentError('adjustments_too_large')
    return payload


def apply_adjustments(payload, story, story_map, book, planner):
    if len(payload) > MAX_BYTES:
        raise AdjustmentError('adjustments_too_large')
    expected = {event.scene_id for plan in book.plans.values() for event in plan.plot_events}
    values = {}
    identity = book_identity(story, story_map)
    try:
        reader = csv.reader(io.StringIO(payload.decode('utf-8-sig'), newline=''), strict=True)
        if tuple(next(reader)) != HEADER:
            raise ValueError()
        for row in reader:
            if len(row) == len(HEADER) and row[0] != identity:
                raise AdjustmentError('adjustments_identity_changed')
            if (len(row) != len(HEADER) or row[1] not in expected or row[1] in values):
                raise ValueError()
            strengths = row[-2:]
            if any(re.fullmatch(r'[0-9]{1,3}', v) is None or int(v) > 200 for v in strengths):
                raise ValueError()
            values[row[1]] = dict(zip(('A', 'B'), map(int, strengths)))
        if set(values) != expected:
            raise ValueError()
    except (UnicodeError, ValueError, csv.Error, StopIteration):
        raise AdjustmentError() from None

    return _apply_values(values, story, story_map, book, planner)


def _apply_values(values, story, story_map, book, planner):
    plans = {}
    events = {cid: [] for cid in book.plans}
    for cid, original, _, current in _rows(story, story_map, book):
        channels = {}
        for ch in ('A', 'B'):
            strength = values[original.scene_id][ch]
            if strength:
                pattern = current[ch][0] or planner.default_adjustment_pattern(
                    seed=book.plans[cid].seed, scene_id=original.scene_id, channel=ch)
                channels[ch] = ChannelDirective(ch, DirectiveMode.SET, pattern, strength, strength)
            else:
                channels[ch] = ChannelDirective(ch, DirectiveMode.STOP)
        events[cid].append(replace(original, channels=channels))
    for cid, plan in book.plans.items():
        resolved = tuple(events[cid])
        candidate = replace(plan, plot_events=resolved,
                            timeline_request=replace(plan.timeline_request, plot_events=resolved))
        planner.validate_plan(candidate)
        plans[cid] = candidate
    return replace(book, plans=plans, original_plans=book.original_plans or book.plans, adjusted_units=len(values))


def _name(story, story_map):
    return 'adjustments-' + book_identity(story, story_map) + '.csv'


def adjustment_path(store, story, story_map):
    return str(store._files._directory / _name(story, story_map))


def _read(files, name):
    files._verify_root()
    with files._open_existing(name) as handle:
        details = files._verify_opened_child(handle, name)
        if details.st_nlink != 1:
            raise AdjustmentError('adjustments_storage_failed')
        try:
            payload = _read_bounded(handle, MAX_BYTES)
        except _CacheValidationError:
            raise AdjustmentError('adjustments_too_large') from None
        files._verify_root()
        after = files._verify_opened_child(handle, name, (details.st_dev, details.st_ino))
        if (after.st_size, after.st_mtime_ns) != (details.st_size, details.st_mtime_ns):
            raise AdjustmentError()
        return payload


def ensure_adjustments_file(store, story, story_map, book):
    files, name = store._files, _name(story, story_map)
    try:
        with _cache_key_lock(files._require_root().identity, name):
            files._verify_root()
            try:
                # Never read or overwrite existing user edits during prepare/play.
                with files._open_existing(name) as handle:
                    files._verify_opened_child(handle, name)
                return adjustment_path(store, story, story_map)
            except FileNotFoundError:
                pass
            payload = encode_adjustments(story, story_map, book)
            try:
                files._write_atomically(name, payload, maximum_size=MAX_BYTES, create_only=True)
            except FileExistsError:
                # A concurrent editor/exporter won; never replace its file.
                files._verify_root()
                with files._open_existing(name) as handle:
                    files._verify_opened_child(handle, name)
            return adjustment_path(store, story, story_map)
    except OSError:
        raise AdjustmentError('adjustments_storage_failed') from None


def _saved_name(story):
    if re.fullmatch(r'[0-9a-f]{64}', story.source_sha256) is None:
        raise AdjustmentError()
    return 'adjustments-loaded-' + story.source_sha256 + '.json'


def save_adjustments(store, story, story_map, candidate):
    """Persist only validated numeric values, never external paths or preview text."""
    files, name = store._files, _saved_name(story)
    document = {'schema_version': 1, 'book_id': book_identity(story, story_map),
        'values': {e.scene_id: {ch: (e.channels[ch].resolved_strength
            if e.channels[ch].mode is DirectiveMode.SET else 0) for ch in ('A', 'B')}
            for p in candidate.plans.values() for e in p.plot_events}}
    try:
        with _cache_key_lock(files._require_root().identity, name):
            files._verify_root()
            try:
                with files._open_existing(name) as handle:
                    if files._verify_opened_child(handle, name).st_nlink != 1:
                        raise AdjustmentError('adjustments_storage_failed')
            except FileNotFoundError:
                pass
            files._write_atomically(name, document, maximum_size=MAX_BYTES, commit_on_replace=True)
    except OSError:
        raise AdjustmentError('adjustments_storage_failed') from None


def restore_adjustments(store, story, story_map, book, planner):
    files, name = store._files, _saved_name(story)
    try:
        with _cache_key_lock(files._require_root().identity, name):
            try:
                payload = _read(files, name)
            except FileNotFoundError:
                return book
        document = json.loads(payload.decode('utf-8'))
        if (not isinstance(document, dict) or set(document) != {'schema_version', 'book_id', 'values'}
                or type(document['schema_version']) is not int or document['schema_version'] != 1):
            raise ValueError()
        if document['book_id'] != book_identity(story, story_map):
            raise AdjustmentError('adjustments_identity_changed')
        values = document['values']
        expected = {e.scene_id for p in book.plans.values() for e in p.plot_events}
        if not isinstance(values, dict) or set(values) != expected:
            raise ValueError()
        for channels in values.values():
            if (not isinstance(channels, dict) or set(channels) != {'A', 'B'}
                    or any(type(v) is not int or not 0 <= v <= 200 for v in channels.values())):
                raise ValueError()
        return _apply_values(values, story, story_map, book, planner)
    except (ValueError, UnicodeError):
        raise AdjustmentError() from None
    except OSError:
        raise AdjustmentError('adjustments_storage_failed') from None
