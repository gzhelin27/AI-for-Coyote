"""Bounded, fail-closed storage for contiguous validated chapter intents."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
from typing import Literal

from .analysis_store import AnalysisStore, _cache_key_lock, _read_bounded, _CacheValidationError
from .intent_identity import PREPARATION_SCHEMA_VERSION, canonical_sha256
from .models import ImportedStory, StoryChapter, StoryScene
from .planner import ChapterPlanner, ChapterPlanError
from .preparation_models import PreparedBatch, SceneIntent
from backend.llm import StructuredResponseError

_MAX_PREPARATION_BYTES = 4 * 1024 * 1024


class PreparationStorageError(OSError):
    public_code = "preparation_storage_failed"

    def __init__(self):
        super().__init__(self.public_code)


@dataclass(frozen=True, slots=True)
class PrefixLookup:
    status: Literal["missing", "invalid", "partial", "complete"]
    batches: tuple[PreparedBatch, ...]
    file_sha256: str | None

    @property
    def intents(self) -> tuple[SceneIntent, ...]:
        return tuple(intent for batch in self.batches for intent in batch.intents)

    @property
    def saved_units(self) -> int:
        return sum(len(batch.intents) for batch in self.batches)


class _PreparationFiles(AnalysisStore):
    """Private handle/atomic primitives; no analysis codec is used."""


def _exact(value: object, keys: set[str]) -> dict:
    if not isinstance(value, dict) or set(value) != keys:
        raise ValueError("invalid preparation fields")
    return value


def _unique(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate preparation field")
        result[key] = value
    return result


def _reject_constant(value):
    raise ValueError("non-finite preparation value")


class PreparationStore:
    def __init__(self, directory: Path):
        self._files = _PreparationFiles(directory)

    def close(self) -> None:
        self._files.close()

    @staticmethod
    def _name(fingerprint: str, story: ImportedStory, chapter: StoryChapter) -> str:
        if not isinstance(fingerprint, str) or re.fullmatch(r"[0-9a-f]{64}", fingerprint) is None:
            raise ValueError("invalid preparation fingerprint")
        if not isinstance(story, ImportedStory) or not isinstance(chapter, StoryChapter):
            raise ValueError("invalid preparation chapter")
        # Whole-map membership is supplied by the caller holding the fingerprint's map.
        # This interface independently validates the selected chapter's source partition.
        if (chapter.id != StoryChapter.stable_id(story.source_sha256, chapter.index)
                or not 0 <= chapter.start_offset < chapter.end_offset <= len(story.text)):
            raise ValueError("invalid preparation chapter source")
        position = chapter.start_offset
        for index, scene in enumerate(chapter.scenes):
            if (scene.index != index
                    or scene.id != StoryScene.stable_id(story.source_sha256, chapter.index, index)
                    or scene.start_offset != position or scene.end_offset > chapter.end_offset):
                raise ValueError("invalid preparation chapter partition")
            position = scene.end_offset
        if position != chapter.end_offset:
            raise ValueError("invalid preparation chapter coverage")
        return PreparationStore._chapter_cache_name(fingerprint, chapter)

    @staticmethod
    def _chapter_cache_name(fingerprint: str, chapter: StoryChapter) -> str:
        return canonical_sha256({"fingerprint": fingerprint, "chapter_id": chapter.id,
                                 "chapter_index": chapter.index}) + ".json"

    def historical_candidates(self, chapter, fingerprints, *, excluding):
        """Find possible old keys by filename. Reads still go through inspect()."""
        files = self._files
        try:
            files._verify_root()
            names = {p.name for p in files._directory.iterdir()
                     if re.fullmatch(r"[0-9a-f]{64}\.json", p.name)}
            files._verify_root()
        except OSError:
            raise PreparationStorageError() from None
        names.difference_update(self._chapter_cache_name(key, chapter) for key in excluding)
        if names:
            for caps, fingerprint in fingerprints:
                if self._chapter_cache_name(fingerprint, chapter) in names:
                    yield caps, fingerprint

    def inspect(self, fingerprint: str, story: ImportedStory, chapter: StoryChapter,
                planner: ChapterPlanner) -> PrefixLookup:
        name = self._name(fingerprint, story, chapter)
        try:
            root = self._files._require_root()
            with _cache_key_lock(root.identity, name):
                return self._read(name, fingerprint, story, chapter, planner)
        except OSError:
            raise PreparationStorageError() from None

    def migrate_legacy(self, fingerprint, legacy_fingerprint, story, chapter, planner):
        """Promote only an exact, revalidated legacy identity into an absent slot."""
        if fingerprint == legacy_fingerprint:
            return
        name = self._name(fingerprint, story, chapter)
        try:
            root = self._files._require_root()
            with _cache_key_lock(root.identity, name):
                if self.inspect(fingerprint, story, chapter, planner).status != "missing":
                    return
                legacy = self.inspect(legacy_fingerprint, story, chapter, planner)
                if legacy.status in {"partial", "complete"}:
                    self.save(fingerprint, story, chapter, planner, legacy.batches)
        except OSError:
            raise PreparationStorageError() from None

    def _read(self, name, fingerprint, story, chapter, planner) -> PrefixLookup:
        files = self._files
        files._verify_root()
        try:
            handle = files._open_existing(name)
        except FileNotFoundError:
            # Only the verified root's missing direct child is a cache miss.
            files._verify_root()
            return PrefixLookup("missing", (), None)
        with handle:
            details = files._verify_opened_child(handle, name)
            identity = details.st_dev, details.st_ino
            oversized = details.st_size > _MAX_PREPARATION_BYTES
            payload = None
            if not oversized:
                try:
                    payload = _read_bounded(handle, _MAX_PREPARATION_BYTES)
                except _CacheValidationError:
                    oversized = True
            files._verify_root()
            files._verify_opened_child(handle, name, identity)
        if oversized:
            return PrefixLookup("invalid", (), None)
        digest = hashlib.sha256(payload).hexdigest()
        try:
            document = json.loads(payload.decode("utf-8"), object_pairs_hook=_unique,
                                  parse_constant=_reject_constant)
        except (ValueError, UnicodeError, RecursionError, OverflowError):
            return PrefixLookup("invalid", (), digest)
        return self._decode(document, fingerprint, story, chapter, planner, digest)

    @staticmethod
    def _decode(document, fingerprint, story, chapter, planner, digest=None) -> PrefixLookup:
        try:
            root = _exact(document, {"schema_version", "fingerprint", "chapter_id", "chapter_index", "batches"})
            if (type(root["schema_version"]) is not int
                    or root["schema_version"] != PREPARATION_SCHEMA_VERSION
                    or root["fingerprint"] != fingerprint or root["chapter_id"] != chapter.id
                    or type(root["chapter_index"]) is not int or root["chapter_index"] != chapter.index
                    or not isinstance(root["batches"], list)):
                raise ValueError("invalid preparation root")
            records = root["batches"]
            if len(records) > len(chapter.scenes):
                raise ValueError("too many preparation batches")
            declared = sum(len(record["scenes"]) for record in records
                           if isinstance(record, dict) and isinstance(record.get("scenes"), list))
            if declared > len(chapter.scenes):
                raise ValueError("too many preparation scenes")
        except (ValueError, TypeError):
            return PrefixLookup("invalid", (), digest)
        batches = []
        intents = ()
        for raw in records:
            try:
                batch = _exact(raw, {"start", "end", "request_sha256", "scenes"})
                start, end = batch["start"], batch["end"]
                if (type(start) is not int or type(end) is not int or start != len(intents)
                        or not start < end <= len(chapter.scenes)):
                    raise ValueError("invalid preparation range")
                parsed = planner.validate_batch({"scenes": batch["scenes"]}, chapter.scenes[start:end])
                request = planner.build_batch_request(story, chapter, start, end, intents)
                if batch["request_sha256"] != request.request_sha256:
                    raise ValueError("invalid preparation request identity")
                batches.append(PreparedBatch(start, end, request.request_sha256, parsed))
                intents += parsed
            except (ValueError, TypeError, ChapterPlanError, StructuredResponseError):
                return PrefixLookup("partial", tuple(batches), digest)
        return PrefixLookup("complete" if len(intents) == len(chapter.scenes) else "partial", tuple(batches), digest)

    def save(self, fingerprint: str, story: ImportedStory, chapter: StoryChapter,
             planner: ChapterPlanner, batches: tuple[PreparedBatch, ...]) -> PrefixLookup:
        name = self._name(fingerprint, story, chapter)
        if not isinstance(batches, tuple) or any(not isinstance(batch, PreparedBatch) for batch in batches):
            raise ValueError("invalid preparation candidate")
        for batch in batches:
            if type(batch.start) is not int or type(batch.end) is not int:
                raise ValueError("invalid preparation candidate range")
            # Prevent the encoder from concealing malformed in-memory directives.
            try:
                planner._validate_intent_records(batch.intents, chapter.scenes[batch.start:batch.end])
            except ChapterPlanError:
                raise ValueError("invalid preparation candidate intents") from None
        document = {"schema_version": PREPARATION_SCHEMA_VERSION, "fingerprint": fingerprint,
            "chapter_id": chapter.id, "chapter_index": chapter.index, "batches": [
                {"start": batch.start, "end": batch.end, "request_sha256": batch.request_sha256,
                 "scenes": [planner._intent_document(intent)
                            for intent in batch.intents]} for batch in batches]}
        candidate = self._decode(document, fingerprint, story, chapter, planner)
        if candidate.status == "invalid" or candidate.batches != batches:
            raise ValueError("invalid preparation candidate")
        expected_hash = canonical_sha256(document)
        try:
            root = self._files._require_root()
            with _cache_key_lock(root.identity, name):
                # Validate existing child ownership before replacing any file.
                self._read(name, fingerprint, story, chapter, planner)
                self._files._verify_root()
                self._files._write_atomically(name, document, maximum_size=_MAX_PREPARATION_BYTES)
                result = self._read(name, fingerprint, story, chapter, planner)
                if result.batches != candidate.batches or result.file_sha256 != expected_hash:
                    raise PreparationStorageError()
                return result
        except OSError:
            raise PreparationStorageError() from None
