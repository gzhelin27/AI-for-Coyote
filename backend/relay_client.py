# -*- coding: utf-8 -*-
"""中继客户端：连接 dglab-websocket-server v4，维护配对与设备状态，自动重连。

协议要点（已核对源码）：
- 控制方连 ws://host:9998，收 {"type":"hello","clientId":...}；
- 被控方（DG-LAB 4 APP）用 ?tid=控制方clientId 接入，控制方收 client_attached；
- 控制方下发 {"type":"message","clientId":被控方ID,"data":{RPC}}；
- APP 上行：devices.snapshot（设备列表）、slots.patch（强度/状态）、custom.action（反馈按钮）。
"""
import asyncio
from copy import deepcopy
from enum import Enum, auto
import json
import logging

import websockets

logger = logging.getLogger("ai-for-coyote.relay")


def _deep_merge(base: dict, patch: dict) -> dict:
    for key, value in (patch or {}).items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            _deep_merge(base[key], value)
        else:
            base[key] = value
    return base


class FrameDelivery(Enum):
    NOT_SENT = auto()
    CONFIRMED = auto()
    UNCONFIRMED = auto()


class RelayClient:
    def __init__(
        self,
        url: str,
        reconnect_delay_s: float = 3,
        on_event=None,   # async fn(event: str, payload: dict)
        on_action=None,  # async fn(action: int, client_id: str)
        rpc_timeout_s: float = 5.0,
        on_output_target_lost=None,
    ) -> None:
        self.url = url
        self.reconnect_delay_s = reconnect_delay_s
        self.on_event = on_event
        self.on_action = on_action
        self.on_output_target_lost = on_output_target_lost
        self._selected_target: tuple[str, str] | None = None
        self.output_target_generation = 0
        self._target_transition = False

        self.ws = None
        self.status = "disconnected"      # disconnected/connecting/waiting/paired
        self.controller_id: str | None = None
        self.clients: dict[str, dict] = {}  # clientId -> {devices, props, slotState}
        self.last_error: str = ""
        self.rpc_timeout_s = rpc_timeout_s
        self._pending_requests: dict[tuple[str, str], asyncio.Future] = {}
        self._pending_channels: dict[tuple[str, str], int | None] = {}

    # ---------- 状态 ----------
    def get_slot_id(self, client_id: str | None = None) -> str | None:
        """取设备 slotId（默认优先选有真实设备的被控方）。"""
        if client_id is None:
            cid = self.first_client_id()
        else:
            cid = client_id
        client = self.clients.get(cid or "")
        if not client:
            return None
        devices = client.get("devices") or []
        if self._selected_target and self._selected_target[0] == cid:
            selected = self._selected_target[1]
            if any(device.get("slotId") == selected for device in devices):
                return selected
        return next((device["slotId"] for device in devices if device.get("slotId")), None)

    def first_client_id(self) -> str | None:
        """取第一个被控方 ID；优先选择暴露了设备（有 slotId）的。"""
        if self._selected_target:
            cid, slot = self._selected_target
            if self.get_slot_id(cid) == slot:
                return cid
        for cid in self.clients:
            if self.get_slot_id(cid):
                return cid
        return next(iter(self.clients), None)

    def _refresh_output_target(self) -> bool:
        previous = self._selected_target
        client = self.first_client_id()
        slot = self.get_slot_id(client)
        self._selected_target = (client, slot) if client and slot else None
        if previous is None:
            if self._selected_target is not None:
                asyncio.create_task(self._emit("output_target_ready", {
                    "target_generation": self.output_target_generation,
                }))
            return False
        if previous == self._selected_target:
            return False
        self.output_target_generation += 1
        self._target_transition = True
        self._fail_pending_requests(previous[0])
        if self.on_output_target_lost:
            self.on_output_target_lost()
        return True

    async def _emit_target_loss(self, event: str, payload: dict, generation: int) -> None:
        try:
            await self._emit(event, payload)
        finally:
            if self.output_target_generation == generation:
                self._target_transition = False

    def _publish_device_list_change(self, event: str, data: dict) -> None:
        previous = self._selected_target
        if self._refresh_output_target():
            asyncio.create_task(self._emit_target_loss(
                "output_target_lost", data, self.output_target_generation
            ))
        elif previous is not None or self._selected_target is None:
            asyncio.create_task(self._emit(event, data))

    def to_state(self) -> dict:
        paired = []
        for cid, client in self.clients.items():
            paired.append(
                {
                    "clientId": cid,
                    "slotId": self.get_slot_id(cid),
                    "devices": [
                        {"slotId": d.get("slotId"), "name": d.get("name"),
                         "type": d.get("type")}
                        for d in (client.get("devices") or [])
                    ],
                    "props": client.get("props", {}),
                    "slotState": client.get("slotState", {}),
                }
            )
        return {
            "status": self.status,
            "controller_id": self.controller_id,
            "url": self.url,
            "clients": paired,
            "last_error": self.last_error,
        }

    # ---------- 连接与收发 ----------
    async def run(self) -> None:
        """常驻任务：连接 + 自动重连。"""
        while True:
            try:
                self.status = "connecting"
                async with websockets.connect(
                    self.url, ping_interval=20, ping_timeout=20, open_timeout=10
                ) as ws:
                    self.ws = ws
                    logger.info("已连接中继服务器 %s", self.url)
                    await self._recv_loop(ws)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                logger.warning("中继连接失败/断开: %s，%ss 后重连", exc, self.reconnect_delay_s)
            finally:
                self.ws = None
                self._fail_pending_requests()
                self.status = "disconnected"
                self.clients.clear()
                self.controller_id = None
                self._refresh_output_target()
                await self._emit_target_loss(
                    "disconnected", {"error": self.last_error}, self.output_target_generation
                )
            await asyncio.sleep(self.reconnect_delay_s)

    async def _recv_loop(self, ws) -> None:
        async for raw in ws:
            try:
                frame = json.loads(raw)
            except json.JSONDecodeError:
                continue
            self._handle_frame(frame)

    def _handle_frame(self, frame: dict) -> None:
        ftype = frame.get("type")
        if ftype == "hello":
            self.controller_id = frame.get("clientId")
            self.status = "waiting"
            logger.info("拿到控制方 ID: %s", self.controller_id)
            asyncio.create_task(self._emit("hello", frame))
        elif ftype == "client_attached":
            cid = frame.get("clientId")
            self.clients.setdefault(cid, {"devices": [], "props": {}, "slotState": {}})
            self.status = "paired"
            logger.info("APP 被控方接入: %s", cid)
            asyncio.create_task(self._emit("client_attached", frame))
        elif ftype == "client_disconnected":
            cid = frame.get("clientId")
            self._fail_pending_requests(cid)
            self.clients.pop(cid, None)
            if not self.clients:
                self.status = "waiting"
            logger.info("APP 被控方断开: %s", cid)
            if self._refresh_output_target():
                asyncio.create_task(self._emit_target_loss(
                    "client_disconnected", frame, self.output_target_generation
                ))
            else:
                asyncio.create_task(self._emit("unselected_client_disconnected", frame))
        elif ftype == "error":
            self.last_error = frame.get("code", "") + " " + str(frame.get("message", ""))
            logger.warning("服务器错误帧: %s", self.last_error)
            asyncio.create_task(self._emit("error", frame))
        elif ftype == "message":
            self._handle_message(frame)
        # heartbeat / pong / idle_timeout 忽略或已由上层处理

    def _handle_message(self, frame: dict) -> None:
        cid = frame.get("clientId") or self.first_client_id()
        data = frame.get("data")
        if not isinstance(data, dict) or cid is None:
            return
        # 只处理已知被控方的消息，避免产生幽灵客户端
        client = self.clients.get(cid)
        if client is None:
            return

        if data.get("t") == "ev":
            ev = data.get("ev")
            if ev == "devices.snapshot":
                client["devices"] = list(data.get("devices") or [])
                logger.info("设备快照: %s", [d.get("name") for d in client["devices"]])
                self._publish_device_list_change("devices_snapshot", data)
            elif ev == "devices.patch":
                added = data.get("added") or []
                removed = set(data.get("removed") or [])
                client["devices"] = [
                    d for d in client["devices"] if d.get("slotId") not in removed
                ] + list(added)
                self._publish_device_list_change("devices_patch", data)
            elif ev == "slots.patch":
                # The display cache is cumulative and its nested dictionaries
                # can be mutated by later patches before an async callback runs.
                # Safety consumers need the exact delta from this sender.
                report = deepcopy(data)
                report["client_id"] = cid
                report["target_generation"] = self.output_target_generation
                for slot in data.get("slots") or []:
                    sid = slot.get("slotId")
                    if not sid:
                        continue
                    props = _deep_merge(client["props"], slot.get("props") or {})
                    slot_state = _deep_merge(client["slotState"], slot.get("slotState") or {})
                    client["props"], client["slotState"] = props, slot_state
                    # 设备当前是这台 slot 时，直接给 props 打上 slotId 方便安全层读取
                    props.setdefault("slotId", sid)
                asyncio.create_task(self._emit("slots_patch", report))
            elif ev == "custom.action":
                action = data.get("action")
                logger.info("收到 APP 反馈按钮: %s (来自 %s)", action, cid)
                asyncio.create_task(self._emit("custom_action", data))
                if self.on_action:
                    asyncio.create_task(self.on_action(action, cid))
        elif data.get("t") == "resp":
            request_id = data.get("reqId")
            if not isinstance(request_id, str):
                return
            pending = self._pending_requests.get((cid, request_id))
            if pending is not None and not pending.done():
                pending.set_result(data)
            result = data.get("result")
            err = data.get("error")
            if err:
                logger.warning("RPC %s 失败: %s", data.get("reqId"), err)
            else:
                logger.debug("RPC %s 完成: %s", data.get("reqId"), result)

    async def send_frame(self, frame: dict) -> bool:
        return await self.send_frame_delivery(frame) is FrameDelivery.CONFIRMED

    async def send_frame_delivery(self, frame: dict) -> FrameDelivery:
        """Distinguish a local rejection from an unconfirmed socket attempt."""
        ws = self.ws
        if ws is None:
            return FrameDelivery.NOT_SENT
        try:
            encoded = json.dumps(frame, ensure_ascii=False)
        except (TypeError, ValueError):
            return FrameDelivery.NOT_SENT
        target_generation = self.output_target_generation
        data = frame.get("data") or {}
        operation = data.get("data") or {}
        if data.get("m") in ("device.op", "device.op.clear"):
            cid = frame.get("clientId")
            target = (self.first_client_id(), self.get_slot_id())
            if cid != target[0] or (operation.get("s") is not None and operation["s"] != target[1]):
                return FrameDelivery.NOT_SENT
            safety_command = data.get("m") == "device.op.clear" or (
                operation.get("t") == 7 and operation.get("v") == 0
            ) or (operation.get("t") == 3 and isinstance(operation.get("v"), (int, float))
                  and operation["v"] <= 0)
            if self._target_transition and not safety_command:
                return FrameDelivery.NOT_SENT
        wait_for_completion = data.get("t") == "req" and (
            data.get("m") == "device.op.clear"
            or (data.get("m") == "device.op" and operation.get("t") in (3, 7))
        )
        pending = None
        key = (frame.get("clientId"), data.get("reqId"))
        if wait_for_completion:
            if not all(isinstance(value, str) and value for value in key):
                return FrameDelivery.NOT_SENT
            if key in self._pending_requests:
                return FrameDelivery.NOT_SENT
            pending = asyncio.get_running_loop().create_future()
            # Register before send: a fast APP can respond while send is yielding.
            self._pending_requests[key] = pending
            self._pending_channels[key] = operation.get("c")
        try:
            await ws.send(encoded)
            if ws is not self.ws or target_generation != self.output_target_generation:
                return FrameDelivery.UNCONFIRMED
            if pending is not None:
                response = await asyncio.wait_for(pending, self.rpc_timeout_s)
                if ws is not self.ws or target_generation != self.output_target_generation:
                    return FrameDelivery.UNCONFIRMED
                result = response.get("result")
                if response.get("error") or not isinstance(result, dict):
                    return FrameDelivery.UNCONFIRMED
                if data["m"] == "device.op.clear":
                    return FrameDelivery.CONFIRMED if result == {} else FrameDelivery.UNCONFIRMED
                # V4 task completion, not socket delivery, orders different
                # operation-type queues (notably reset t=7 then add t=3).
                completed = (
                    result.get("reason") == "completed"
                    and result.get("type") == operation["t"]
                    and result.get("slotId", operation.get("s")) == operation.get("s")
                    and result.get("channel", operation.get("c")) == operation.get("c")
                )
                if not completed:
                    logger.warning("RPC %s 未确认执行完成: %s", key[1], result)
                return FrameDelivery.CONFIRMED if completed else FrameDelivery.UNCONFIRMED
            return FrameDelivery.CONFIRMED
        except asyncio.TimeoutError:
            logger.warning("RPC %s 等待 APP 执行确认超时", key[1])
            return FrameDelivery.UNCONFIRMED
        except Exception as exc:  # noqa: BLE001
            logger.warning("发送失败: %s", exc)
            return FrameDelivery.UNCONFIRMED
        finally:
            if pending is not None:
                if self._pending_requests.get(key) is pending:
                    self._pending_requests.pop(key, None)
                    self._pending_channels.pop(key, None)
                if not pending.done():
                    pending.cancel()

    def _fail_pending_requests(self, client_id: str | None = None) -> None:
        for (cid, _), pending in tuple(self._pending_requests.items()):
            if (client_id is None or cid == client_id) and not pending.done():
                pending.set_result({"error": "disconnected"})

    def interrupt_pending_operations(self, channels: tuple[int, ...]) -> None:
        """Release ACK waiters before a higher-priority safety clear takes locks."""
        for key, pending in tuple(self._pending_requests.items()):
            channel = self._pending_channels.get(key)
            if (channel is None or channel in channels) and not pending.done():
                pending.set_result({"error": "safety_preempted"})

    async def send_clear_frames(self, frames: list[dict]) -> list[bool]:
        """Dispatch all zeroing frames first, then wait for all confirmations.

        Clearing B must not wait for an unresponsive A. This batch is restricted
        to clear/reset/reduction commands; normal activation stays sequential.
        """
        for frame in frames:
            rpc = frame.get("data") or {}
            op = rpc.get("data") or {}
            safe = rpc.get("m") == "device.op.clear" or (
                rpc.get("m") == "device.op" and (
                    (op.get("t") == 7 and op.get("v") == 0)
                    or (op.get("t") == 3 and isinstance(op.get("v"), (int, float))
                        and op["v"] <= 0)
                )
            )
            if not safe:
                raise ValueError("clear batch cannot contain positive output")
        ws = self.ws
        generation = self.output_target_generation
        results = await asyncio.gather(*(self.send_frame(frame) for frame in frames))
        if ws is not self.ws or generation != self.output_target_generation:
            return [False] * len(frames)
        return list(results)

    async def _emit(self, event: str, payload: dict) -> None:
        if self.on_event:
            try:
                await self.on_event(event, payload)
            except Exception:  # noqa: BLE001
                logger.exception("事件回调异常: %s", event)
