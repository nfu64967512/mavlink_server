# -*- coding: utf-8 -*-
from __future__ import annotations
import os, sys, time
from dataclasses import dataclass
from collections import deque

# project root
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtCore import Qt, QTimer
from PySide6.QtWidgets import (
    QApplication, QMainWindow, QWidget, QLabel, QListWidget, QVBoxLayout,
    QHBoxLayout, QGridLayout, QFrame, QPushButton, QProgressBar
)

# optional deps for resource charts
try:
    import psutil  # type: ignore
except Exception:
    psutil = None
try:
    import pyqtgraph as pg  # type: ignore
except Exception:
    pg = None

from config import UDP_HOST, UDP_PORT, WS_HOST, WS_PORT, UI_REFRESH_MS
from network.bridge import UdpWsBridge

# ---------- small widgets ----------
def _metric_card(title: str, large=False) -> tuple[QFrame, QLabel]:
    frame = QFrame()
    frame.setObjectName("MetricCard")
    lay = QVBoxLayout(frame)
    lay.setContentsMargins(14, 12, 14, 12)
    lay.setSpacing(8)
    t = QLabel(title); t.setObjectName("MetricTitle")
    v = QLabel("0")
    v.setObjectName("MetricValueLg" if large else "MetricValue")
    v.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
    lay.addWidget(t); lay.addWidget(v)
    return frame, v

def _section(text: str) -> QLabel:
    lab = QLabel(text)
    lab.setObjectName("SectionLabel")
    return lab

# ---------- counters / rates ----------
@dataclass
class Counters:
    udp_rx: int = 0
    udp_tx: int = 0
    ws_tx: int = 0
    ws_rx: int = 0

class RateMeter:
    def __init__(self):
        self.prev = Counters()
        self.prev_ts = time.time()
        self.r_udp_rx = self.r_udp_tx = self.r_ws_tx = self.r_ws_rx = 0.0
        self.history_max = 50.0
    def update(self, c: Counters):
        now = time.time(); dt = max(1e-6, now - self.prev_ts)
        self.r_udp_rx = (c.udp_rx - self.prev.udp_rx) / dt
        self.r_udp_tx = (c.udp_tx - self.prev.udp_tx) / dt
        self.r_ws_tx  = (c.ws_tx  - self.prev.ws_tx ) / dt
        self.r_ws_rx  = (c.ws_rx  - self.prev.ws_rx ) / dt
        self.prev = c; self.prev_ts = now
        cur_peak = max(self.r_udp_rx, self.r_udp_tx, self.r_ws_tx, self.r_ws_rx, 1.0)
        self.history_max = max(self.history_max * 0.98, cur_peak)  # decay
    def max_scale(self) -> float:
        return max(10.0, self.history_max * 1.2)

