# -*- coding: utf-8 -*-
"""
network/bridge.py
------------------------------------------------
- 監聽 UDP(0.0.0.0:14550)：原封不動轉發到所有 WS 客戶端（能文字就文字，否則 binary）
- 解析 UDP JSON：若含 id（或陣列中多筆含 id），更新「上線無人機」清單（最後看到時間）
- 監聽 WS(0.0.0.0:8765)：解析控制 JSON，轉為 MAVLink2 廣播到 BCAST_IP:14550
- 對外提供：stats() / client_endpoints() / aircraft_online(order=...)
"""

from __future__ import annotations
import asyncio
import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Dict, List, Optional, Set, Tuple

import websockets
from websockets.server import WebSocketServerProtocol

# 設定
from config import (
    UDP_HOST, UDP_PORT, WS_HOST, WS_PORT,
    BCAST_IP, BCAST_PORT, GCS_SYSID, GCS_COMPID
)
from .mavlink_cmds import MavlinkBroadcaster

logging.basicConfig(level=logging.INFO, format="%(asctime)s | %(levelname)s | %(message)s")


@dataclass
class BridgeStats:
    udp_rx: int = 0
    udp_tx: int = 0
    ws_tx: int = 0
    ws_rx: int = 0
    ws_clients: int = 0


class _UdpProtocol(asyncio.DatagramProtocol):
    def __init__(self, owner: "UdpWsBridge"):
        self.owner = owner

    def datagram_received(self, data: bytes, addr: Tuple[str, int]):
        # 計數
        self.owner._inc("udp_rx", 1)
        # 更新上線清單（若是 JSON 且含 id）
        self.owner._note_aircraft_from_datagram(data)
        # 原封不動推送給所有 WS 客戶端（優先文字）
        asyncio.create_task(self.owner._broadcast_ws(data))

    def error_received(self, exc: Exception):
        logging.warning(f"UDP error: {exc}")


