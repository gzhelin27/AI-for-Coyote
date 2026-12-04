import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from backend.story.intent_identity import intent_fingerprint
from backend.story.models import AnalysisKey
from backend.story.preparation_models import PreparationBudget
from backend.story.preparation_store import PreparationStore
from tests.preparation_helpers import make_preparation_story, make_preparation_planner, SyntheticClient


class PreparationStoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_each_commit_is_recoverable_without_model_or_random_plan(self):
        story, mapping = make_preparation_story((21,))
        chapter = mapping.chapters[0]
        planner = make_preparation_planner(SyntheticClient())
        key = AnalysisKey(story.source_sha256, "offline", "offline-v1", "synthetic-dlc")
        fingerprint = intent_fingerprint(story, mapping, key, planner)
        with tempfile.TemporaryDirectory() as directory:
            store = PreparationStore(Path(directory))
            try:
                counts = []
                async def commit(batches):
                    result = store.save(fingerprint, story, chapter, planner, batches)
                    counts.append(result.saved_units)
                await planner.prepare_intents(story, mapping, chapter.id, prefix=(), budget=PreparationBudget(),
                    checkpoint=AsyncMock(), commit=commit, report=AsyncMock())
                store.close()
                store = PreparationStore(Path(directory))
                with patch("backend.story.planner.TimelineResolver", side_effect=AssertionError("no reroll")):
                    loaded = store.inspect(fingerprint, story, chapter, planner)
                self.assertEqual(counts, [20, 21])
                self.assertEqual(loaded.status, "complete")
                self.assertEqual(loaded.saved_units, 21)
                document = json.loads(next(Path(directory).glob("*.json")).read_text(encoding="utf-8"))
                self.assertEqual(set(document), {"schema_version", "fingerprint", "chapter_id", "chapter_index", "batches"})
                self.assertNotIn("synthetic summary", json.dumps(document))
            finally:
                store.close()

    async def asyncSetUp(self):
        self.story, self.mapping = make_preparation_story((41,))
        self.chapter = self.mapping.chapters[0]
        self.client = SyntheticClient()
        self.planner = make_preparation_planner(self.client)
        self.key = AnalysisKey(self.story.source_sha256, "offline", "offline-v1", "synthetic-dlc")
        self.fingerprint = intent_fingerprint(self.story, self.mapping, self.key, self.planner)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.directory = Path(self.temp.name) / "cache"
        self.store = PreparationStore(self.directory)
        self.addCleanup(self.store.close)
        self.batches = ()
        async def commit(batches):
            self.batches = batches
        await self.planner.prepare_intents(self.story, self.mapping, self.chapter.id, prefix=(),
            budget=PreparationBudget(), checkpoint=AsyncMock(), commit=commit, report=AsyncMock())

    def save(self, batches=None):
        return self.store.save(self.fingerprint, self.story, self.chapter, self.planner,
                               self.batches if batches is None else batches)

    def inspect(self):
        return self.store.inspect(self.fingerprint, self.story, self.chapter, self.planner)

    def document(self):
        self.save()
        path = next(self.directory.glob("*.json"))
        return path, json.loads(path.read_text(encoding="utf-8"))

    def test_legacy_migration_does_not_replace_invalid_current_or_accept_invalid_legacy(self):
        legacy = intent_fingerprint(self.story, self.mapping, self.key, self.planner, legacy_waveforms=True)
        self.store.save(legacy, self.story, self.chapter, self.planner, self.batches)
        legacy_path = self.directory / self.store._name(legacy, self.story, self.chapter)
        payload = legacy_path.read_bytes()
        legacy_path.write_bytes(b'{}')
        self.store.migrate_legacy(self.fingerprint, legacy, self.story, self.chapter, self.planner)
        self.assertEqual(self.inspect().status, 'missing')
        legacy_path.write_bytes(payload)
        current_path = self.directory / self.store._name(self.fingerprint, self.story, self.chapter)
        current_path.write_bytes(b'{}')
        self.store.migrate_legacy(self.fingerprint, legacy, self.story, self.chapter, self.planner)
        self.assertEqual(self.inspect().status, 'invalid')
        self.assertEqual(current_path.read_bytes(), b'{}')

    def test_missing_and_content_hash_follow_actual_bytes(self):
        import hashlib
        self.assertEqual(self.inspect().status, "missing")
        path, document = self.document()
        original = self.inspect().file_sha256
        path.write_text(json.dumps(document, indent=2), encoding="utf-8")
        loaded = self.inspect()
        self.assertEqual(loaded.status, "complete")
        self.assertNotEqual(loaded.file_sha256, original)
        self.assertEqual(loaded.file_sha256, hashlib.sha256(path.read_bytes()).hexdigest())

    def test_second_batch_corruption_discards_it_and_later_batches(self):
        from copy import deepcopy
        path, document = self.document()
        mutations = [
            lambda b: b.update(request_sha256="0" * 64),
            lambda b: b.update(start=True),
            lambda b: b.update(extra="forbidden"),
            lambda b: b["scenes"][0].update(extra=1),
            lambda b: b["scenes"][0]["channels"]["A"].update(mode="random"),
            lambda b: b["scenes"][0]["channels"]["A"].update(mode="set", base_strength=True),
            lambda b: b["scenes"][0]["channels"]["A"].update(unknown=1),
            lambda b: b["scenes"].reverse(),
            lambda b: b.update(end=42),
        ]
        for mutation in mutations:
            with self.subTest(mutation=mutations.index(mutation)):
                changed = deepcopy(document)
                mutation(changed["batches"][1])
                path.write_text(json.dumps(changed), encoding="utf-8")
                result = self.inspect()
                self.assertEqual((result.status, result.saved_units), ("partial", 20))
                self.assertEqual(len(result.batches), 1)
        document["batches"] = [document["batches"][0], document["batches"][2]]
        path.write_text(json.dumps(document), encoding="utf-8")
        self.assertEqual(self.inspect().saved_units, 20)

    def test_corrupt_root_json_and_excess_records_never_reuse_any_prefix(self):
        from copy import deepcopy
        path, document = self.document()
        text = json.dumps(document)
        bad_documents = [text[:-1], text.replace('"schema_version": 1', '"schema_version": 1, "schema_version": 1'),
                         text.replace('"schema_version": 1', '"schema_version": true'),
                         text.replace('"schema_version": 1', '"schema_version": NaN'),
                         text.replace('"schema_version": 1', '"schema_version": 2'),
                         text.replace('"schema_version": 1', '"schema_version": 1, "unknown": 0'),
                         text.replace(self.fingerprint, "0" * 64), b" " * (4 * 1024 * 1024 + 1)]
        excess = deepcopy(document)
        excess["batches"].append(excess["batches"][0])
        bad_documents.append(json.dumps(excess))
        for payload in bad_documents:
            with self.subTest(case=bad_documents.index(payload)):
                path.write_bytes(payload if isinstance(payload, bytes) else payload.encode())
                result = self.inspect()
                self.assertEqual((result.status, result.saved_units), ("invalid", 0))
                self.assertEqual(result.intents, ())
        self.assertEqual(len(self.client.requests), 3)

    def test_bad_candidate_does_not_replace_valid_prefix(self):
        from dataclasses import replace
        from backend.story.preparation_store import PreparationStorageError
        self.save(self.batches[:1])
        before = self.inspect().file_sha256
        with self.assertRaises((ValueError, PreparationStorageError)):
            self.save((self.batches[0], replace(self.batches[1], request_sha256="0" * 64)))
        self.assertEqual(self.inspect().file_sha256, before)

    def test_io_fsync_and_directory_flush_failures_are_not_cache_misses(self):
        from unittest.mock import patch
        from backend.story.preparation_store import PreparationStorageError
        self.save(self.batches[:1])
        for target in ("_open_existing", "_write_atomically", "_fsync_directory"):
            with self.subTest(target=target), patch.object(self.store._files, target, side_effect=OSError("synthetic failure")):
                with self.assertRaises(PreparationStorageError) as error:
                    self.inspect() if target == "_open_existing" else self.save()
                self.assertEqual(error.exception.public_code, "preparation_storage_failed")
        with patch("backend.story.analysis_store.os.fsync", side_effect=OSError("synthetic fsync")):
            with self.assertRaises(PreparationStorageError):
                self.save()
        self.assertEqual(len(self.client.requests), 3)

    def test_root_rename_and_replacement_fail_closed_without_touching_replacement(self):
        from backend.story.preparation_store import PreparationStorageError
        path, _ = self.document()
        displaced = self.directory.with_name("displaced")
        self.directory.replace(displaced)
        self.directory.mkdir()
        marker = self.directory / path.name
        marker.write_bytes(b"sentinel")
        for operation in (self.inspect, self.save):
            with self.assertRaises(PreparationStorageError):
                operation()
        self.assertEqual(marker.read_bytes(), b"sentinel")

    def test_missing_child_after_root_rename_is_storage_failure(self):
        from unittest.mock import patch
        from backend.story.preparation_store import PreparationStorageError
        def missing_after_rename(name):
            self.directory.replace(self.directory.with_name("displaced"))
            raise FileNotFoundError(name)
        with patch.object(self.store._files, "_open_existing", side_effect=missing_after_rename):
            with self.assertRaises(PreparationStorageError):
                self.inspect()

    def test_symlinked_child_is_not_read_or_modified(self):
        from backend.story.preparation_store import PreparationStorageError
        path, _ = self.document()
        external = Path(self.temp.name) / "external.json"
        external.write_bytes(b"sentinel")
        path.unlink()
        try:
            path.symlink_to(external)
        except OSError:
            self.skipTest("file symlink creation is unavailable")
        with self.assertRaises(PreparationStorageError):
            self.inspect()
        # The writer must reject an existing redirect, not replace it silently.
        with self.assertRaises(PreparationStorageError):
            self.save()
        self.assertEqual(external.read_bytes(), b"sentinel")

    def test_invalid_fingerprint_and_foreign_chapter_do_not_open_cache(self):
        from dataclasses import replace
        for value in ("../escape", "A" * 64, "0" * 63):
            with self.assertRaises(ValueError):
                self.store.inspect(value, self.story, self.chapter, self.planner)
        with self.assertRaises(ValueError):
            self.store.inspect(self.fingerprint, self.story, replace(self.chapter, id="foreign"), self.planner)

    def test_intent_identity_survives_reimport_and_local_resolution_settings(self):
        from dataclasses import replace
        self.save()
        renamed = replace(self.story, filename="another.txt", original_bytes=b"container")
        same = intent_fingerprint(renamed, self.mapping, self.key, make_preparation_planner(SyntheticClient()))
        self.assertEqual(same, self.fingerprint)
        before = self.planner.local_identity(seed=1, speed="standard")
        self.assertNotEqual(before, self.planner.local_identity(seed=2, speed="standard"))
        self.assertNotEqual(before, self.planner.local_identity(seed=1, speed="slow"))
        self.planner._speeds["slow"] = 200
        self.assertNotEqual(before, self.planner.local_identity(seed=1, speed="standard"))
        self.planner._safety.set_channel_enabled("A", False)
        self.assertEqual(intent_fingerprint(renamed, self.mapping, self.key, self.planner), same)
        self.assertEqual(self.inspect().status, "complete")

    def test_identity_changes_with_map_prompt_provider_and_capabilities(self):
        from dataclasses import replace
        from unittest.mock import patch
        from backend.story import planner as planner_module
        self.save()
        for field, value in (("summary", "changed"), ("pace", 2)):
            scene = replace(self.chapter.scenes[0], **{field: value})
            mapping = replace(self.mapping, chapters=(replace(self.chapter, scenes=(scene, *self.chapter.scenes[1:])),))
            self.assertNotEqual(intent_fingerprint(self.story, mapping, self.key, self.planner), self.fingerprint)
        for attribute, changed in (("_caps", {"A": 39, "B": 40}), ("_locations", {"A": "other", "B": "right"}),
                                   ("_dlc_version", "changed"), ("_prompt_version", "changed")):
            with patch.object(self.planner, attribute, changed):
                different = intent_fingerprint(self.story, self.mapping, self.key, self.planner)
                self.assertNotEqual(different, self.fingerprint)
                self.assertEqual(self.store.inspect(different, self.story, self.chapter, self.planner).status, "missing")
        with patch.object(planner_module, "_SYSTEM_PROMPT", "changed prompt"):
            self.assertNotEqual(intent_fingerprint(self.story, self.mapping, self.key, self.planner), self.fingerprint)
        for identity in ({"provider_sha256": "0" * 64, "parameters": {"model": "other", "max_tokens": 12000}},
                         {"provider_sha256": "f" * 64, "parameters": {"model": self.client.model, "temperature": 0.9}}):
            with patch.object(self.client, "structured_identity", return_value=identity):
                self.assertNotEqual(intent_fingerprint(self.story, self.mapping, self.key, self.planner), self.fingerprint)
        self.assertEqual(self.inspect().status, "complete")

    def test_map_chapter_order_changes_fingerprint(self):
        from dataclasses import replace
        story, mapping = make_preparation_story((1, 1))
        mapping = replace(mapping, chapters=tuple(replace(chapter, summary=f"synthetic chapter {index}") for index, chapter in enumerate(mapping.chapters)))
        key = AnalysisKey(story.source_sha256, "offline", "offline-v1", "synthetic-dlc")
        original = intent_fingerprint(story, mapping, key, self.planner)
        with self.assertRaisesRegex(ValueError, "chapter indexes"):
            replace(mapping, chapters=tuple(reversed(mapping.chapters)))
        # A reordered analysis must retain source-ordered IDs/offsets. Swap its
        # chapter content while retaining that valid partition.
        reordered = replace(mapping, chapters=tuple(replace(slot,
            title=content.title, summary=content.summary,
            scenes=tuple(replace(scene, summary=other.summary) for scene, other in zip(slot.scenes, content.scenes)))
            for slot, content in zip(mapping.chapters, reversed(mapping.chapters))))
        self.assertNotEqual(intent_fingerprint(story, reordered, key, self.planner), original)

    def test_real_provider_identity_ignores_credentials_query_fragment_and_normalizes_url(self):
        import hashlib
        from backend.llm import LLM
        client = LLM.__new__(LLM)
        client.model, client.temperature, client.reasoning_effort = "synthetic", 0.2, ""
        client.url = "HTTPS://user:password@EXAMPLE.com:0443/v1/chat/completions/?token=secret#fragment"
        result = client.structured_identity(max_tokens=12000)
        self.assertEqual(result["provider_sha256"], hashlib.sha256(b"https://example.com:443/v1/chat/completions").hexdigest())
        client.url = "https://example.com:443/v1/chat/completions"
        self.assertEqual(client.structured_identity(max_tokens=12000), result)
        client.url = "http://[2001:DB8::1]:080/v1/"
        self.assertEqual(client.structured_identity(max_tokens=12000)["provider_sha256"],
                         hashlib.sha256(b"http://[2001:db8::1]:80/v1").hexdigest())

    def test_waveform_content_changes_only_local_identity_and_capabilities_match_request(self):
        local = self.planner.local_identity(seed=1, speed="standard")
        self.planner._waveform_registry["wave-a"]["frames"] = ["changed-frame"]
        self.assertNotEqual(local, self.planner.local_identity(seed=1, speed="standard"))
        self.assertEqual(self.fingerprint, intent_fingerprint(self.story, self.mapping, self.key, self.planner))
        identity = self.planner.intent_identity_inputs()
        request = json.loads(self.planner.build_batch_request(self.story, self.chapter, 0, 20, ()).content)
        self.assertEqual(request["capabilities"], identity["capabilities"])

    def test_windows_junction_root_fails_without_touching_target(self):
        import os
        import subprocess
        from backend.story.preparation_store import PreparationStorageError
        if os.name != "nt":
            self.skipTest("Windows junction test")
        outside = Path(self.temp.name) / "outside"
        outside.mkdir()
        junction = Path(self.temp.name) / "junction"
        result = subprocess.run(["cmd", "/d", "/c", "mklink", "/J", str(junction), str(outside)],
                                capture_output=True, check=False)
        if result.returncode:
            self.skipTest("junction creation is unavailable")
        self.addCleanup(lambda: junction.rmdir() if junction.exists() else None)
        store = PreparationStore(junction)
        self.addCleanup(store.close)
        for operation in (lambda: store.inspect(self.fingerprint, self.story, self.chapter, self.planner),
                          lambda: store.save(self.fingerprint, self.story, self.chapter, self.planner, self.batches)):
            with self.assertRaises(PreparationStorageError):
                operation()
        self.assertEqual(list(outside.iterdir()), [])

    def test_reparse_child_and_permission_denied_are_storage_failure(self):
        from unittest.mock import patch
        from backend.story.preparation_store import PreparationStorageError
        path, _ = self.document()
        before = path.read_bytes()
        import stat
        with patch("backend.story.analysis_store._details_are_redirect",
                   side_effect=lambda details: stat.S_ISREG(details.st_mode)):
            with self.assertRaises(PreparationStorageError):
                self.inspect()
            with self.assertRaises(PreparationStorageError):
                self.save()
        with patch.object(self.store._files, "_open_existing", side_effect=PermissionError("synthetic")):
            with self.assertRaises(PreparationStorageError):
                self.inspect()
        self.assertEqual(path.read_bytes(), before)

    def test_readback_detects_replacement_after_atomic_write(self):
        from unittest.mock import patch
        from backend.story.preparation_store import PreparationStorageError
        path, document = self.document()
        original = self.store._files._write_atomically
        def replace_after_write(*args, **kwargs):
            original(*args, **kwargs)
            path.write_bytes(b"{}")
        with patch.object(self.store._files, "_write_atomically", side_effect=replace_after_write):
            with self.assertRaises(PreparationStorageError):
                self.save()

    def test_canonical_hash_rejects_nonfinite_and_preserves_unicode(self):
        import hashlib
        from backend.story.intent_identity import canonical_sha256
        self.assertEqual(canonical_sha256({"z": 1, "a": "字"}),
                         hashlib.sha256('{"a":"字","z":1}'.encode()).hexdigest())
        for value in (float("nan"), float("inf")):
            with self.assertRaises(ValueError):
                canonical_sha256({"value": value})

    def test_save_allows_more_than_analysis_limit_but_rejects_four_mib_overflow(self):
        from backend.story.preparation_models import PreparedBatch
        from backend.story.preparation_store import PreparationStorageError
        for count in (8000, 30000):
            story, mapping = make_preparation_story((count,))
            chapter = mapping.chapters[0]
            key = AnalysisKey(story.source_sha256, "offline", "offline-v1", "synthetic-dlc")
            fingerprint = intent_fingerprint(story, mapping, key, self.planner)
            request = self.planner.build_batch_request(story, chapter, 0, count, ())
            scenes = [{"scene_id": scene.id, "channels": {"A": {"mode": "stop"}, "B": {"mode": "stop"}}}
                      for scene in chapter.scenes]
            intents = self.planner.validate_batch({"scenes": scenes}, chapter.scenes)
            batches = (PreparedBatch(0, count, request.request_sha256, intents),)
            if count == 8000:
                result = self.store.save(fingerprint, story, chapter, self.planner, batches)
                self.assertEqual((result.status, result.saved_units), ("complete", 8000))
                self.assertGreater(max(p.stat().st_size for p in self.directory.glob("*.json")), 1024 * 1024)
            else:
                with self.assertRaises(PreparationStorageError):
                    self.store.save(fingerprint, story, chapter, self.planner, batches)
                self.assertEqual(self.store.inspect(fingerprint, story, chapter, self.planner).status, "missing")
        self.assertEqual(len(self.client.requests), 3)
