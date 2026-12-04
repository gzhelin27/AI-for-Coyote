import asyncio
from dataclasses import replace
import threading
import unittest
from unittest.mock import patch

from backend.timeline.models import (
    ChannelDirective,
    CycleGapPolicy,
    DirectiveMode,
    PlotEvent,
    SessionStatus,
)
from backend.timeline.session import PlannedSessionArchive
from tests.timeline_fakes import ReplayHarness, SessionHarness, make_replay_bundle


class SessionControllerTests(unittest.IsolatedAsyncioTestCase):
    @staticmethod
    def _manual_events() -> tuple[PlotEvent, PlotEvent]:
        return (
            PlotEvent(
                event_id="manual-event-0",
                scene_id="manual-scene-0",
                offset_ms=0,
                channels={
                    "A": ChannelDirective(
                        channel="A",
                        mode=DirectiveMode.SET,
                        pattern="呼吸",
                        base_strength=20,
                        resolved_strength=20,
                    ),
                    "B": ChannelDirective(channel="B", mode=DirectiveMode.STOP),
                },
            ),
            PlotEvent(
                event_id="manual-event-1",
                scene_id="manual-scene-1",
                offset_ms=1_000,
                channels={
                    "A": ChannelDirective(channel="A", mode=DirectiveMode.STOP),
                    "B": ChannelDirective(
                        channel="B",
                        mode=DirectiveMode.SET,
                        pattern="呼吸",
                        base_strength=10,
                        resolved_strength=10,
                    ),
                },
            ),
        )

    @staticmethod
    def _manual_archive() -> PlannedSessionArchive:
        return PlannedSessionArchive(
            scenes={}, source=b"manual fixture", source_extension="txt", metadata={}
        )

    async def _start_manual(self, controller: SessionHarness):
        return await controller.start_manual_planned(
            plot_events=self._manual_events(),
            chapter_duration_ms=2_000,
            seed=71,
            cycle_gap_policy=CycleGapPolicy(),
            archive=self._manual_archive(),
        )

    async def test_manual_planned_start_activates_first_event_without_scheduler_or_clock_advance(self):
        controller = SessionHarness.create(seed=71)
        self.addAsyncCleanup(controller.close)

        started = await self._start_manual(controller)
        controller.clock.advance(60_000)
        await asyncio.sleep(0)

        self.assertEqual(started.status, SessionStatus.RUNNING)
        self.assertEqual(started.cursor, 0)
        self.assertEqual(started.current_event_id, "manual-event-0")
        self.assertIn("A", controller.runners)
        self.assertNotIn("B", controller.runners)
        self.assertIsNone(controller._planned_task)
        state = controller.to_state()
        self.assertEqual(state.cursor, 0)
        self.assertEqual(state.current_event_id, "manual-event-0")

    async def test_manual_planned_advance_switches_the_authoritative_event_once(self):
        controller = SessionHarness.create(seed=72)
        self.addAsyncCleanup(controller.close)
        await self._start_manual(controller)

        advanced = await controller.advance_manual_planned()

        self.assertEqual(advanced.cursor, 1)
        self.assertEqual(advanced.current_event_id, "manual-event-1")
        self.assertNotIn("A", controller.runners)
        self.assertIn("B", controller.runners)
        self.assertEqual(controller.clear_calls, ["B", "A"])
        self.assertFalse(controller.recorded_cycles[0].completed)
        self.assertEqual(controller.recorded_cycles[0].interrupted_after_ms, 0)

    async def test_manual_planned_advance_failure_keeps_prior_cursor_and_pauses_with_clear_output(self):
        controller = SessionHarness.create(seed=73)
        self.addAsyncCleanup(controller.close)
        await self._start_manual(controller)
        install_runner = controller.controller._install_runner

        def install_failing_runner(channel):
            runner = install_runner(channel)

            async def reject_submission(_directive):
                raise RuntimeError("injected manual submission failure")

            runner.submit = reject_submission
            return runner

        controller.controller._install_runner = install_failing_runner

        with self.assertRaisesRegex(RuntimeError, "injected manual submission failure"):
            await controller.advance_manual_planned()

        state = controller.to_state()
        self.assertEqual(state.status, SessionStatus.PAUSED)
        self.assertEqual(state.cursor, 0)
        self.assertEqual(state.current_event_id, "manual-event-0")
        self.assertEqual(controller.clear_calls[-1:], [None])

    async def test_manual_planned_advance_clear_failure_keeps_prior_cursor_and_pauses_with_clear_output(self):
        controller = SessionHarness.create(seed=731)
        self.addAsyncCleanup(controller.close)
        await self._start_manual(controller)
        controller.game_loop.clear_failures_remaining = 1

        with self.assertRaisesRegex(RuntimeError, "injected clear failure"):
            await controller.advance_manual_planned()

        state = controller.to_state()
        self.assertEqual(state.status, SessionStatus.PAUSED)
        self.assertEqual(state.cursor, 0)
        self.assertEqual(state.current_event_id, "manual-event-0")
        self.assertEqual(controller.clear_calls[-1:], [None])

    async def test_manual_planned_resume_restores_the_current_event_without_scheduler(self):
        controller = SessionHarness.create(seed=732)
        self.addAsyncCleanup(controller.close)
        await self._start_manual(controller)
        await controller.pause()

        resumed = await controller.resume_planned(0)
        controller.clock.advance(60_000)
        await asyncio.sleep(0)

        self.assertEqual(resumed.status, SessionStatus.RUNNING)
        self.assertEqual(resumed.cursor, 0)
        self.assertEqual(resumed.current_event_id, "manual-event-0")
        self.assertIn("A", controller.runners)
        self.assertIsNone(controller._planned_task)
        self.assertEqual(controller.to_state().current_event_id, "manual-event-0")

    async def test_manual_planned_advance_rejects_terminal_or_non_running_modes_without_mutation(self):
        controller = SessionHarness.create(seed=74)
        self.addAsyncCleanup(controller.close)
        with self.assertRaisesRegex(RuntimeError, "manual planned session is not running"):
            await controller.advance_manual_planned()
        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)

        autopilot = SessionHarness.create(seed=741)
        self.addAsyncCleanup(autopilot.close)
        await autopilot.start_live()
        live = autopilot.to_state()
        with self.assertRaisesRegex(RuntimeError, "manual planned session is not running"):
            await autopilot.advance_manual_planned()
        self.assertEqual(autopilot.to_state(), live)

        replay = SessionHarness.create(seed=742)
        self.addAsyncCleanup(replay.close)
        bundle = make_replay_bundle([20], "completed")
        replay.store.save(bundle.manifest, bundle.timeline)
        await replay.start_replay(bundle.manifest.replay_id)
        replaying = replay.to_state()
        with self.assertRaisesRegex(RuntimeError, "manual planned session is not running"):
            await replay.advance_manual_planned()
        self.assertEqual(replay.to_state(), replaying)

        await self._start_manual(controller)
        await controller.advance_manual_planned()
        terminal = controller.to_state()
        with self.assertRaisesRegex(RuntimeError, "manual planned session is at the final event"):
            await controller.advance_manual_planned()
        self.assertEqual(controller.to_state(), terminal)

        await controller.pause()
        paused = controller.to_state()
        with self.assertRaisesRegex(RuntimeError, "manual planned session is not running"):
            await controller.advance_manual_planned()
        self.assertEqual(controller.to_state(), paused)

    async def test_manual_planned_concurrent_advance_serializes_to_one_successful_transition(self):
        controller = SessionHarness.create(seed=75)
        self.addAsyncCleanup(controller.close)
        await self._start_manual(controller)

        first, second = await asyncio.gather(
            controller.advance_manual_planned(),
            controller.advance_manual_planned(),
            return_exceptions=True,
        )

        successes = [value for value in (first, second) if not isinstance(value, BaseException)]
        failures = [value for value in (first, second) if isinstance(value, BaseException)]
        self.assertEqual(len(successes), 1)
        self.assertEqual(successes[0].current_event_id, "manual-event-1")
        self.assertEqual(len(failures), 1)
        self.assertIsInstance(failures[0], RuntimeError)
        self.assertEqual(controller.to_state().cursor, 1)

    async def _install_slow_cancel_watcher(self, controller, channel):
        original = controller._runner_watchers.pop(channel)
        original.cancel()
        await asyncio.gather(original, return_exceptions=True)
        cancellation_started = asyncio.Event()

        async def delay_first_cancellation():
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancellation_started.set()
                await asyncio.Future()

        watcher = asyncio.create_task(delay_first_cancellation())
        controller._runner_watchers[channel] = watcher
        await asyncio.sleep(0)
        return cancellation_started

    async def test_pause_clears_both_channels_but_does_not_save(self):
        controller = SessionHarness.create(seed=9)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )

        await controller.pause()

        self.assertEqual(controller.clear_calls, [None])
        self.assertEqual(controller.store.list(), [])
        self.assertEqual(controller.to_state().status, SessionStatus.PAUSED)

    async def test_disconnect_invalidates_a_replay_prepared_while_idle(self):
        controller = SessionHarness.create(seed=901)
        self.addAsyncCleanup(controller.close)
        bundle = make_replay_bundle([0], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)
        prepared = await controller.prepare_replay(bundle.manifest.replay_id)
        generation = controller.routing_generation

        await controller.on_disconnect()

        self.assertGreater(controller.routing_generation, generation)
        with self.assertRaisesRegex(RuntimeError, "changed"):
            await controller.start_prepared_replay(prepared)
        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)

    async def test_idle_stop_invalidates_an_already_prepared_replay(self):
        controller = SessionHarness.create(seed=902)
        self.addAsyncCleanup(controller.close)
        bundle = make_replay_bundle([0], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)
        prepared = await controller.prepare_replay(bundle.manifest.replay_id)
        generation = controller.routing_generation

        await controller.stop()

        self.assertGreater(controller.routing_generation, generation)
        with self.assertRaisesRegex(RuntimeError, "changed"):
            await controller.start_prepared_replay(prepared)
        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)

    async def test_pause_clear_failure_blocks_output_until_pause_retries(self):
        controller = SessionHarness.create(seed=22)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )
        controller.game_loop.clear_failures_remaining = 1

        with self.assertRaisesRegex(RuntimeError, "clear"):
            await controller.pause()

        self.assertEqual(controller.to_state().status, SessionStatus.FINISHING)
        with self.assertRaisesRegex(RuntimeError, "clear"):
            await controller.resume()
        await controller.pause()
        await controller.resume()
        self.assertEqual(controller.clear_calls, [None, None])
        self.assertEqual(controller.to_state().status, SessionStatus.RUNNING)

    async def test_false_live_clear_result_keeps_transition_pending(self):
        controller = SessionHarness.create(seed=221)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )
        clear_output = controller.game_loop.clear_output
        clear_attempts = 0

        async def false_once(channel=None):
            nonlocal clear_attempts
            clear_attempts += 1
            if clear_attempts == 1:
                controller.game_loop.clear_calls.append(channel)
                return [], [
                    {
                        "action": {"op": "stop"},
                        "reason": "injected false clear",
                        "sent": False,
                    }
                ]
            return await clear_output(channel)

        controller.game_loop.clear_output = false_once

        with self.assertRaisesRegex(RuntimeError, "clear"):
            await controller.pause()

        self.assertEqual(controller.to_state().status, SessionStatus.FINISHING)
        await controller.pause()
        self.assertEqual(controller.to_state().status, SessionStatus.PAUSED)
        self.assertEqual(controller.clear_calls, [None, None])

    async def test_cancelled_pause_before_quiesce_is_retryable(self):
        controller = SessionHarness.create(seed=33)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )
        cancellation_started = await self._install_slow_cancel_watcher(
            controller, "A"
        )

        pause = asyncio.create_task(controller.pause())
        await asyncio.wait_for(cancellation_started.wait(), timeout=0.2)
        pause.cancel()
        result = await asyncio.gather(pause, return_exceptions=True)

        self.assertIsInstance(result[0], asyncio.CancelledError)
        self.assertEqual(controller.to_state().status, SessionStatus.FINISHING)
        self.assertEqual(controller.clear_calls, [])
        cycle_count = len(controller.game_loop.requested_cycle_actions)

        await controller.pause()
        controller.clock.advance(10000)
        await asyncio.sleep(0)

        self.assertEqual(controller.clear_calls, [None])
        self.assertEqual(controller.game_loop.safety.current["A"], 0)
        self.assertEqual(
            len(controller.game_loop.requested_cycle_actions), cycle_count
        )

    async def test_cancel_during_runner_quiesce_clears_after_worker_terminal(self):
        controller = SessionHarness.create(seed=35)
        self.addAsyncCleanup(controller.close)
        execute_actions = controller.game_loop.execute_actions
        second_cycle_started = asyncio.Event()
        cycle_calls = 0

        async def cancellation_aware_execute(actions):
            nonlocal cycle_calls
            if any(action.get("op") == "pulse_cycle" for action in actions):
                cycle_calls += 1
                if cycle_calls == 2:
                    second_cycle_started.set()
                    try:
                        await asyncio.Future()
                    except asyncio.CancelledError:
                        await execute_actions(actions)
                        raise
            return await execute_actions(actions)

        controller.game_loop.execute_actions = cancellation_aware_execute
        await controller.start_live()
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )
        remaining = controller.clock.next_remaining_ms
        self.assertIsNotNone(remaining)
        controller.clock.advance(remaining)
        await asyncio.wait_for(second_cycle_started.wait(), timeout=0.2)
        runner = controller.runners["A"]
        await runner._lock.acquire()
        pause_started = asyncio.Event()
        runner_pause = runner.pause

        async def signaled_pause(*, reason):
            pause_started.set()
            await runner_pause(reason=reason)

        runner.pause = signaled_pause
        pause = asyncio.create_task(controller.pause())
        await asyncio.wait_for(pause_started.wait(), timeout=0.2)
        pause.cancel()
        for _ in range(10):
            await asyncio.sleep(0)
            if controller.clear_calls:
                break
        runner._lock.release()
        result = await asyncio.gather(pause, return_exceptions=True)

        self.assertIsInstance(result[0], asyncio.CancelledError)
        self.assertEqual(controller.to_state().status, SessionStatus.PAUSED)
        self.assertEqual(
            controller.game_loop.operation_log,
            ["cycle:A", "cycle:A", "clear:*"],
        )
        self.assertEqual(controller.game_loop.safety.current["A"], 0)

        await controller.pause()

        self.assertEqual(controller.clear_calls, [None])

    async def test_cancelled_replacement_disconnect_settlement_retries_on_stop(self):
        controller = SessionHarness.create(seed=34)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        channel_watcher = controller._runner_watchers["A"]
        channel_watcher.cancel()
        await asyncio.gather(channel_watcher, return_exceptions=True)
        cancellation_started = await self._install_slow_cancel_watcher(
            controller, "B"
        )
        controller.game_loop.disconnect_on_cycle = 1
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )
        controller.game_loop.disconnect_on_cycle = None

        replacement = asyncio.create_task(
            controller.process_live_turn(
                [{"op": "hold_strength", "channel": "A", "value": 21}]
            )
        )
        await asyncio.wait_for(cancellation_started.wait(), timeout=0.2)
        replacement.cancel()
        result = await asyncio.gather(replacement, return_exceptions=True)

        self.assertIsInstance(result[0], asyncio.CancelledError)
        self.assertEqual(controller.to_state().status, SessionStatus.FINISHING)
        self.assertEqual(controller.clear_calls, [])

        await controller.stop()

        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)
        self.assertEqual(controller.clear_calls, [None])

    async def test_finish_clear_failure_can_retry_finish_without_early_save(self):
        controller = SessionHarness.create(seed=23)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        controller.game_loop.clear_failures_remaining = 1

        with self.assertRaisesRegex(RuntimeError, "clear"):
            await controller.finish()

        self.assertEqual(controller.to_state().status, SessionStatus.FINISHING)
        self.assertEqual(controller.store.list(), [])
        summary = await controller.finish()
        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)
        self.assertEqual(
            [item.replay_id for item in controller.store.list()],
            [summary.replay_id],
        )
        self.assertEqual(controller.clear_calls, [None, None])

    async def test_finish_returns_in_memory_summary_without_second_store_read(self):
        controller = SessionHarness.create(seed=231)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.complete_next_cycle("A")

        with patch.object(
            controller.store,
            "summary",
            side_effect=AssertionError("finish must not reload the saved archive"),
        ):
            summary = await controller.finish()

        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)
        saved = controller.store.load(summary.replay_id)
        self.assertEqual(summary.cycle_count, len(saved.timeline.cycles))
        self.assertEqual(summary.title, "回放 " + summary.replay_id[:8])

    async def test_cancelled_finish_waits_for_stalled_save_then_finalizes(self):
        controller = SessionHarness.create(seed=232)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        original_save = controller.store.save
        save_started = threading.Event()
        save_release = threading.Event()

        def stalled_save(*args, **kwargs):
            save_started.set()
            save_release.wait(0.5)
            return original_save(*args, **kwargs)

        with patch.object(controller.store, "save", side_effect=stalled_save):
            finishing = asyncio.create_task(controller.finish())
            self.assertTrue(await asyncio.to_thread(save_started.wait, 0.2))
            finishing.cancel()
            await asyncio.sleep(0)

            self.assertFalse(finishing.done())
            self.assertEqual(
                controller.to_state().status, SessionStatus.FINISHING
            )
            save_release.set()
            result = await asyncio.gather(finishing, return_exceptions=True)

        self.assertIsInstance(result[0], asyncio.CancelledError)
        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)
        self.assertEqual(len(controller.store.list()), 1)
        self.assertFalse(controller._store_io_tasks)

    async def test_stop_retries_clear_after_failed_finish_before_idle(self):
        controller = SessionHarness.create(seed=24)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        controller.game_loop.clear_failures_remaining = 2
        with self.assertRaisesRegex(RuntimeError, "clear"):
            await controller.finish()

        with self.assertRaisesRegex(RuntimeError, "clear"):
            await controller.stop()
        self.assertEqual(controller.to_state().status, SessionStatus.FINISHING)
        await controller.stop()

        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)
        self.assertEqual(controller.clear_calls, [None, None, None])
        self.assertEqual(controller.store.list(), [])

    async def test_mid_cycle_pause_round_trips_replay_prefix(self):
        controller = SessionHarness.create(seed=76)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.begin_partial_cycle("A")
        controller.clock.advance(150)
        await controller.pause(manual_elapsed_ms=2000)
        finished = await controller.finish()
        bundle = controller.store.load(finished.replay_id)
        first = bundle.timeline.cycles[0]
        self.assertFalse(first.completed)
        self.assertEqual(first.interrupted_after_ms, 150)
        self.assertTrue(bundle.timeline.records_interruptions)
        replay = ReplayHarness(bundle.timeline.cycles)
        self.addAsyncCleanup(replay.close)
        await replay.player.start()
        await replay.player.wait()
        self.assertEqual(replay.executor.requested_cycle_actions[0]["_replay_prefix_ms"], 100)
        self.assertTrue(replay.player.adjusted)

    async def test_finish_saves_generated_gaps_without_manual_pause_time(self):
        controller = SessionHarness.create(seed=9)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.complete_cycles("A", gap_tenths=[0, 7, 20])
        await controller.pause(manual_elapsed_ms=600000)
        await controller.resume()

        summary = await controller.finish()

        timeline = controller.store.load(summary.replay_id).timeline
        self.assertEqual([cycle.gap_tenths for cycle in timeline.cycles if cycle.completed], [0, 7, 20])
        self.assertTrue(
            all(cycle.active_start_offset_ms < 600000 for cycle in timeline.cycles)
        )
        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)

    async def test_archive_offsets_exclude_pause_time_exactly(self):
        controller = SessionHarness.create(seed=42)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.complete_cycles("A", gap_tenths=[0, 7])
        await controller.pause(manual_elapsed_ms=600000)
        await controller.resume()
        await controller.complete_next_cycle("A")

        summary = await controller.finish()
        cycles = controller.store.load(summary.replay_id).timeline.cycles

        self.assertEqual(
            [cycle.active_start_offset_ms for cycle in cycles if cycle.completed],
            [0, 200, 540],
        )

    async def test_disconnect_pauses_and_resume_starts_complete_cycle(self):
        controller = SessionHarness.create(seed=10)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.begin_partial_cycle("A")
        old_runner = controller.runners["A"]

        await controller.on_disconnect()
        await controller.resume()

        self.assertIsNot(controller.runners["A"], old_runner)
        self.assertEqual(controller.last_cycle_started_at_frame, 0)
        self.assertEqual(controller.store.list(), [])

    async def test_resume_reuses_cycle_rng_progress_without_duplicate_records(self):
        controller = SessionHarness.create(seed=18)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )
        controller.gap_rngs["A"].feed([7, 20])
        await controller.complete_next_cycle("A")
        await controller.pause()
        await controller.resume()
        await controller.complete_next_cycle("A")

        summary = await controller.finish()

        cycles = controller.store.load(summary.replay_id).timeline.cycles
        self.assertEqual([cycle.gap_tenths for cycle in cycles if cycle.completed], [7, 20])
        self.assertEqual(controller.gap_rngs["A"].calls, 2)
        self.assertEqual(
            len({(cycle.channel, cycle.cycle_index) for cycle in cycles}),
            len(cycles),
        )

    async def test_duplicate_callback_delivery_upserts_one_archive_record(self):
        controller = SessionHarness.create(seed=20)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )
        controller.gap_rngs["A"].feed([7])
        await controller.complete_next_cycle("A")

        controller.redeliver_latest_cycle("A")
        summary = await controller.finish()

        cycles = controller.store.load(summary.replay_id).timeline.cycles
        self.assertEqual(len([cycle for cycle in cycles if cycle.completed]), 1)
        self.assertEqual(cycles[0].gap_tenths, 7)

    async def test_repeated_pause_and_disconnect_do_not_repeat_clear_or_save(self):
        controller = SessionHarness.create(seed=11)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )

        await controller.pause()
        await controller.pause()
        await controller.on_disconnect()

        self.assertEqual(controller.clear_calls, [None])
        self.assertEqual(controller.store.list(), [])

    async def test_resume_does_not_bypass_existing_emergency_stop(self):
        controller = SessionHarness.create(seed=17)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )
        await controller.pause()
        controller.game_loop.safety.estop_active = True

        with self.assertRaisesRegex(RuntimeError, "emergency stop"):
            await controller.resume()
        with self.assertRaisesRegex(RuntimeError, "emergency stop"):
            await controller.start_live()

        self.assertEqual(controller.to_state().status, SessionStatus.PAUSED)
        self.assertEqual(controller.clear_calls, [None])

    async def test_pause_clears_during_an_in_flight_initial_submission(self):
        controller = SessionHarness.create(seed=21)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        execute_actions = controller.game_loop.execute_actions
        cycle_started = asyncio.Event()
        release_cycle = asyncio.Event()

        async def execute_with_blocked_cycle(actions):
            if any(action.get("op") == "pulse_cycle" for action in actions):
                cycle_started.set()
                await release_cycle.wait()
            return await execute_actions(actions)

        controller.game_loop.execute_actions = execute_with_blocked_cycle
        turn = asyncio.create_task(
            controller.process_live_turn(
                [{"op": "hold_strength", "channel": "A", "value": 20}]
            )
        )
        await asyncio.wait_for(cycle_started.wait(), timeout=0.2)
        pause = asyncio.create_task(controller.pause())
        try:
            for _ in range(20):
                if controller.clear_calls:
                    break
                await asyncio.sleep(0)
            self.assertEqual(controller.clear_calls, [None])
        finally:
            release_cycle.set()
            await asyncio.gather(turn, pause, return_exceptions=True)

    async def test_runner_disconnect_escalates_to_session_pause_and_clear(self):
        controller = SessionHarness.create(seed=12)
        self.addAsyncCleanup(controller.close)
        controller.game_loop.disconnect_on_cycle = 1
        await controller.start_live()

        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )
        for _ in range(20):
            if controller.to_state().status is SessionStatus.PAUSED:
                break
            await asyncio.sleep(0)

        self.assertEqual(controller.to_state().status, SessionStatus.PAUSED)
        self.assertEqual(controller.clear_calls, [None])
        self.assertEqual(controller.store.list(), [])

    async def test_runner_executor_failure_clears_only_failed_channel(self):
        controller = SessionHarness.create(seed=16)
        self.addAsyncCleanup(controller.close)
        controller.game_loop.fail_on_cycle = 1
        await controller.start_live()

        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )
        for _ in range(20):
            if controller.clear_calls:
                break
            await asyncio.sleep(0)

        self.assertEqual(controller.clear_calls, ["A"])
        self.assertEqual(controller.to_state().status, SessionStatus.RUNNING)
        self.assertEqual(controller.store.list(), [])

    async def test_replacement_cannot_cancel_pending_failed_runner_clear(self):
        controller = SessionHarness.create(seed=25)
        self.addAsyncCleanup(controller.close)
        controller.game_loop.fail_on_cycle = 1
        await controller.start_live()
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )
        controller.game_loop.fail_on_cycle = None
        self.assertEqual(controller.game_loop.operation_log, [])

        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 21}]
        )

        self.assertEqual(controller.game_loop.operation_log, ["clear:A", "cycle:A"])

    async def test_replacement_cannot_cancel_pending_disconnect_pause(self):
        controller = SessionHarness.create(seed=26)
        self.addAsyncCleanup(controller.close)
        controller.game_loop.disconnect_on_cycle = 1
        await controller.start_live()
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )
        controller.game_loop.disconnect_on_cycle = None
        self.assertEqual(controller.game_loop.operation_log, [])

        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 21}]
        )

        self.assertEqual(controller.to_state().status, SessionStatus.PAUSED)
        self.assertEqual(controller.game_loop.operation_log, ["clear:*"])
        self.assertEqual(controller.game_loop.requested_cycle_actions, [])

    async def test_replacement_runner_waits_for_failed_channel_clear(self):
        controller = SessionHarness.create(seed=19)
        self.addAsyncCleanup(controller.close)
        controller.game_loop.fail_on_cycle = 1
        controller.game_loop.block_channel_clear = True
        await controller.start_live()
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "A", "value": 20}]
        )
        await asyncio.wait_for(controller.game_loop.clear_started.wait(), timeout=0.2)

        replacement = asyncio.create_task(
            controller.process_live_turn(
                [{"op": "hold_strength", "channel": "A", "value": 21}]
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)

        self.assertFalse(replacement.done())
        self.assertEqual(controller.game_loop.requested_cycle_actions, [])
        controller.game_loop.release_clear.set()
        await asyncio.wait_for(replacement, timeout=0.2)
        self.assertEqual(
            [action["channel"] for action in controller.game_loop.requested_cycle_actions],
            ["A"],
        )

    async def test_plot_stop_clears_only_requested_channel_immediately(self):
        controller = SessionHarness.create(seed=13)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()
        await controller.process_live_turn(
            [{"op": "hold_strength", "channel": "B", "value": 20}]
        )

        await controller.process_live_turn([{"op": "clear", "channel": "B"}])

        self.assertEqual(controller.clear_calls, ["B"])
        self.assertEqual(controller.to_state().status, SessionStatus.RUNNING)

    async def test_replay_resume_keeps_completion_tracking(self):
        controller = SessionHarness.create(seed=14)
        self.addAsyncCleanup(controller.close)
        bundle = make_replay_bundle([0, 0], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)
        await controller.start_replay(bundle.manifest.replay_id)
        for _ in range(20):
            if controller.player is not None and controller.player.cursor == 1:
                break
            await asyncio.sleep(0)

        await controller.pause()
        await controller.resume(cursor=1)
        for _ in range(40):
            if controller.to_state().status is SessionStatus.IDLE:
                break
            remaining = controller.clock.next_remaining_ms
            if remaining is not None:
                controller.clock.advance(remaining)
            await asyncio.sleep(0)

        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)
        self.assertEqual(len(controller.store.list()), 1)

    async def test_replay_state_exposes_redacted_channel_playback(self):
        controller = SessionHarness.create(seed=41)
        self.addAsyncCleanup(controller.close)
        bundle = make_replay_bundle([5], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)

        state = await controller.start_replay(bundle.manifest.replay_id)
        for _ in range(20):
            state = controller.to_state()
            if state.channels["A"].phase == "cycle":
                break
            await asyncio.sleep(0)

        channel = state.channels["A"]
        self.assertEqual(channel.phase, "cycle")
        self.assertEqual(channel.pattern, "呼吸")
        self.assertEqual(channel.strength, 20)
        self.assertEqual(channel.cycle_index, bundle.timeline.cycles[0].cycle_index)
        self.assertIsNone(channel.next_cycle_start_ms)
        self.assertNotIn("waveform_hash", state.to_dict()["channels"]["A"])

        await controller.pause()
        paused = controller.to_state().channels["A"]
        self.assertEqual(paused.phase, "paused")
        self.assertIsNone(paused.pattern)
        self.assertEqual(paused.strength, 0)

    async def test_legacy_replay_is_adjusted_when_provenance_cannot_be_confirmed(self):
        controller = SessionHarness.create(seed=141)
        self.addAsyncCleanup(controller.close)
        bundle = make_replay_bundle([20], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)

        state = await controller.start_replay(bundle.manifest.replay_id)

        self.assertTrue(state.adjusted)

    async def test_replay_provenance_mismatch_is_adjusted(self):
        controller = SessionHarness.create(seed=142)
        self.addAsyncCleanup(controller.close)
        controller._manifest_metadata.update(
            {"app_fingerprint": "current-app", "dlc_fingerprint": "current-dlc"}
        )
        bundle = make_replay_bundle([20], "completed")
        manifest = replace(
            bundle.manifest,
            app_fingerprint="current-app",
            dlc_fingerprint="archived-dlc",
        )
        controller.store.save(manifest, bundle.timeline)

        state = await controller.start_replay(manifest.replay_id)

        self.assertTrue(state.adjusted)

    async def test_failed_replay_setup_leaves_idle_state_without_adjustment(self):
        controller = SessionHarness.create(seed=143)
        self.addAsyncCleanup(controller.close)
        bundle = make_replay_bundle([20], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)

        with patch.object(
            controller.controller,
            "_set_player_output_generations",
            side_effect=ValueError("setup failed"),
        ), self.assertRaisesRegex(ValueError, "setup failed"):
            await controller.start_replay(bundle.manifest.replay_id)

        state = controller.to_state()
        self.assertEqual(state.status, SessionStatus.IDLE)
        self.assertFalse(state.adjusted)

    async def test_matching_replay_provenance_remains_exact(self):
        controller = SessionHarness.create(seed=144)
        self.addAsyncCleanup(controller.close)
        controller._manifest_metadata.update(
            {"app_fingerprint": "current-app", "dlc_fingerprint": "current-dlc"}
        )
        bundle = make_replay_bundle([20], "completed")
        manifest = replace(
            bundle.manifest,
            app_fingerprint="current-app",
            dlc_fingerprint="current-dlc",
        )
        controller.store.save(manifest, bundle.timeline)

        state = await controller.start_replay(manifest.replay_id)

        self.assertFalse(state.adjusted)

    async def test_empty_replay_clears_then_returns_controller_to_idle(self):
        controller = SessionHarness.create(seed=27)
        self.addAsyncCleanup(controller.close)
        bundle = make_replay_bundle([], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)

        await controller.start_replay(bundle.manifest.replay_id)
        for _ in range(20):
            if controller.to_state().status is SessionStatus.IDLE:
                break
            await asyncio.sleep(0)

        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)
        self.assertEqual(controller.clear_calls, [None])

    async def test_capped_replay_result_survives_the_return_to_idle(self):
        controller = SessionHarness.create(seed=31)
        self.addAsyncCleanup(controller.close)
        controller.game_loop.caps["A"] = 5
        bundle = make_replay_bundle([0], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)
        await controller.start_replay(bundle.manifest.replay_id)
        for _ in range(30):
            if controller.to_state().status is SessionStatus.IDLE:
                break
            remaining = controller.clock.next_remaining_ms
            if remaining is not None:
                controller.clock.advance(remaining)
            await asyncio.sleep(0)
        result = controller.to_state().to_dict()
        self.assertEqual(result["status"], "idle")
        self.assertEqual(result["last_replay"], {
            "replay_id": bundle.manifest.replay_id, "outcome": "completed", "adjusted": True,
        })

    async def test_start_replay_rejects_none_cursor_before_output(self):
        controller = SessionHarness.create(seed=36)
        self.addAsyncCleanup(controller.close)
        bundle = make_replay_bundle([0], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)

        result = await asyncio.gather(
            controller.start_replay(bundle.manifest.replay_id, cursor=None),
            return_exceptions=True,
        )
        await asyncio.sleep(0)

        self.assertEqual(controller.game_loop.requested_cycle_actions, [])
        self.assertIsInstance(result[0], ValueError)
        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)

    async def test_replay_resume_at_end_replaces_completion_tracking(self):
        controller = SessionHarness.create(seed=28)
        self.addAsyncCleanup(controller.close)
        bundle = make_replay_bundle([0, 0], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)
        await controller.start_replay(bundle.manifest.replay_id)
        for _ in range(20):
            if controller.player is not None and controller.player.cursor == 1:
                break
            await asyncio.sleep(0)
        await controller.pause()

        await controller.resume(cursor=2)
        for _ in range(20):
            if controller.to_state().status is SessionStatus.IDLE:
                break
            await asyncio.sleep(0)

        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)
        self.assertEqual(controller.clear_calls, [None, None])

    async def test_resume_in_completion_watcher_window_is_idempotent(self):
        controller = SessionHarness.create(seed=32)
        self.addAsyncCleanup(controller.close)
        bundle = make_replay_bundle([0], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)
        await controller.start_replay(bundle.manifest.replay_id)
        player = controller.player
        self.assertIsNotNone(player)

        await controller._lock.acquire()
        try:
            resume = asyncio.create_task(controller.resume(cursor=0))
            await asyncio.sleep(0)
            for _ in range(20):
                remaining = controller.clock.next_remaining_ms
                if remaining is not None:
                    controller.clock.advance(remaining)
                await asyncio.sleep(0)
                if player is not None and not player.running:
                    break
            self.assertIsNotNone(player)
            self.assertFalse(player.running)
            self.assertEqual(len(controller.game_loop.requested_cycle_actions), 1)
        finally:
            controller._lock.release()

        await asyncio.wait_for(resume, timeout=0.2)
        for _ in range(20):
            if controller.to_state().status is SessionStatus.IDLE:
                break
            await asyncio.sleep(0)

        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)
        self.assertFalse(player.running)
        self.assertEqual(len(controller.game_loop.requested_cycle_actions), 1)

    async def test_running_controller_still_validates_replay_cursor(self):
        controller = SessionHarness.create(seed=29)
        self.addAsyncCleanup(controller.close)
        bundle = make_replay_bundle([0, 0], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)
        await controller.start_replay(bundle.manifest.replay_id)

        with self.assertRaisesRegex(ValueError, "cursor"):
            await controller.resume(cursor=3)

    async def test_running_live_controller_rejects_replay_cursor(self):
        controller = SessionHarness.create(seed=30)
        self.addAsyncCleanup(controller.close)
        await controller.start_live()

        with self.assertRaisesRegex(ValueError, "cursor"):
            await controller.resume(cursor=0)

    async def test_replay_executor_failure_returns_to_paused_after_clear(self):
        controller = SessionHarness.create(seed=15)
        self.addAsyncCleanup(controller.close)
        bundle = make_replay_bundle([0], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)
        controller.game_loop.fail_on_cycle = 1

        await controller.start_replay(bundle.manifest.replay_id)
        for _ in range(20):
            if controller.to_state().status is SessionStatus.PAUSED:
                break
            await asyncio.sleep(0)

        self.assertEqual(controller.to_state().status, SessionStatus.PAUSED)
        self.assertEqual(controller.clear_calls, [None])
        self.assertEqual(len(controller.store.list()), 1)

    async def test_replay_stop_retries_failed_clear_before_idle(self):
        controller = SessionHarness.create(seed=31)
        self.addAsyncCleanup(controller.close)
        bundle = make_replay_bundle([0], "completed")
        controller.store.save(bundle.manifest, bundle.timeline)
        controller.game_loop.fail_on_cycle = 1
        controller.game_loop.clear_failures_remaining = 2
        await controller.start_replay(bundle.manifest.replay_id)
        for _ in range(20):
            if controller.to_state().status is SessionStatus.FINISHING:
                break
            await asyncio.sleep(0)

        with self.assertRaisesRegex(RuntimeError, "clear"):
            await controller.stop()
        self.assertEqual(controller.to_state().status, SessionStatus.FINISHING)
        await controller.stop()

        self.assertEqual(controller.to_state().status, SessionStatus.IDLE)
        self.assertEqual(controller.clear_calls, [None, None, None])


if __name__ == "__main__":
    unittest.main()
