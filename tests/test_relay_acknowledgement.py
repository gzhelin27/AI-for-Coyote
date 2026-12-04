"""V4 one-shot completion must precede dependent strength/waveform commands."""

import asyncio
import json
from pathlib import Path
import tempfile
import unittest

from backend.device_ops import DeviceOps
from backend.relay_client import RelayClient
from tests.test_game_loop_timeline import make_game_loop_for_test


class TickPhone:
    """Offline APP seam: operation types have separate tick queues in V4."""

    def __init__(self, relay):
        self.relay = relay
        self.sent = []
        self.queued = []
        self.strength = 0
        self.waveform_strengths = []
        self.auto_clear_ack = True

    async def send(self, raw):
        frame = json.loads(raw)
        self.sent.append(frame)
        if frame['data']['m'] == 'device.op.clear':
            self.queued.clear()
            if self.auto_clear_ack:
                self.respond(frame, {})
        else:
            self.queued.append(frame)

    def respond(self, frame, result=None, error=None, client='phone'):
        response = {'t': 'resp', 'reqId': frame['data']['reqId']}
        if error is not None:
            response['error'] = error
        else:
            response['result'] = result
        self.relay._handle_frame({'type': 'message', 'clientId': client, 'data': response})

    def tick(self):
        queued, self.queued = self.queued, []
        # The protocol does not promise ordering across different task types.
        for kind in (3, 7, 0):
            for frame in queued:
                data = frame['data']['data']
                if data['t'] != kind:
                    continue
                if kind == 3:
                    self.strength = max(0, self.strength + data['v'])
                elif kind == 7:
                    self.strength = 0
                else:
                    self.waveform_strengths.append(self.strength)
                self.respond(frame, {'type': kind, 'reason': 'completed',
                                     'slotId': data['s'], 'channel': data['c']})


class RelayAcknowledgementTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.relay = RelayClient('ws://offline.invalid')
        self.relay.clients['phone'] = {'devices': [{'slotId': 'slot'}]}
        self.phone = TickPhone(self.relay)
        self.relay.ws = self.phone
        self.ops = DeviceOps()

    async def pending_send(self, frame):
        task = asyncio.create_task(self.relay.send_frame(frame))
        self.addAsyncCleanup(self.cancel_task, task)
        await asyncio.sleep(0)
        return task

    @staticmethod
    async def cancel_task(task):
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    async def test_reset_then_add_cannot_be_reordered_into_zero_by_phone_tick(self):
        async def activate():
            self.assertTrue(await self.relay.send_frame(self.ops.clear('phone', 'slot', 0)))
            self.assertTrue(await self.relay.send_frame(self.ops.reset_intensity('phone', 'slot', 0)))
            self.assertTrue(await self.relay.send_frame(self.ops.add_strength('phone', 'slot', 0, 10)))
            self.assertTrue(await self.relay.send_frame(self.ops.pulse('phone', 'slot', 0, ['00'], 100)))

        task = asyncio.create_task(activate())
        self.addAsyncCleanup(self.cancel_task, task)
        for _ in range(30):
            await asyncio.sleep(0)
            self.phone.tick()
            if task.done():
                break
        self.assertTrue(task.done())
        await task
        self.assertEqual(self.phone.strength, 10)
        self.assertEqual(self.phone.waveform_strengths, [10])

    async def test_strength_send_waits_for_matching_completed_response(self):
        frame = self.ops.add_strength('phone', 'slot', 0, 10)
        task = await self.pending_send(frame)
        self.assertFalse(task.done(), 'socket send is not APP completion')
        self.phone.tick()
        self.assertTrue(await task)

    async def test_other_client_response_cannot_confirm_strength(self):
        self.relay.clients['other'] = {'devices': [{'slotId': 'slot'}]}
        frame = self.ops.add_strength('phone', 'slot', 0, 10)
        task = await self.pending_send(frame)
        self.phone.respond(frame, {'type': 3, 'reason': 'completed'}, client='other')
        await asyncio.sleep(0)
        self.assertFalse(task.done())
        self.phone.tick()
        self.assertTrue(await task)

    async def test_rpc_error_is_not_success(self):
        frame = self.ops.add_strength('phone', 'slot', 0, 10)
        task = await self.pending_send(frame)
        self.phone.respond(frame, error='invalid_operate')
        self.assertFalse(await task)

    async def test_cancelled_or_replaced_operation_is_not_completed(self):
        for reason in ('cleared', 'replaced', 'cancelled'):
            with self.subTest(reason=reason):
                frame = self.ops.add_strength('phone', 'slot', 0, 10)
                task = await self.pending_send(frame)
                self.phone.respond(frame, {'type': 3, 'reason': reason})
                self.assertFalse(await task)

    async def test_waveform_submission_does_not_wait_for_cycle_completion(self):
        frame = self.ops.pulse('phone', 'slot', 0, ['00'], 10000)
        self.assertTrue(await asyncio.wait_for(self.relay.send_frame(frame), 0.1))
        self.assertEqual(len(self.phone.queued), 1)

    async def test_disconnect_releases_waiting_sender_as_failure(self):
        frame = self.ops.add_strength('phone', 'slot', 0, 10)
        task = await self.pending_send(frame)
        self.relay._handle_frame({'type': 'client_disconnected', 'clientId': 'phone'})
        self.assertFalse(await asyncio.wait_for(task, 0.1))

    async def test_replacement_target_blocks_old_owner_and_ordinary_frames(self):
        def snapshot(*slots):
            self.relay._handle_frame({'type': 'message', 'clientId': 'phone', 'data': {
                't': 'ev', 'ev': 'devices.snapshot',
                'devices': [{'slotId': slot} for slot in slots],
            }})

        harness = make_game_loop_for_test(Path(self.enterContext(tempfile.TemporaryDirectory())))
        harness.loop.relay = self.relay
        harness.safety.dry_run = False
        self.relay.on_output_target_lost = harness.loop.require_output_clear
        snapshot('slot', 'replacement')
        owner = harness.loop.begin_timeline_output(('A',))
        snapshot('replacement', 'slot')
        self.assertEqual(self.relay.get_slot_id(), 'slot')
        snapshot('replacement')
        self.assertTrue(harness.loop.output_coordinator.pending('A').clear_required)
        self.assertFalse(await self.relay.send_frame(
            self.ops.pulse('phone', 'replacement', 0, ['00'], 100)))
        executed, dropped = await harness.loop.execute_timeline_actions(
            [{'op': 'hold_strength', 'channel': 'A', 'value': 8}], owner)
        self.assertFalse(executed)
        self.assertTrue(dropped)
        self.assertEqual(self.phone.sent, [])

    async def test_target_change_after_receipt_queued_cannot_confirm_old_clear(self):
        self.relay._refresh_output_target()
        self.phone.auto_clear_ack = False
        frame = self.ops.clear("phone", "slot", 0)
        task = await self.pending_send(frame)
        self.phone.respond(frame, {})
        self.relay._handle_frame({"type": "message", "clientId": "phone", "data": {
            "t": "ev", "ev": "devices.snapshot", "devices": [{"slotId": "replacement"}],
        }})
        self.assertFalse(await task)

    async def test_device_reappearance_notifies_the_app_to_retry_clear(self):
        seen = []

        async def on_event(event, payload):
            seen.append((event, payload.get("target_generation")))

        self.relay.on_event = on_event
        for devices in ([{"slotId": "slot"}], [], [{"slotId": "slot"}]):
            self.relay._handle_frame({"type": "message", "clientId": "phone", "data": {
                "t": "ev", "ev": "devices.snapshot", "devices": devices,
            }})
            await asyncio.sleep(0)
        self.assertEqual(seen, [
            ("output_target_ready", 0), ("output_target_lost", None), ("output_target_ready", 1),
        ])

    async def test_clear_must_be_acknowledged_before_returning_success(self):
        self.phone.auto_clear_ack = False
        frame = self.ops.clear('phone', 'slot', 0)
        task = await self.pending_send(frame)
        self.assertFalse(task.done())
        self.phone.respond(frame, {})
        self.assertTrue(await task)

    async def test_timeout_fails_and_removes_pending_request(self):
        self.relay.rpc_timeout_s = 0.01
        frame = self.ops.add_strength('phone', 'slot', 0, 10)
        self.assertFalse(await self.relay.send_frame(frame))
        self.assertEqual(self.relay._pending_requests, {})
        self.phone.tick()  # A late response must not revive a completed sender.

    async def test_cancellation_removes_waiter_without_consuming_later_request(self):
        first = self.ops.add_strength('phone', 'slot', 0, 10)
        task = await self.pending_send(first)
        await self.cancel_task(task)
        self.assertEqual(self.relay._pending_requests, {})
        second = self.ops.reset_intensity('phone', 'slot', 0)
        task = await self.pending_send(second)
        self.phone.tick()
        self.assertTrue(await task)
        self.assertEqual(self.phone.strength, 0)

    async def test_wrong_operation_or_slot_cannot_confirm_strength(self):
        for result in ({'type': 7, 'reason': 'completed'},
                       {'type': 3, 'reason': 'completed', 'slotId': 'wrong'},
                       {'type': 3, 'reason': 'completed', 'channel': 1},
                       {}):
            with self.subTest(result=result):
                frame = self.ops.add_strength('phone', 'slot', 0, 10)
                task = await self.pending_send(frame)
                self.phone.respond(frame, result)
                self.assertFalse(await task)

    async def test_real_game_loop_clear_hold_pulse_reaches_phone_at_bounded_strength(self):
        root = self.enterContext(tempfile.TemporaryDirectory())
        harness = make_game_loop_for_test(Path(root))
        harness.loop.relay = self.relay
        harness.safety.dry_run = False
        harness.safety.user_caps['A'] = 8

        task = asyncio.create_task(harness.loop.execute_actions([
            {'op': 'clear', 'channel': 'A'},
            {'op': 'hold_strength', 'channel': 'A', 'value': 10},
            {'op': 'pulse_cycle', 'channel': 'A', 'pattern': '呼吸'},
        ]))
        self.addAsyncCleanup(self.cancel_task, task)
        for _ in range(200):
            await asyncio.sleep(0)
            self.phone.tick()
            if task.done():
                break
        self.assertTrue(task.done())
        executed, dropped = await task
        self.assertFalse(dropped)
        self.assertEqual(len(executed), 3)
        self.assertEqual(harness.safety.current['A'], 8)
        self.assertEqual(self.phone.strength, 8)
        self.assertEqual(self.phone.waveform_strengths, [8])

    async def test_lost_strength_ack_blocks_another_relative_command(self):
        harness = make_game_loop_for_test(Path(self.enterContext(tempfile.TemporaryDirectory())))
        harness.loop.relay = self.relay
        harness.safety.dry_run = False
        self.relay.rpc_timeout_s = 0.01
        actions = [
            {'op': 'hold_strength', 'channel': 'A', 'value': 8},
            {'op': 'pulse_cycle', 'channel': 'A', 'pattern': '呼吸'},
        ]

        _, dropped = await harness.loop.execute_actions(actions)
        self.assertTrue(dropped)
        sent = self.phone.sent[0]
        self.phone.strength += sent['data']['data']['v']
        self.phone.respond(sent, {'type': 3, 'reason': 'completed'})
        self.assertTrue(harness.loop.output_coordinator.pending('A').clear_required)
        before = len(self.phone.sent)
        _, dropped = await harness.loop.execute_actions(actions)
        self.assertTrue(dropped)
        self.assertEqual(len(self.phone.sent), before)

    async def test_replay_event_change_clears_queue_without_zeroing_strength(self):
        harness = make_game_loop_for_test(Path(self.enterContext(tempfile.TemporaryDirectory())))
        loop = harness.loop
        harness.safety.dry_run = True
        owner = loop.begin_timeline_output(("A",))
        _, dropped = await loop.execute_timeline_actions([
            {"op": "hold_strength", "channel": "A", "value": 20},
            {"op": "pulse_cycle", "channel": "A", "pattern": "呼吸"},
        ], owner)
        self.assertFalse(dropped)
        strength = harness.safety.current["A"]
        generation = await loop.clear_replay_prefix("A", owner["A"], keep_strength=True)
        self.assertGreater(strength, 0)
        self.assertEqual(generation, owner["A"])
        self.assertEqual(harness.safety.current["A"], strength)
        self.assertIsNone(loop.output_coordinator.confirmed("A").waveform)

    async def test_malformed_response_id_does_not_disconnect_or_confirm(self):
        frame = self.ops.add_strength('phone', 'slot', 0, 10)
        task = await self.pending_send(frame)
        for bad_id in ([], {}, None, 12):
            self.relay._handle_frame({'type': 'message', 'clientId': 'phone',
                                     'data': {'t': 'resp', 'reqId': bad_id, 'result': {}}})
        self.assertFalse(task.done())
        self.phone.tick()
        self.assertTrue(await task)

    async def test_estop_dispatches_both_resets_without_waiting_for_any_ack(self):
        await self.assert_estop_preempts_ack(helper=False)

    async def test_estop_preempts_automatic_helper_rollback_ack(self):
        await self.assert_estop_preempts_ack(helper=True)

    async def assert_estop_preempts_ack(self, *, helper):
        root = self.enterContext(tempfile.TemporaryDirectory())
        harness = make_game_loop_for_test(Path(root))
        harness.loop.relay = self.relay
        harness.safety.dry_run = False
        self.phone.auto_clear_ack = False
        actions = [{'op': 'hold_strength', 'channel': 'A', 'value': 10}]
        if not helper:
            actions.append({'op': 'pulse_cycle', 'channel': 'A', 'pattern': '呼吸'})
        normal = asyncio.create_task(harness.loop.execute_actions(actions))
        self.addAsyncCleanup(self.cancel_task, normal)
        for _ in range(100):
            await asyncio.sleep(0)
            if any(f['data']['m'] == 'device.op' and f['data']['data']['t'] == 3
                   for f in self.phone.sent):
                break
        self.assertTrue(self.phone.sent)
        stop = asyncio.create_task(harness.loop.estop())
        self.addAsyncCleanup(self.cancel_task, stop)
        for _ in range(200):
            await asyncio.sleep(0)
        resets = {f['data']['data']['c'] for f in self.phone.sent
                  if f['data']['m'] == 'device.op' and f['data']['data']['t'] == 7}
        try:
            self.assertEqual(resets, {0, 1}, 'both channels must clear before any ACK/timeout')
            self.assertFalse(stop.done(), 'unacknowledged clear must not be reported complete')
        finally:
            self.phone.auto_clear_ack = True
            for frame in self.phone.sent:
                if frame['data']['m'] == 'device.op.clear':
                    self.phone.respond(frame, {})
            for _ in range(200):
                self.phone.tick()
                await asyncio.sleep(0)
                if normal.done() and stop.done():
                    break
        self.assertTrue((await stop)['sent'])
        self.assertEqual(self.phone.waveform_strengths, [])