# ---------- resource chart panel ----------
# ---------- resource chart panel ----------
class ResourcePanel(QFrame):
    """
    CPU / Memory 即時折線圖（最近 120 秒）。
    有 psutil+pyqtgraph+numpy 就畫折線；否則自動退回 QProgressBar。
    """
    MAX_POINTS = 120  # 120 秒

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("Panel")
        self.setMinimumHeight(220)

        lay = QVBoxLayout(self)
        lay.setContentsMargins(12, 12, 12, 12)
        lay.setSpacing(8)

        title = QLabel("Server Resource（ CPU / Memory ）")
        title.setObjectName("GaugeTitle")
        lay.addWidget(title)

        # 可用性偵測
        self._has_psutil = psutil is not None
        try:
            import numpy as np  # noqa: F401
            self._np = __import__("numpy")
            self._has_np = True
        except Exception:
            self._np = None
            self._has_np = False
        self._has_pg = pg is not None

        self._mode = "plot" if (self._has_psutil and self._has_pg and self._has_np) else "progress"

        # 視圖
        if self._mode == "plot":
            try:
                pg.setConfigOptions(useOpenGL=False, antialias=True, enableExperimental=False)
                self._build_plots(lay)
            except Exception:
                self._mode = "progress"
        if self._mode == "progress":
            self._build_progress_fallback(lay)

        # 資料緩衝
        self._cpu = deque(maxlen=self.MAX_POINTS)
        self._mem = deque(maxlen=self.MAX_POINTS)

        # psutil 預熱
        if self._mode == "plot":
            try: psutil.cpu_percent(None)
            except Exception: pass

        # 每秒更新
        self._timer = QTimer(self)
        self._timer.setInterval(1000)
        self._timer.timeout.connect(self.sample_and_update)
        self._timer.start()

    # ---- 建圖（固定整數 X 軸 0..119） ----
    def _build_plots(self, lay: QVBoxLayout):
        # 自訂：固定整數刻度，避免小數出現
        def _tune_plot(w):
            try:
                w.setBackground('#0e1629')
                w.showGrid(x=True, y=True, alpha=0.18)
                w.setMenuEnabled(False)
                w.setMouseEnabled(x=False, y=False)
                pi = w.getPlotItem()
                pi.setRange(xRange=(0, self.MAX_POINTS - 1), yRange=(0, 100), padding=0.02)
                pi.setLimits(xMin=0, xMax=self.MAX_POINTS - 1)
                # major 每 20、minor 每 10
                major = [(i, str(i)) for i in range(0, self.MAX_POINTS, 20)]
                minor = [(i, "")       for i in range(0, self.MAX_POINTS, 10)]
                pi.getAxis('bottom').setTicks([major, minor])
                axl = pi.getAxis('left'); axb = pi.getAxis('bottom')
                axl.setTextPen('#bfe1ff'); axb.setTextPen('#bfe1ff')
                axl.setPen('#1b2742');     axb.setPen('#1b2742')
            except Exception:
                pass

        # CPU
        self.cpu_plot = pg.PlotWidget()
        _tune_plot(self.cpu_plot)
        self.cpu_curve = self.cpu_plot.plot(pen=pg.mkPen('#27b1ff', width=2))
        # 用 text + units 兩參數（不要 "time (s)"）
        self.cpu_plot.setLabel('left', 'CPU', units='%')
        self.cpu_plot.setLabel('bottom', 'time', units='s')
        lay.addWidget(self.cpu_plot)

        # Memory
        self.mem_plot = pg.PlotWidget()
        _tune_plot(self.mem_plot)
        self.mem_curve = self.mem_plot.plot(pen=pg.mkPen('#7aa0ff', width=2))
        self.mem_plot.setLabel('left', 'Memory', units='%')
        self.mem_plot.setLabel('bottom', 'time', units='s')
        lay.addWidget(self.mem_plot)

        self.readout = QLabel("CPU — % | Memory — %")
        self.readout.setStyleSheet("color:#bfe1ff; font-weight:800;")
        lay.addWidget(self.readout)

    # ---- 退回進度條 ----
    def _build_progress_fallback(self, lay: QVBoxLayout):
        bar_wrap = QHBoxLayout()
        self.cpu_bar = QProgressBar(); self.cpu_bar.setRange(0, 1000); self.cpu_bar.setObjectName("GaugeBar")
        self.mem_bar = QProgressBar(); self.mem_bar.setRange(0, 1000); self.mem_bar.setObjectName("GaugeBar")
        self.cpu_lab = QLabel("CPU 0.0%"); self.cpu_lab.setObjectName("GaugeValue")
        self.mem_lab = QLabel("MEM 0.0%"); self.mem_lab.setObjectName("GaugeValue")
        col = QVBoxLayout(); col.addWidget(self.cpu_lab); col.addWidget(self.mem_lab)
        bars = QVBoxLayout(); bars.addWidget(self.cpu_bar); bars.addWidget(self.mem_bar)
        bar_wrap.addLayout(col, 0); bar_wrap.addLayout(bars, 1)
        lay.addLayout(bar_wrap)

    # ---- 每秒取樣 + 更新 ----
    def sample_and_update(self):
        try:
            if self._mode == "plot":
                cpu = float(psutil.cpu_percent(interval=None))
                mem = float(psutil.virtual_memory().percent)
            else:
                # fallback：沒有精準值就不讓它當機；保持 0
                cpu, mem = 0.0, 0.0
        except Exception:
            return

        self._cpu.append(cpu); self._mem.append(mem)

        if self._mode == "plot":
            # 固定整數 X 軸 0..n-1
            if self._has_np:
                xs = self._np.arange(len(self._cpu), dtype=int)
                self.cpu_curve.setData(xs, self._np.array(self._cpu, dtype=float))
                self.mem_curve.setData(xs, self._np.array(self._mem, dtype=float))
            else:
                xs = list(range(len(self._cpu)))
                self.cpu_curve.setData(xs, list(self._cpu))
                self.mem_curve.setData(xs, list(self._mem))
            try:
                self.readout.setText(f"CPU {cpu:.1f}% | Memory {mem:.1f}%")
            except Exception:
                pass
        else:
            # 進度條顯示
            pct_cpu = int(max(0, min(1000, cpu * 10)))
            pct_mem = int(max(0, min(1000, mem * 10)))
            self.cpu_bar.setValue(pct_cpu); self.mem_bar.setValue(pct_mem)
            self.cpu_lab.setText(f"CPU {cpu:.1f}%"); self.mem_lab.setText(f"MEM {mem:.1f}%")

    def stop(self):
        try:
            if hasattr(self, "_timer") and self._timer and self._timer.isActive():
                self._timer.stop()
        except Exception:
            pass