class UdpWsBridge:
    def __init__(self, udp_host: str, udp_port: int, ws_host: str, ws_port: int):
        self.udp_host = udp_host
        self.udp_port = udp_port
        self.ws_host = ws_host
        self.ws_port = ws_port

        self._stats = BridgeStats()
        self._stats_lock = threading.Lock()

        self._clients: Set[WebSocketServerProtocol] = set()
        self._clients_lock = threading.Lock()

        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._thread: Optional[threading.Thread] = None
        self._stop_event = threading.Event()

        self._transport = None     # UDP transport
        self._ws_server = None     # WS server

        # MAVLink 廣播器 + 心跳
        self._mav: Optional[MavlinkBroadcaster] = None
        self._hb_task: Optional[asyncio.Task] = None

        # 上線無人機追蹤（最近一次看見時間）
        # { id(str): {"last_seen_ms": int, "last_payload": dict} }
        self._air_by_id: Dict[str, Dict] = {}
        self._air_lock = threading.Lock()
        self._air_stale_ms: int = 5000  # 超過此毫秒未收到，視為離線

    # ========== 對外 API ==========
    def start(self):
        if self._thread and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._run_loop, name="UdpWsBridgeThread", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop_event.set()
        if self._loop:
            asyncio.run_coroutine_threadsafe(self._shutdown(), self._loop)
        if self._thread:
            self._thread.join(timeout=3)

    def stats(self) -> BridgeStats:
        with self._stats_lock:
            return BridgeStats(**self._stats.__dict__)

    def client_endpoints(self) -> Set[str]:
        with self._clients_lock:
            out = set()
            for c in self._clients:
                peer = getattr(c, "remote_address", None)
                if peer:
                    out.add(f"{peer[0]}:{peer[1]}")
            return out

    def set_aircraft_stale_ms(self, ms: int):
        self._air_stale_ms = max(1000, int(ms))

    def aircraft_online(self, order: str = "age", reverse: bool = False) -> List[Tuple[str, int]]:
        """
        回傳 [(id, age_ms)]。
        order:
          - "age" → 依 age_ms 由小到大（最新在前）
          - "id"  → 依 ID 升冪（純數字用數值，比字串更前；字串再以字典序）
        reverse=True 會反轉排序結果。
        """
        now = int(time.time() * 1000)
        arr: List[Tuple[str, int]] = []
        with self._air_lock:
            for k, v in self._air_by_id.items():
                age = max(0, now - int(v.get("last_seen_ms", 0)))
                if age <= self._air_stale_ms:
                    arr.append((k, age))

        if order == "id":
            def _id_key(sid: str):
                s = str(sid).strip()
                return (0, int(s)) if s.isdigit() else (1, s)
            arr.sort(key=lambda t: _id_key(t[0]), reverse=reverse)
        else:
            arr.sort(key=lambda t: t[1], reverse=reverse)
        return arr

    # ========== 內部：事件圈 ==========
    def _run_loop(self):
        self._loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self._loop)
        self._loop.run_until_complete(self._startup())
        try:
            self._loop.run_until_complete(self._run_forever())
        finally:
            self._loop.run_until_complete(self._shutdown())
            self._loop.close()
            self._loop = None

    async def _startup(self):
        # UDP
        transport, _ = await self._loop.create_datagram_endpoint(
            lambda: _UdpProtocol(self),
            local_addr=(self.udp_host, self.udp_port),
            allow_broadcast=True,
        )
        self._transport = transport

        # WS
        self._ws_server = await websockets.serve(self._ws_handler, self.ws_host, self.ws_port, max_size=None)

        # MAVLink 廣播器（把送包數計入 UDP TX）
        self._mav = MavlinkBroadcaster(
            BCAST_IP, BCAST_PORT, GCS_SYSID, GCS_COMPID,
            on_udp_tx=lambda n: self._inc("udp_tx", n)
        )
        # 1Hz 心跳
        self._hb_task = asyncio.create_task(self._heartbeat_loop())

        logging.info(
            f"Bridge up: UDP {self.udp_host}:{self.udp_port} | "
            f"WS ws://{self.ws_host}:{self.ws_port} | MAV → {BCAST_IP}:{BCAST_PORT}"
        )

    async def _run_forever(self):
        while not self._stop_event.is_set():
            await asyncio.sleep(0.1)

    async def _shutdown(self):
        if self._hb_task:
            self._hb_task.cancel()
            try:
                await self._hb_task
            except Exception:
                pass
            self._hb_task = None

        if self._ws_server:
            self._ws_server.close()
            try:
                await self._ws_server.wait_closed()
            except Exception:
                pass
            self._ws_server = None

        if self._transport:
            self._transport.close()
            self._transport = None

    async def _heartbeat_loop(self):
        while True:
            try:
                if self._mav:
                    self._mav.heartbeat()
            except Exception as e:
                logging.warning(f"heartbeat_loop error: {e}")
            await asyncio.sleep(1.0)

    # ========== WS handler ==========
    async def _ws_handler(self, ws: WebSocketServerProtocol):
        self._register_client(ws)
        peer = f"{ws.remote_address[0]}:{ws.remote_address[1]}"
        logging.info(f"WS connected: {peer}")
        try:
            async for msg in ws:
                self._inc("ws_rx", 1)

                # bytes → 嘗試轉文字
                if isinstance(msg, (bytes, bytearray)):
                    try:
                        msg = msg.decode("utf-8")
                    except Exception:
                        logging.warning(f"WS RX binary (non-utf8) from {peer}, ignored")
                        continue

                # JSON 控制指令 → 交給 MAVLink 廣播器
                try:
                    obj = json.loads(msg)
                    ok, reply = self._mav.handle_ws_json(obj) if self._mav else (False, {"ok": False, "error": "mavlink not ready"})
                    await ws.send(json.dumps(reply, ensure_ascii=False))
                except json.JSONDecodeError:
                    # 不是控制 JSON，純文字就記錄一下
                    logging.info(f"[WS RX text] {peer}: {msg}")
                except Exception as e:
                    logging.warning(f"WS exec error from {peer}: {e}")
                    try:
                        await ws.send(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False))
                    except Exception:
                        pass
        except Exception as e:
            logging.info(f"WS closed {peer}: {e}")
        finally:
            self._unregister_client(ws)

    def _register_client(self, ws: WebSocketServerProtocol):
        with self._clients_lock:
            self._clients.add(ws)
            self._stats.ws_clients = len(self._clients)

    def _unregister_client(self, ws: WebSocketServerProtocol):
        with self._clients_lock:
            self._clients.discard(ws)
            self._stats.ws_clients = len(self._clients)

    # ========== UDP → WS 廣播（盡量用文字訊框） ==========
    async def _broadcast_ws(self, data: bytes):
        with self._clients_lock:
            targets = list(self._clients)
        if not targets:
            return

        as_text = None
        try:
            text = data.decode("utf-8")
            json.loads(text)  # 驗證 JSON
            as_text = text
        except Exception:
            as_text = None

        for c in targets:
            try:
                if as_text is not None:
                    await c.send(as_text)
                else:
                    await c.send(data)
                self._inc("ws_tx", 1)
            except Exception:
                self._unregister_client(c)

    # ========== 上線無人機：自 UDP datagram 記錄 id ==========
    def _note_aircraft_from_datagram(self, data: bytes):
        try:
            text = data.decode("utf-8", errors="strict")
            obj = json.loads(text)
        except Exception:
            return

        now_ms = int(time.time() * 1000)

        def _touch(one: dict):
            if not isinstance(one, dict):
                return
            if "id" not in one:
                return
            sid = str(one.get("id")).strip()
            if not sid:
                return
            with self._air_lock:
                rec = self._air_by_id.get(sid) or {}
                rec["last_seen_ms"] = now_ms
                rec["last_payload"] = one
                self._air_by_id[sid] = rec

        if isinstance(obj, dict):
            _touch(obj)
        elif isinstance(obj, list):
            for it in obj:
                _touch(it)

    # ========== 計數 ==========
    def _inc(self, key: str, n: int = 1):
        with self._stats_lock:
            setattr(self._stats, key, getattr(self._stats, key) + n)
