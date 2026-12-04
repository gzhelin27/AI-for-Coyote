"""Manual reader transitions must replace queued output before the old cycle ends."""

import asyncio
from copy import deepcopy
from pathlib import Path
import tempfile
import unittest

from backend.timeline.cycle_runner import RunnerPhase
from backend.timeline.models import ChannelDirective, CycleGapPolicy, DirectiveMode, PlotEvent, SessionStatus
from backend.timeline.session import PlannedSessionArchive, SessionController
from tests.test_game_loop_timeline import make_game_loop_for_test, relay_output_operations
from tests.timeline_fakes import SequenceGapRandom


class ManualNextOutputTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        self.h = make_game_loop_for_test(Path(root), gap_tenths=(10,))
        self.h.safety.presets["next"] = {
            **deepcopy(self.h.safety.presets["呼吸"]),
            "frames": ["NEXT_FRAME"],
        }
        self.h.safety.user_caps.update({"A": 25, "B": 40})
        self.controller = SessionController(
            game_loop=self.h.loop,
            store=self.h.store,
            seed=42,
            frames={"呼吸": ("RAW_FRAME_SECRET_0",), "next": ("NEXT_FRAME",)},
            clock=lambda: self.h.clock.now_ms / 1000,
            sleeper=self.h.clock,
            cycle_rngs=self.h.cycle_rngs,
        )
        self.h.loop.timeline_session = self.controller
        self.addAsyncCleanup(self.controller.stop)

    @staticmethod
    def directive(channel, strength, pattern="呼吸"):
        return ChannelDirective(
            channel=channel, mode=DirectiveMode.SET, pattern=pattern,
            base_strength=strength, resolved_strength=strength,
        )

    async def start(self, *, b_mode=DirectiveMode.SET):
        b_next = (self.directive("B", 12, "next") if b_mode is DirectiveMode.SET
                  else ChannelDirective(channel="B", mode=b_mode))
        await self.controller.start_manual_planned(
            plot_events=(
                PlotEvent(event_id="old", scene_id="old", offset_ms=0, channels={
                    "A": self.directive("A", 20), "B": self.directive("B", 18),
                }),
                PlotEvent(event_id="new", scene_id="new", offset_ms=1000, channels={
                    "A": self.directive("A", 30, "next"), "B": b_next,
                }),
            ),
            chapter_duration_ms=2000, seed=42, cycle_gap_policy=CycleGapPolicy(),
            archive=PlannedSessionArchive(scenes={}, source=b"fixture", source_extension="txt", metadata={}),
        )

    async def test_next_during_raw_cycle_applies_both_channels_and_caps_in_dry_run(self):
        await self.start()
        self.h.clock.advance(30)
        advanced = await self.controller.advance_manual_planned()

        self.assertEqual(self.h.clock.now_ms, 30)
        self.assertEqual(advanced.cursor, 1)
        self.assertEqual(self.h.safety.current, {"A": 25, "B": 12})
        for channel in ("A", "B"):
            self.assertEqual(advanced.channels[channel].pattern, "next")
            self.assertIsNone(self.controller.runners[channel].state().pending_directive)
        interrupted = self.controller.recorded_cycles
        self.assertEqual(len(interrupted), 2)
        for record in interrupted:
            self.assertFalse(record.completed)
            self.assertEqual(record.interruption_reason, "event_change")

    async def test_output_multiplier_updates_active_and_following_units(self):
        await self.start(b_mode=DirectiveMode.KEEP)
        self.h.clock.advance(30)
        await self.controller.set_output_multiplier("A", 105)
        self.assertEqual(self.h.safety.current, {"A": 21, "B": 18})
        await self.controller.set_output_multiplier("B", 95)
        await self.controller.advance_manual_planned()
        self.assertEqual(self.h.safety.current, {"A": 25, "B": 17})
        record = self.controller.recorded_cycles[0]
        self.assertEqual([(change.offset_ms, change.requested_strength, change.effective_strength)
                          for change in record.strength_changes], [(30, 21, 21)])
        await self.controller.set_output_multiplier("A", 95)
        self.assertEqual(self.h.safety.current, {"A": 25, "B": 17})
        await self.controller.pause()
        self.assertEqual(self.h.safety.current, {"A": 0, "B": 0})
        await self.controller.set_output_multiplier("A", 50)
        self.assertEqual(self.h.safety.current, {"A": 0, "B": 0})
        await self.controller.resume_planned(1)
        self.assertEqual(self.h.safety.current, {"A": 15, "B": 17})

    async def test_late_multiplier_confirmation_is_saved_with_the_previous_cycle(self):
        await self.start()
        runner = self.controller.runners["A"]
        runner._rng = SequenceGapRandom((0,))
        execute = runner._executor.execute
        submitted, release = asyncio.Event(), asyncio.Event()

        async def delayed_ack(actions):
            if actions == [{"op": "hold_strength", "channel": "A", "value": 22}]:
                submitted.set()
                await release.wait()
            return await execute(actions)

        runner._executor.execute = delayed_ack
        self.h.clock.advance(30)
        adjustment = asyncio.create_task(self.controller.set_output_multiplier("A", 110))
        try:
            await asyncio.wait_for(submitted.wait(), 1)
            self.h.clock.advance(70)
            for _ in range(20):
                await asyncio.sleep(0)
            self.assertTrue(runner._active_attempt.raw_completed)
            self.assertFalse(any(c.channel == "A" for c in self.controller.recorded_cycles))
            self.h.clock.advance(30)
        finally:
            release.set()
            await asyncio.wait_for(adjustment, 1)
        for _ in range(30):
            if any(c.channel == "A" for c in self.controller.recorded_cycles):
                break
            await asyncio.sleep(0)
        cycle = next(c for c in self.controller.recorded_cycles if c.channel == "A")
        self.assertEqual(cycle.cycle_index, 1)
        self.assertEqual([(c.offset_ms, c.effective_strength) for c in cycle.strength_changes],
                         [(130, 22)])

    async def test_next_preserves_strength_under_runtime_step_limit(self):
        self.h.safety.max_step = 10
        await self.start()
        self.assertEqual(self.h.safety.current, {"A": 10, "B": 10})
        self.h.clock.advance(30)
        await self.controller.advance_manual_planned()
        self.assertEqual(self.h.safety.current, {"A": 20, "B": 12})
        await self.controller.pause()
        self.assertEqual(self.h.safety.current, {"A": 0, "B": 0})

    async def test_repeated_next_reaches_numeric_targets_without_resetting(self):
        self.h.safety.max_step = 10
        await self.controller.start_manual_planned(
            plot_events=tuple(
                PlotEvent(event_id=f"event-{i}", scene_id=f"scene-{i}",
                          offset_ms=i * 1000, channels={
                              "A": self.directive("A", a),
                              "B": self.directive("B", b),
                          })
                for i, (a, b) in enumerate(((20, 21), (21, 22), (22, 20), (21, 22)))
            ),
            chapter_duration_ms=4000, seed=42, cycle_gap_policy=CycleGapPolicy(),
            archive=PlannedSessionArchive(scenes={}, source=b"fixture", source_extension="txt", metadata={}),
        )
        self.assertEqual(self.h.safety.current, {"A": 10, "B": 10})
        for expected in ({"A": 20, "B": 20}, {"A": 22, "B": 20}, {"A": 21, "B": 22}):
            self.h.clock.advance(30)
            await self.controller.advance_manual_planned()
            self.assertEqual(self.h.safety.current, expected)

    async def test_waveform_replacement_cannot_consume_pending_safety_clear(self):
        await self.start()
        self.h.loop.require_output_clear(("A",))
        with self.assertRaises(RuntimeError):
            await self.h.loop.replace_timeline_waveform("A")
        self.assertTrue(self.h.loop.output_coordinator.pending("A").clear_required)

    async def test_next_clears_relay_queue_before_new_strength_and_waveform(self):
        # Only the relay is fake: real GameLoop, SafetyManager and DeviceOps run.
        self.h.safety.dry_run = False
        await self.start()
        self.h.clock.advance(30)
        self.h.relay.sent_frames.clear()

        await self.controller.advance_manual_planned()

        operations = relay_output_operations(self.h.relay.sent_frames)
        for channel, strength in ((0, 5), (1, -6)):
            self.assertIn(("clear", channel), operations)
            clear_index = operations.index(("clear", channel))
            strength_index = operations.index(("strength_delta", channel, strength))
            waveform_index = operations.index(("waveform", channel, 100))
            self.assertLess(clear_index, strength_index)
            self.assertLess(strength_index, waveform_index)
            self.assertNotIn(("reset", channel), operations)
        waveforms = [
            frame["data"]["data"]["v"] for frame in self.h.relay.sent_frames
            if frame["data"]["m"] == "device.op" and frame["data"]["data"]["t"] == 0
        ]
        self.assertEqual(waveforms, [["NEXT_FRAME"], ["NEXT_FRAME"]])
        self.assertEqual(self.h.clock.now_ms, 30)

    async def test_next_in_gap_ends_gap_before_returning(self):
        await self.start()
        self.h.clock.advance(100)
        for _ in range(20):
            if self.controller.runners["A"].state().phase is RunnerPhase.GAP:
                break
            await asyncio.sleep(0)
        self.assertEqual(self.controller.runners["A"].state().phase, RunnerPhase.GAP)

        advanced = await self.controller.advance_manual_planned()

        self.assertEqual(self.h.clock.now_ms, 100)
        self.assertEqual(advanced.channels["A"].phase, "cycle")
        self.assertEqual(advanced.channels["A"].pattern, "next")
        self.assertEqual(self.h.safety.current["A"], 25)

    async def test_multiplier_in_gap_sends_strength_without_starting_waveform(self):
        self.h.safety.dry_run = False  # The relay is a synchronous in-memory fake.
        self.h.cycle_rngs["B"].feed((10,))
        await self.start()
        self.h.clock.advance(100)
        for _ in range(20):
            if all(runner.state().phase is RunnerPhase.GAP for runner in self.controller.runners.values()):
                break
            await asyncio.sleep(0)
        self.assertTrue(all(runner.state().phase is RunnerPhase.GAP for runner in self.controller.runners.values()))
        self.h.safety.pulse_until.update(A=0, B=0)
        self.h.relay.sent_frames.clear()
        await self.controller.set_output_multiplier("A", 110)
        await self.controller.set_output_multiplier("B", 110)
        self.assertCountEqual(relay_output_operations(self.h.relay.sent_frames),
                              [("strength_delta", 0, 2), ("strength_delta", 1, 2)])
        self.assertFalse(self.h.loop.loop_tasks)

    async def test_next_preserves_keep_channel_while_replacing_set_channel(self):
        await self.start(b_mode=DirectiveMode.KEEP)
        kept = self.controller.runners["B"]
        self.h.clock.advance(30)

        advanced = await self.controller.advance_manual_planned()

        self.assertIs(self.controller.runners["B"], kept)
        self.assertEqual(advanced.channels["B"].pattern, "呼吸")
        self.assertEqual(self.h.safety.current, {"A": 25, "B": 18})

    async def test_next_clear_failure_pauses_without_publishing_new_cursor(self):
        self.h.safety.dry_run = False
        await self.start()
        self.h.relay.fail_next_clear("A")
        self.h.clock.advance(30)

        with self.assertRaises(RuntimeError):
            await self.controller.advance_manual_planned()

        state = self.controller.to_state()
        self.assertEqual(state.status, SessionStatus.PAUSED)
        self.assertEqual(state.cursor, 0)
        self.assertEqual(self.h.safety.current, {"A": 0, "B": 0})
