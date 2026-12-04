"""Synthetic combat feedback; no provider calls or device output."""

import json
import tempfile
import unittest
from dataclasses import replace
from unittest.mock import patch

from backend.story import intent_identity
from backend.story.models import AnalysisKey
from backend.story.planner import ChapterPlanError, ChapterPlanSafetyError
from backend.story.preparation_models import PreparedBatch
from backend.story.preparation_store import PreparationStore
from backend.timeline.models import DirectiveMode
from tests.preparation_helpers import SyntheticClient, make_preparation_planner, make_preparation_story


class StoryEventFloorTests(unittest.TestCase):
    def setUp(self):
        self.story, self.mapping = make_preparation_story((2,))
        self.chapter = self.mapping.chapters[0]
        self.planner = make_preparation_planner(SyntheticClient())

    def intents(self, event="combat", strength=1, second=None):
        rows = [{"scene_id": scene.id, "event_type": event, "channels": {
            "A": {"mode": "set", "base_strength": strength}, "B": {"mode": "stop"}}}
            for scene in self.chapter.scenes]
        if second:
            rows[1]["channels"]["A"] = second
        try:
            return self.planner.validate_batch({"scenes": rows}, self.chapter.scenes)
        except ChapterPlanError as exc:
            self.fail(f"valid combat event metadata rejected: {exc}")

    def resolve(self, intents, seed=0):
        return self.planner.resolve_intents(self.story, self.mapping, self.chapter.id,
            intents, speed="standard", seed=seed)

    def test_floors_survive_negative_jitter_and_are_deterministic(self):
        for event, floor in (("combat", 10), ("attacked", 20)):
            intents = self.intents(event)
            for seed in range(30):
                plan = self.resolve(intents, seed)
                self.assertEqual(plan, self.resolve(intents, seed))
                for beat in plan.plot_events:
                    self.assertEqual(beat.channels["A"].base_strength, floor)
                    self.assertGreaterEqual(beat.channels["A"].resolved_strength, floor)
                    self.assertEqual(beat.channels["B"].mode, DirectiveMode.STOP)

    def test_higher_base_is_preserved_and_lower_cap_wins(self):
        self.assertEqual(self.resolve(self.intents("attacked", 35)).plot_events[0].channels["A"].base_strength, 35)
        self.planner._caps["A"] = 7
        beat = self.resolve(self.intents("attacked")).plot_events[0]
        self.assertEqual(beat.channels["A"].base_strength, 7)
        self.assertEqual(beat.channels["A"].resolved_strength, 7)

    def test_keep_can_raise_an_active_channel_but_cannot_start_a_stopped_one(self):
        intents = self.intents("attacked", second={"mode": "keep"})
        first = replace(intents[0], event_type=None)
        plan = self.resolve((first, intents[1]))
        self.assertGreaterEqual(plan.plot_events[1].channels["A"].resolved_strength, 20)
        stopped = replace(first, channels={"A": first.channels["B"], "B": first.channels["B"]})
        self.assertEqual(self.resolve((stopped, intents[1])).plot_events[1].channels["A"].mode, DirectiveMode.KEEP)

    def test_safety_still_rejects_disabled_channel_and_estop(self):
        intents = self.intents()
        self.planner._safety.set_channel_enabled("A", False)
        with self.assertRaises(ChapterPlanSafetyError):
            self.resolve(intents)
        self.planner._safety.set_channel_enabled("A", True)
        self.planner._safety.estop_active = True
        with self.assertRaises(ChapterPlanSafetyError):
            self.resolve(intents)

    def test_tagged_keep_does_not_activate_a_zero_target(self):
        intents = self.intents("attacked", strength=0, second={"mode": "keep"})
        first = replace(intents[0], event_type=None)
        self.planner._caps["A"] = 0
        zero = self.resolve((first, intents[1])).plot_events[0]
        self.assertEqual(zero.channels["A"].resolved_strength, 0)
        self.planner._caps["A"] = 40
        checked = 0
        for seed in range(30):
            plan = self.resolve((first, intents[1]), seed)
            if plan.plot_events[0].channels["A"].resolved_strength == 0:
                checked += 1
                self.assertEqual(plan.plot_events[1].channels["A"].mode, DirectiveMode.KEEP)
        self.assertGreater(checked, 0)

    def test_event_labels_round_trip_and_resolve_without_api(self):
        intents = self.intents("attacked")
        request = self.planner.build_batch_request(self.story, self.chapter, 0, 2, ())
        with tempfile.TemporaryDirectory() as root:
            store = PreparationStore(root)
            try:
                store.save("f" * 64, self.story, self.chapter, self.planner,
                    (PreparedBatch(0, 2, request.request_sha256, intents),))
                loaded = store.inspect("f" * 64, self.story, self.chapter, self.planner)
                self.assertEqual(loaded.intents, intents)
                self.assertEqual(self.resolve(loaded.intents), self.resolve(intents))
                self.assertEqual(self.planner._client.requests, [])
            finally:
                store.close()

    def test_unknown_or_malformed_event_labels_are_rejected(self):
        for value in ("unknown", None, True, 10, [], {}):
            rows = [{"scene_id": s.id, "event_type": value, "channels": {
                "A": {"mode": "stop"}, "B": {"mode": "stop"}}} for s in self.chapter.scenes]
            with self.subTest(value=value), self.assertRaises(ChapterPlanError):
                self.planner.validate_batch({"scenes": rows}, self.chapter.scenes)

    def test_next_batch_context_carries_floored_target(self):
        first = self.intents("attacked")[0]
        request = self.planner.build_batch_request(self.story, self.chapter, 1, 2, (first,))
        preceding = json.loads(request.content)["preceding_scene"]["channels"]
        self.assertEqual(preceding["A"], {"mode": "set", "base_strength": 20})
        self.assertEqual(preceding["B"], {"mode": "stop"})

    def test_ordinary_targets_and_safety_step_are_unchanged(self):
        intents = tuple(replace(i, event_type=None) for i in self.intents(strength=2))
        self.assertEqual(self.resolve(intents).plot_events[0].channels["A"].base_strength, 2)
        self.planner._safety.max_step = 3
        beat = self.resolve(self.intents("attacked")).plot_events[0]
        ok, _, command = self.planner._safety.validate({"op": "hold_strength",
            "channel": "A", "value": beat.channels["A"].resolved_strength})
        self.assertTrue(ok)
        self.assertEqual(command["value"], 3)
        self.assertEqual(self.planner._safety.current["A"], 0)

    def test_new_rules_change_persistent_and_local_cache_identities(self):
        key = AnalysisKey(self.story.source_sha256, "offline", "v1", "synthetic-dlc")
        current = intent_identity.intent_fingerprint(self.story, self.mapping, key, self.planner)
        with patch.object(intent_identity, "RESPONSE_SCHEMA_VERSION", 1):
            previous = intent_identity.intent_fingerprint(self.story, self.mapping, key, self.planner)
        self.assertNotEqual(current, previous)
        local = self.planner.local_identity(seed=0, speed="standard")
        with patch.object(intent_identity, "RESOLVER_VERSION", 1):
            self.assertNotEqual(local, self.planner.local_identity(seed=0, speed="standard"))
