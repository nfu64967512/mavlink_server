# mavlink_cmds.py
# -*- coding: utf-8 -*-
"""
network/mavlink_cmds.py
封裝：WS 指令 → MAVLink2 廣播（udpbcast），並回報 UDP TX 計數
"""

from __future__ import annotations
from typing import Any, Dict, Callable, Optional
from pymavlink import mavutil
import logging
import time

COPTER_MODE: Dict[str, int] = {
    "STABILIZE": 0,
    "ALTHOLD":   2,
    "AUTO":      3,
    "LOITER":    5,
    "RTL":       6,
    "LAND":      9,
}

_MAV_COMP_AUTOPILOT1 = 1       # MAV_COMP_ID_AUTOPILOT1
_FORCE_MAGIC = 21196.0         # ArduPilot 強制 ARM/DISARM magic

class MavlinkBroadcaster:
    def __init__(
        self,
        bcast_ip: str,
        bcast_port: int,
        gcs_sysid: int = 255,
        gcs_compid: int = 190,
        on_udp_tx: Callable[[int], None] = lambda n: None,
    ):
        url = f"udpbcast:{bcast_ip}:{bcast_port}"
        logging.info(f"[MAV] connect → {url} as sys={gcs_sysid}, comp={gcs_compid}")
        self.m = mavutil.mavlink_connection(
            url,
            source_system=gcs_sysid,
            source_component=gcs_compid,
            dialect="ardupilotmega",
            autoreconnect=True,
        )
        # 盡力切至 V2；舊版 pymavlink 沒此 API 就略過
        try:
            self.m.mav.set_proto_version(2)
        except AttributeError:
            try:
                self.m.mav._protocol_version = 2
                self.m.mav.WIRE_PROTOCOL_VERSION = "2.0"
            except Exception:
                pass

        self.on_udp_tx = on_udp_tx

    # ---- 小工具：回報送包數 ----
    def _bump(self, n: int = 1):
        try:
            self.on_udp_tx(n)
        except Exception:
            pass

    def _wait_ack(self, timeout: float = 0.5) -> Optional[mavutil.mavlink.MAVLink_command_ack_message]:
        """
        簡單等一下 COMMAND_ACK（非必需，但有助除錯）。timeout 秒內輪詢。
        可能因為連線方向或機載設定收不到 ACK；收到就記 log。
        """
        end = time.time() + max(0.05, timeout)
        ack = None
        while time.time() < end:
            try:
                msg = self.m.recv_match(type="COMMAND_ACK", blocking=False)
                if msg:
                    ack = msg
                    break
            except Exception:
                break
            time.sleep(0.02)
        if ack:
            logging.info(f"[MAV] ACK cmd={ack.command} result={ack.result}")
        return ack

    # ---- 指令實作 ----
    def heartbeat(self):
        try:
            self.m.mav.heartbeat_send(
                mavutil.mavlink.MAV_TYPE_GCS,
                mavutil.mavlink.MAV_AUTOPILOT_INVALID,
                0, 0, 0
            )
            self._bump()
        except Exception as e:
            logging.warning(f"[MAV] heartbeat error: {e}")

    def arm(self, target_sysid: int, arm: bool, force: bool = False, wait_ack: bool = False):
        """
        ArduPilot 要求：
        - ARM:    param1=1；若需繞過檢查，param2=21196
        - DISARM: param1=0；未落地或受限時需 param2=21196
        """
        magic = _FORCE_MAGIC if force else 0.0
        try:
            self.m.mav.command_long_send(
                target_sysid, _MAV_COMP_AUTOPILOT1,
                mavutil.mavlink.MAV_CMD_COMPONENT_ARM_DISARM,
                0,
                1.0 if arm else 0.0,   # param1
                magic,                 # param2 = 21196 強制
                0,0,0,0,0,0
            )
            self._bump()
            logging.info(f"[MAV] ARM_DISARM {'ARM' if arm else 'DISARM'}"
                        f"{' (FORCE)' if force else ''} → sys={target_sysid}")
            if wait_ack:
                self._wait_ack()
        except Exception as e:
            logging.warning(f"[MAV] ARM/DISARM error: {e}")

    def set_mode(self, target_sysid: int, mode_name: str, wait_ack: bool = False):
        name = (mode_name or "").strip().upper()
        if name not in COPTER_MODE:
            raise ValueError(f"unsupported mode: {mode_name}")
        custom = COPTER_MODE[name]
        base = mavutil.mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED
        self.m.mav.set_mode_send(target_sysid, base, custom)
        self._bump()
        logging.info(f"[MAV] SET_MODE {name}({custom}) → sys={target_sysid}")
        if wait_ack:
            # SET_MODE 沒有 COMMAND_ACK；可觀察 HEARTBEAT 自動回報的模式變化
            pass

    def compass_cal(self, target_sysid: int, wait_ack: bool = False):
        """
        優先用 DO_START_MAG_CAL；若拋例外或沒 ACK，再退回 PREFLIGHT_CALIBRATION(param2=1)
        注意：需 DISARM 狀態。
        """
        try:
            # 部分機型需要指定 component=AUTOPILOT1
            self.m.mav.command_long_send(
                target_sysid, _MAV_COMP_AUTOPILOT1,
                mavutil.mavlink.MAV_CMD_DO_START_MAG_CAL,
                0,
                0,0,0,0,0,0,0
            )
            self._bump()
            logging.info(f"[MAV] DO_START_MAG_CAL → sys={target_sysid}")
            if wait_ack:
                ack = self._wait_ack()
                # 沒拿到 ACK 時也嘗試 fallback（可依需求保留/移除）
                if not ack:
                    raise RuntimeError("no ACK for DO_START_MAG_CAL, fallback…")
            return
        except Exception as e:
            logging.warning(f"[MAV] DO_START_MAG_CAL failed({e}); fallback PREFLIGHT_CALIBRATION (mag)")

        # 正確的 PREFLIGHT_CALIBRATION 參數：
        # p1=gyro, p2=mag, p3=ground_pressure, p4=radio, p5=accel, p6=compass_mot, p7=airspeed
        try:
            self.m.mav.command_long_send(
                target_sysid, _MAV_COMP_AUTOPILOT1,
                mavutil.mavlink.MAV_CMD_PREFLIGHT_CALIBRATION,
                0,
                0, 1, 0, 0, 0, 0, 0   # ← 這裡用 param2=1 啟動「mag」校正
            )
            self._bump()
            logging.info(f"[MAV] PREFLIGHT_CALIBRATION (mag) → sys={target_sysid}")
            if wait_ack:
                self._wait_ack()
        except Exception as e:
            logging.warning(f"[MAV] PREFLIGHT_CALIBRATION (mag) error: {e}")

    def reboot(self, target_sysid: int, wait_ack: bool = False):
        try:
            self.m.mav.command_long_send(
                target_sysid, _MAV_COMP_AUTOPILOT1,
                mavutil.mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN,
                0, 1,0,0,0,0,0,0
            )
            self._bump()
            logging.info(f"[MAV] REBOOT → sys={target_sysid}")
            if wait_ack:
                self._wait_ack()
        except Exception as e:
            logging.warning(f"[MAV] REBOOT error: {e}")

    # ---- WS JSON 入口 ----
    def handle_ws_json(self, obj: Dict[str, Any]) -> tuple[bool, Dict[str, Any]]:
        if not isinstance(obj, dict):
            return False, {"ok": False, "error": "message must be a JSON object"}
        try:
            target = int(obj.get("id"))
        except Exception:
            return False, {"ok": False, "error": "invalid id"}

        cmd = (obj.get("cmd") or obj.get("command") or "").strip().upper()
        force = bool(obj.get("force", False))
        wait_ack = bool(obj.get("wait_ack", False))

        try:
            if cmd == "ARM":
                self.arm(target, True, force=force, wait_ack=wait_ack)
                return True, {"ok": True, "cmd": "ARM", "force": force}

            elif cmd in ("DISARM", "DISARM_FORCE"):
                if cmd == "DISARM_FORCE":
                    force = True
                self.arm(target, False, force=force, wait_ack=wait_ack)
                return True, {"ok": True, "cmd": "DISARM", "force": force}

            elif cmd == "MODE":
                mode = obj.get("mode")
                self.set_mode(target, mode, wait_ack=wait_ack)
                return True, {"ok": True, "cmd": "MODE", "mode": str(mode).upper()}

            elif cmd in ("COMPASS", "COMPASS_CAL", "MAG_CAL"):
                self.compass_cal(target, wait_ack=wait_ack)
                return True, {"ok": True, "cmd": "COMPASS"}

            elif cmd == "REBOOT":
                self.reboot(target, wait_ack=wait_ack)
                return True, {"ok": True, "cmd": "REBOOT"}

            else:
                return False, {"ok": False, "error": f"unsupported cmd: {cmd}"}

        except Exception as e:
            return False, {"ok": False, "error": str(e)}