# ---------- main window ----------
class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        # ==== title ====
        self.setWindowTitle("MAVLink Server")
        self.setMinimumSize(1080, 760)

        # services
        self.bridge = UdpWsBridge(UDP_HOST, UDP_PORT, WS_HOST, WS_PORT)
        self.bridge.start()

        # layout
        root = QWidget(); self.setCentralWidget(root)
        main = QVBoxLayout(root); main.setContentsMargins(14,14,14,14); main.setSpacing(12)

        # ===== Header / App Bar =====
        header = QFrame(); header.setObjectName("AppBar")
        h = QHBoxLayout(header); h.setContentsMargins(16,12,16,12); h.setSpacing(12)

        title = QLabel("MAVLink Server"); title.setObjectName("AppTitle")
        badges = QHBoxLayout(); badges.setSpacing(6)

        udp_badge = QLabel(f"UDP  {UDP_HOST}:{UDP_PORT}"); udp_badge.setObjectName("Badge")
        ws_badge  = QLabel(f"WS   {WS_HOST}:{WS_PORT}");    ws_badge.setObjectName("Badge")
        badges.addWidget(udp_badge); badges.addWidget(ws_badge); badges.addStretch(1)

        h.addWidget(title, 1)
        hostwrap = QFrame(); hostwrap.setLayout(badges)
        h.addWidget(hostwrap, 0)

        main.addWidget(header)

        # ===== body (cards + right row) =====
        body = QHBoxLayout(); body.setSpacing(12)

        # metrics (left)
        grid = QGridLayout(); grid.setContentsMargins(0,0,0,0)
        grid.setHorizontalSpacing(12); grid.setVerticalSpacing(12)

        # 指標卡片（中文）
        c_udp_rx, self.v_udp_rx = _metric_card("無人機資訊接收（封包數）", large=True)   # 原 UDP RX
        c_udp_tx, self.v_udp_tx = _metric_card("MAVLink 發送（封包數）",   large=True)   # 原 UDP TX
        c_ws_tx,  self.v_ws_tx  = _metric_card("發送至地面站資料（封包數）", large=True) # 原 WS TX
        c_ws_rx,  self.v_ws_rx  = _metric_card("接收地面站指令（封包數）",   large=True) # 原 WS RX
        c_fan,    self.v_fan    = _metric_card("平均每筆接收→地面站轉發次數", large=False)

        grid.addWidget(c_udp_rx, 0, 0)
        grid.addWidget(c_udp_tx, 0, 1)
        grid.addWidget(c_ws_tx,  1, 0)
        grid.addWidget(c_ws_rx,  1, 1)
        grid.addWidget(c_fan,    2, 0, 1, 2)

        grid_wrap = QFrame(); grid_wrap.setObjectName("Panel")
        gw = QVBoxLayout(grid_wrap); gw.setContentsMargins(12,12,12,12); gw.addLayout(grid)
        body.addWidget(grid_wrap, 3)

        # ---- right row（地面站 | 無人機 並排）----
        right_row = QHBoxLayout()
        right_row.setSpacing(12)

        # === 地面站（WebSocket Clients） ===
        clients_panel = QFrame(); clients_panel.setObjectName("Panel")
        cl = QVBoxLayout(clients_panel); cl.setContentsMargins(12,12,12,12); cl.setSpacing(8)

        cl.addWidget(_section("連接 地面站數量"))
        self.v_clients = QLabel("0")
        self.v_clients.setObjectName("ClientsNum")
        self.v_clients.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        cl.addWidget(self.v_clients)

        self.listWs = QListWidget(); self.listWs.setObjectName("ClientList")
        cl.addWidget(self.listWs, 1)

        tools = QHBoxLayout(); tools.addStretch(1)
        self.btnReset = QPushButton("重置計數")
        self.btnReset.clicked.connect(self.reset_counters)
        tools.addWidget(self.btnReset)
        cl.addLayout(tools)

        right_row.addWidget(clients_panel, 1)   # 左側：地面站清單

        # === 上線無人機（Aircraft Online） ===
        air_panel = QFrame(); air_panel.setObjectName("Panel")
        ap = QVBoxLayout(air_panel); ap.setContentsMargins(12,12,12,12); ap.setSpacing(8)

        ap.addWidget(_section("上線 無人機"))
        self.v_air = QLabel("0"); self.v_air.setObjectName("ClientsNum")
        self.v_air.setAlignment(Qt.AlignRight | Qt.AlignVCenter)
        ap.addWidget(self.v_air)

        self.listAir = QListWidget(); self.listAir.setObjectName("ClientList")
        ap.addWidget(self.listAir, 1)

        right_row.addWidget(air_panel, 1)       # 右側：無人機清單

        # 把左右佈局放進 body
        body.addLayout(right_row, 2)

        main.addLayout(body, 1)

        # ===== throughput gauges =====
        gauges = QFrame(); gauges.setObjectName("Panel")
        g = QGridLayout(gauges); g.setContentsMargins(12,12,12,12)
        g.setHorizontalSpacing(14); g.setVerticalSpacing(10)

        def mk_gauge(name: str):
            t = QLabel(name); t.setObjectName("GaugeTitle")
            bar = QProgressBar(); bar.setObjectName("GaugeBar"); bar.setRange(0, 1000)
            val = QLabel("0.0 pkt/s"); val.setObjectName("GaugeValue")
            return t, bar, val

        self.t1,self.b1,self.gv1 = mk_gauge("無人機資訊接收 速度")
        self.t2,self.b2,self.gv2 = mk_gauge("MAVLink 發送 速度")
        self.t3,self.b3,self.gv3 = mk_gauge("發送至地面站 速度")
        self.t4,self.b4,self.gv4 = mk_gauge("接收地面站 速度")

        for i,(t,b,v) in enumerate([(self.t1,self.b1,self.gv1),
                                    (self.t2,self.b2,self.gv2),
                                    (self.t3,self.b3,self.gv3),
                                    (self.t4,self.b4,self.gv4)]):
            g.addWidget(t,i,0); g.addWidget(b,i,1); g.addWidget(v,i,2)

        main.addWidget(gauges)

        # ===== server resource charts =====
        self.resource = ResourcePanel()
        main.addWidget(self.resource)

        # state
        self.meter = RateMeter()
        self._reset_base: Counters | None = None

        # timer
        self.timer = QTimer(self); self.timer.timeout.connect(self.refresh)
        self.timer.start(UI_REFRESH_MS)

        # style
        self.setStyleSheet(self._qss())

    # ---------- actions ----------
    def reset_counters(self):
        s = self.bridge.stats()
        self._reset_base = Counters(s.udp_rx, s.udp_tx, s.ws_tx, s.ws_rx)
        self.meter = RateMeter()

    def closeEvent(self, e):
        try:
            if hasattr(self, "resource") and self.resource:
                self.resource.stop()
        except Exception:
            pass
        super().closeEvent(e)

    # ---------- refresh ----------
    def _fmt_age(self, ms: int) -> str:
        sec = ms / 1000.0
        if sec < 1.0:  return f"{int(sec*1000)} ms"
        if sec < 60.0: return f"{sec:.1f} s"
        m = int(sec // 60); s = int(sec % 60)
        return f"{m}m{s:02d}s"

    def refresh(self):
        s = self.bridge.stats()
        c = Counters(s.udp_rx, s.udp_tx, s.ws_tx, s.ws_rx) if self._reset_base is None else Counters(
            s.udp_rx - self._reset_base.udp_rx,
            s.udp_tx - self._reset_base.udp_tx,
            s.ws_tx  - self._reset_base.ws_tx,
            s.ws_rx  - self._reset_base.ws_rx,
        )

        # numbers
        self.v_udp_rx.setText(f"{c.udp_rx:,}")
        self.v_udp_tx.setText(f"{c.udp_tx:,}")
        self.v_ws_tx.setText(f"{c.ws_tx:,}")
        self.v_ws_rx.setText(f"{c.ws_rx:,}")

        # fan-out
        fan = (c.ws_tx / c.udp_rx) if c.udp_rx > 0 else 0.0
        self.v_fan.setText(f"{fan:0.2f} ×")

        # clients
        eps = sorted(self.bridge.client_endpoints())
        self.v_clients.setText(str(len(eps)))
        self.listWs.clear(); self.listWs.addItems(eps)

        # aircraft online（依 ID 升冪排序）
        try:
            airs = self.bridge.aircraft_online(order="id")  # ← 直接要求依 ID 排序
        except Exception:
            airs = []
        self.v_air.setText(str(len(airs)))
        self.listAir.clear()
        for aid, age in airs:
            self.listAir.addItem(f"ID {aid}   •   {self._fmt_age(age)} ago")

        # rates
        self.meter.update(c)
        scale = self.meter.max_scale()
        def set_bar(bar: QProgressBar, lab: QLabel, val: float):
            pct = 0 if scale <= 0 else int(max(0, min(1000, 1000 * val / scale)))
            bar.setValue(pct)
            lab.setText(f"{val:0.1f} pkt/s")
        set_bar(self.b1, self.gv1, self.meter.r_udp_rx)
        set_bar(self.b2, self.gv2, self.meter.r_udp_tx)
        set_bar(self.b3, self.gv3, self.meter.r_ws_tx)
        set_bar(self.b4, self.gv4, self.meter.r_ws_rx)

        # 系統資源取樣與更新（每秒）
        if hasattr(self, "resource"):
            self.resource.sample_and_update()

    # ---------- styles ----------
    def _qss(self) -> str:
        return """
        /* ===== Base ===== */
        QWidget {
            background: #0b1020;
            color: #cfe6ff;
            font-family: "Inter", "Microsoft JhengHei", "Noto Sans TC", sans-serif;
            letter-spacing: .2px;
        }

        /* ===== App Bar ===== */
        #AppBar {
            background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                    stop:0 #0a1326, stop:1 #0e1c38);
            border: 1px solid #112240;
            border-radius: 14px;
        }
        #AppTitle {
            color:#7fb7ff;              /* 科技藍標題 */
            font-size: 20px;
            font-weight: 900;
            letter-spacing:.4px;
        }
        #Badge {
            color:#bfe1ff;
            background:#0a1326;
            border:1px solid #1a315a;
            border-radius: 10px;
            padding: 4px 10px;
            font-weight: 700;
            font-family:"JetBrains Mono","Cascadia Mono","Consolas",monospace;
        }

        /* ===== Panels / Cards ===== */
        #Panel, #MetricCard {
            background:#0e1629;
            border:1px solid #1b2742;
            border-radius:14px;
        }

        /* ===== Metric Cards ===== */
        #MetricTitle {
            color:#8ab6ff;              /* 科技藍小標 */
            font-size:12px;
            font-weight:800;
            letter-spacing:.5px;
        }
        #MetricValue, #MetricValueLg {
            color:#e6f1ff;              /* 主數字偏白藍 */
            font-weight:900;
            font-family:"JetBrains Mono","Cascadia Mono","Consolas",monospace;
        }
        #MetricValue {  font-size:22px; }
        #MetricValueLg{ font-size:34px; letter-spacing:.6px; }

        /* ===== Clients / Aircraft ===== */
        #SectionLabel { color:#9ac7ff; font-size:12px; font-weight:900; }
        #ClientsNum   { color:#e6f1ff; font-size:26px; font-weight:900; }
        #ClientList {
            border:1px solid #1b2742;
            border-radius:12px;
            padding:8px;
            background:#0a1324;
            color:#b7d4ff;
            font-family:"JetBrains Mono","Cascadia Mono","Consolas",monospace;
            font-size:12px;
        }

        /* ===== Buttons ===== */
        QPushButton {
            padding:8px 14px;
            border-radius:10px;
            border:1px solid #2a4a85;
            background:#3558ff;         /* 主行動色：藍 */
            color:#eaf2ff;
            font-weight:800;
        }
        QPushButton:hover  { background:#2f4fe0; }
        QPushButton:pressed{ background:#2743c2; }
        QPushButton:disabled{
            background:#0f1a33; color:#7ea6dd; border-color:#213a66;
        }

        /* ===== Gauges ===== */
        #GaugeTitle { color:#8ab6ff; font-size:12px; font-weight:800; }
        #GaugeBar {
            border:1px solid #1b2742;
            border-radius:999px;
            text-align:center;
            height:16px;
            background: #0a1326;
        }
        QProgressBar::chunk {
            border-radius:999px;
            background: qlineargradient(x1:0,y1:0,x2:1,y2:0,
                        stop:0 #27b1ff, stop:1 #0077ff);  /* 科技藍漸層 */
        }
        #GaugeValue { color:#bfe1ff; font-weight:900; }
        """

def main():
    app = QApplication(sys.argv)
    w = MainWindow(); w.show()
    sys.exit(app.exec())

if __name__ == "__main__":
    main()
