"""Tkinter front end for the RTK link inspector."""
from __future__ import annotations

import json
import os
import queue
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
from collections import OrderedDict, deque
from pathlib import Path
from tkinter import messagebox, ttk

import nmea
import rtcm3
from datasheet_notes import NOTES
from engine import LORA_PROFILE, ROLE_HELP, ROLE_LABEL, Engine
from session import ROLES, SessionLog, default_log_root, read_raw_session, replay_controls

FONT = ('Microsoft JhengHei UI', 10)
FONT_B = ('Microsoft JhengHei UI', 10, 'bold')
FONT_BIG = ('Microsoft JhengHei UI', 15, 'bold')
MONO = ('Consolas', 9)
BAUDS = ['9600', '19200', '38400', '57600', '115200', '230400', '460800', '921600']
ROLE_DEFAULTS = {'base_rtk': (False, False), 'base_rp': (True, False), 'lora': (False, False),
                 'rover': (False, False)}
BRIDGE_OPTIONS = [
    ('不轉發（LoRa 模組直接接在 RTK-DUAL 上）', None),
    ('LoRa 接收埠 → 寫進 RTK-DUAL', 'lora'),
    ('基站 RTK 直連 → 寫進 RTK-DUAL（繞過 LoRa，對照組）', 'base_rtk'),
]
LEVEL_COLOR = {'bad': '#d93025', 'warn': '#e8710a', 'ok': '#188038', 'info': '#1a73e8', 'na': '#80868b'}
LEVEL_TEXT = {'bad': '✖ 問題', 'warn': '▲ 注意', 'ok': '✔ 正常', 'info': 'ℹ 資訊', 'na': '－ 無資料'}
QCOLOR = {4: '#188038', 5: '#f9ab00', 2: '#e8710a', 1: '#d93025', 0: '#5f6368', 6: '#9334e6', None: '#dadce0'}
SETTINGS = Path(__file__).with_name('settings.json')


def load_settings():
    try:
        return json.loads(SETTINGS.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return {}


def save_settings(data):
    try:
        SETTINGS.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding='utf-8')
    except OSError:
        pass


class Tooltip:
    def __init__(self, widget, text):
        self.widget, self.text, self.tip = widget, text, None
        widget.bind('<Enter>', self.show)
        widget.bind('<Leave>', self.hide)

    def show(self, _event=None):
        if self.tip:
            return
        x = self.widget.winfo_rootx() + 20
        y = self.widget.winfo_rooty() + self.widget.winfo_height() + 4
        self.tip = tk.Toplevel(self.widget)
        self.tip.wm_overrideredirect(True)
        self.tip.wm_geometry(f'+{x}+{y}')
        tk.Label(self.tip, text=self.text, justify='left', background='#ffffe0', relief='solid',
                 borderwidth=1, wraplength=520, font=FONT).pack()

    def hide(self, _event=None):
        if self.tip:
            self.tip.destroy()
            self.tip = None


# ============================================================================ data sources
class SimFeeder(threading.Thread):
    def __init__(self, app):
        super().__init__(daemon=True)
        self.app = app

    def run(self):
        from sim import Simulator
        sim = Simulator()
        for role in ROLES:
            self.app.q.put(('status', role, 'open', '模擬資料', None))
        sec = int(time.time()) + 1
        while not self.app.stopping:
            for t, role, data in sim.second(sec):
                delay = t - time.time()
                if delay > 0:
                    time.sleep(delay)
                if self.app.stopping:
                    return
                self.app.q.put(('data', role, time.time(), data))
            sec += 1


class ReplayFeeder(threading.Thread):
    def __init__(self, app, folder, speed):
        super().__init__(daemon=True)
        self.app, self.speed = app, max(0.1, float(speed))
        self.folders = [Path(f) for f in (folder if isinstance(folder, (list, tuple)) else [folder])]

    def run(self):
        chunks = sorted((c for folder in self.folders for c in read_raw_session(folder)), key=lambda c: c[0])
        if not chunks:
            self.app.q.put(('status', 'rover', 'error', f'{self.folders} 沒有 raw_*.bin', None))
            return
        label = '重播 ' + ' + '.join(f.name for f in self.folders)
        # Ports open/close when they had data in the recording. The bridge stays under the
        # combobox here, so only the open/close events are replayed.
        events = [(t, 1, role, data) for t, role, data in chunks]
        events += [(t, 0, kind, role) for t, kind, role in replay_controls(chunks) if kind in ('open', 'closed')]
        events.sort(key=lambda e: (e[0], e[1]))
        self.app.virtual_now = events[0][0]
        wall0, t0 = time.time(), events[0][0]
        for t, is_data, a, b in events:
            if self.app.stopping:
                return
            delay = (t - t0) / self.speed - (time.time() - wall0)
            if delay > 0:
                time.sleep(min(delay, 1.0))
                while (t - t0) / self.speed - (time.time() - wall0) > 0 and not self.app.stopping:
                    self.app.virtual_now = t0 + (time.time() - wall0) * self.speed
                    time.sleep(0.05)
            self.app.virtual_now = t
            if is_data:
                self.app.q.put(('data', a, t, b))
            else:
                self.app.q.put(('status', b, a, label, None, t))
        end = events[-1][0]
        for k in range(12):
            self.app.virtual_now = end + k
            time.sleep(0.2)
        self.app.q.put(('status', 'rover', 'info', '重播結束', None))


# ============================================================================ app
class App:
    def __init__(self, root, mode='serial', replay_dir=None, speed=1.0, log_root=None):
        self.root = root
        self.mode = mode
        self.q = queue.Queue()
        self.stopping = False
        self.virtual_now = None
        self.settings = load_settings()
        replay_list = list(replay_dir) if isinstance(replay_dir, (list, tuple)) else ([replay_dir] if replay_dir else [])
        meta = {'mode': mode, 'replay_of': [str(p) for p in replay_list]}
        name = None
        if mode == 'replay':
            name = f'replay_{Path(replay_list[0]).name}_{time.strftime("%H%M%S")}'
        self.session = SessionLog(log_root or default_log_root(), meta, name)
        self.engine = Engine(self.session)
        self.engine.writer = self.write_port
        if mode == 'replay':
            self.engine.now_fn = lambda: self.virtual_now if self.virtual_now else time.time()
        self.workers = {}
        self.frame_recs = OrderedDict()
        self.raw_buffers = {r: deque(maxlen=3000) for r in ROLES}
        self.last_frame_seq = 0
        self.last_line_seq = 0
        self.epoch_rows = OrderedDict()
        self.checks_text = ''
        self.port_vars = {}
        self.port_map = {}
        self._build_ui()
        threading.Thread(target=self._engine_loop, daemon=True, name='engine').start()
        if mode == 'simulate':
            SimFeeder(self).start()
            self.engine.bridge_source = 'lora'
            self.bridge_var.set(BRIDGE_OPTIONS[1][0])
        elif mode == 'replay':
            ReplayFeeder(self, replay_dir, speed).start()
        root.protocol('WM_DELETE_WINDOW', self.on_close)
        root.after(700, self.refresh)

    # ------------------------------------------------------------------ engine thread
    def _engine_loop(self):
        last_tick = 0.0
        while not self.stopping:
            try:
                item = self.q.get(timeout=0.05)
            except queue.Empty:
                item = None
            count = 0
            while item is not None and count < 2000:
                try:
                    self._dispatch(item)
                except Exception:  # noqa: BLE001 - keep the engine alive, show the error
                    traceback.print_exc()
                count += 1
                try:
                    item = self.q.get_nowait()
                except queue.Empty:
                    item = None
            now = self.engine.now_fn()
            if now - last_tick >= 0.2 or now < last_tick:
                try:
                    self.engine.tick(now)
                except Exception:  # noqa: BLE001
                    traceback.print_exc()
                last_tick = now

    def _dispatch(self, item):
        if item[0] == 'data':
            _, role, t, data = item
            self.engine.on_bytes(role, t, data)
        elif item[0] == 'status':
            role, kind, text, extra = item[1], item[2], item[3], item[4]
            t = item[5] if len(item) > 5 else None
            self.engine.on_status(role, kind, text, t=t, extra=extra)

    def write_port(self, role, data):
        if role == 'base_rp':
            raise RuntimeError('不寫入 RP2040 埠：寫進去的字會被送上 LoRa')
        if self.mode != 'serial':
            return len(data) if role == 'rover' else None
        worker = self.workers.get(role)
        return worker.write(data) if worker else None

    # ------------------------------------------------------------------ UI construction
    def _build_ui(self):
        root = self.root
        root.title('RTK 鏈路診斷 — 基站 RTK-1612 / RP2040 / LoRa / RTK-DUAL')
        root.geometry('1500x940')
        if sys.platform == 'win32':
            try:
                root.state('zoomed')
            except tk.TclError:
                pass
        style = ttk.Style(root)
        try:
            style.theme_use('vista' if sys.platform == 'win32' else 'clam')
        except tk.TclError:
            pass
        style.configure('.', font=FONT)
        style.configure('Treeview', font=FONT, rowheight=22)
        style.configure('Treeview.Heading', font=FONT_B)

        top = ttk.LabelFrame(root, text='連接埠（滑鼠移到角色名稱看說明）')
        top.pack(fill='x', padx=6, pady=(6, 2))
        headers = ['角色', '序列埠', '鮑率', 'DTR', 'RTS', '', '狀態', '速率 / 統計']
        for col, text in enumerate(headers):
            ttk.Label(top, text=text, font=FONT_B).grid(row=0, column=col, sticky='w', padx=4)
        self.port_rows = {}
        saved = self.settings.get('ports', {})
        for row, role in enumerate(ROLES, start=1):
            label = ttk.Label(top, text=ROLE_LABEL[role], font=FONT_B)
            label.grid(row=row, column=0, sticky='w', padx=4)
            Tooltip(label, ROLE_HELP[role])
            port_var = tk.StringVar(value=saved.get(role, {}).get('port', ''))
            combo = ttk.Combobox(top, textvariable=port_var, width=46, state='readonly')
            combo.grid(row=row, column=1, sticky='w', padx=4, pady=1)
            baud_var = tk.StringVar(value=saved.get(role, {}).get('baud', '115200'))
            ttk.Combobox(top, textvariable=baud_var, values=BAUDS, width=8).grid(row=row, column=2, padx=4)
            dtr_default, rts_default = ROLE_DEFAULTS[role]
            dtr_var = tk.BooleanVar(value=saved.get(role, {}).get('dtr', dtr_default) if role != 'lora' else False)
            rts_var = tk.BooleanVar(value=saved.get(role, {}).get('rts', rts_default))
            dtr_cb = ttk.Checkbutton(top, variable=dtr_var)
            dtr_cb.grid(row=row, column=3)
            ttk.Checkbutton(top, variable=rts_var).grid(row=row, column=4)
            if role == 'lora':
                Tooltip(dtr_cb, 'CP2102 的 DTR 接到 RYLR998 reset：勾起來模組會一直在 reset，收不到任何東西。')
            if role == 'base_rp':
                Tooltip(dtr_cb, 'RP2040 韌體只有在 DTR=True 時才輸出 USB 日誌。')
            button = ttk.Button(top, text='連線', width=6, command=lambda r=role: self.toggle_port(r))
            button.grid(row=row, column=5, padx=4)
            status = ttk.Label(top, text='未連線', width=40, foreground='#5f6368')
            status.grid(row=row, column=6, sticky='w', padx=4)
            rate = ttk.Label(top, text='', width=72, font=MONO)
            rate.grid(row=row, column=7, sticky='w', padx=4)
            self.port_rows[role] = {'port': port_var, 'combo': combo, 'baud': baud_var, 'dtr': dtr_var,
                                    'rts': rts_var, 'button': button, 'status': status, 'rate': rate}
            if self.mode != 'serial':
                for widget in (combo, button):
                    widget.configure(state='disabled')

        ctl = ttk.Frame(top)
        ctl.grid(row=len(ROLES) + 1, column=0, columnspan=8, sticky='w', pady=(4, 2))
        ttk.Button(ctl, text='重新掃描序列埠', command=self.scan_ports).pack(side='left', padx=4)
        ttk.Label(ctl, text='  RTCM 給 RTK-DUAL：').pack(side='left')
        self.bridge_var = tk.StringVar(value=self.settings.get('bridge', BRIDGE_OPTIONS[1][0]))
        bridge = ttk.Combobox(ctl, textvariable=self.bridge_var, values=[o[0] for o in BRIDGE_OPTIONS],
                              width=44, state='readonly')
        bridge.pack(side='left', padx=4)
        bridge.bind('<<ComboboxSelected>>', lambda _e: self.apply_bridge())
        self.raw_var = tk.BooleanVar(value=False)
        raw_cb = ttk.Checkbutton(ctl, text='原始位元組（不檢查 CRC）', variable=self.raw_var,
                                 command=self.apply_bridge)
        raw_cb.pack(side='left', padx=6)
        Tooltip(raw_cb, '預設只把 CRC 正確的完整 RTCM 訊框寫進 RTK-DUAL；勾起來就是收到什麼寫什麼（和 LoRa 直接接 RTK-DUAL 一樣）。')
        self.lora_probe_var = tk.BooleanVar(value=self.settings.get('lora_probe', True))
        probe_cb = ttk.Checkbutton(ctl, text='LoRa 連線時重置並唯讀查詢設定', variable=self.lora_probe_var)
        probe_cb.pack(side='left', padx=6)
        Tooltip(probe_cb, '和 Jetson 的 lora_bridge 一樣：DTR 拉低 100 ms 重置 RYLR998，在 10 秒 AT 視窗內只送 AT+BAND? 等查詢（不改設定），8.5 秒後絕不再寫。')
        ttk.Button(ctl, text='現在重置並讀 LoRa 設定', command=self.probe_lora).pack(side='left', padx=4)
        self.scan_ports()
        self.apply_bridge()

        self.banner = tk.Label(root, text='等待資料…', font=FONT_BIG, anchor='w', fg='white', bg=LEVEL_COLOR['na'],
                               padx=10, pady=6, wraplength=1460, justify='left')
        self.banner.pack(fill='x', padx=6, pady=4)

        bottom = ttk.Frame(root)
        bottom.pack(side='bottom', fill='x', padx=6, pady=(0, 6))
        self.session_label = ttk.Label(bottom, text=f'紀錄資料夾：{self.session.dir}', foreground='#1a73e8')
        self.session_label.pack(side='left')
        ttk.Button(bottom, text='開啟紀錄資料夾', command=self.open_folder).pack(side='right', padx=4)
        ttk.Button(bottom, text='加註記', command=self.add_note).pack(side='right', padx=4)
        self.note_entry = ttk.Entry(bottom, width=40)
        self.note_entry.pack(side='right', padx=4)
        self.note_entry.bind('<Return>', lambda _e: self.add_note())
        ttk.Label(bottom, text='註記（例：基站搬到 50 m 外、拔掉 GS LoRa）：').pack(side='right')
        ttk.Button(bottom, text='現在寫一份總結', command=self.write_summary).pack(side='right', padx=4)

        nb = ttk.Notebook(root)
        nb.pack(fill='both', expand=True, padx=6, pady=2)
        self._build_overview(nb)
        self._build_frames(nb)
        self._build_epochs(nb)
        self._build_sats(nb)
        self._build_raw(nb)
        self._build_rp_lora(nb)
        self._build_commands(nb)
        self._build_datasheet(nb)

    def _tree(self, parent, columns, widths, height=10):
        frame = ttk.Frame(parent)
        tree = ttk.Treeview(frame, columns=[c for c in columns], show='headings', height=height)
        for col, width in zip(columns, widths):
            tree.heading(col, text=col)
            tree.column(col, width=width, anchor='w', stretch=width > 200)
        ysb = ttk.Scrollbar(frame, orient='vertical', command=tree.yview)
        tree.configure(yscrollcommand=ysb.set)
        tree.pack(side='left', fill='both', expand=True)
        ysb.pack(side='right', fill='y')
        for level, color in LEVEL_COLOR.items():
            tree.tag_configure(level, foreground=color)
        return frame, tree

    def _build_overview(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text='診斷總覽')
        upper = ttk.Frame(tab)
        upper.pack(fill='both', expand=True)
        left = ttk.LabelFrame(upper, text='ROVER RTK-DUAL 現況')
        left.pack(side='left', fill='y', padx=4, pady=4)
        self.fix_label = tk.Label(left, text='—', font=('Microsoft JhengHei UI', 22, 'bold'), fg='white',
                                  bg=QCOLOR[None], width=14)
        self.fix_label.pack(fill='x', padx=6, pady=6)
        self.status_vars = OrderedDict()
        grid = ttk.Frame(left)
        grid.pack(fill='x', padx=6)
        for i, key in enumerate(['UTC', '衛星(GGA)', 'HDOP', '修正齡期', '參考站號', '緯度', '經度', '高度(MSL)',
                                 'PLSHD', '航向', 'GSA 用於解算', 'PDOP/HDOP/VDOP', '狀態時間比例',
                                 '第一次 FIXED', 'RTCM 來源', '寫入 RTK-DUAL', '基站座標(1005)', 'UBX']):
            ttk.Label(grid, text=key + '：', font=FONT_B).grid(row=i, column=0, sticky='nw')
            var = tk.StringVar(value='-')
            ttk.Label(grid, textvariable=var, wraplength=330, justify='left').grid(row=i, column=1, sticky='w')
            self.status_vars[key] = var
        right = ttk.LabelFrame(upper, text='為什麼還不能 FIX：逐項檢查（紅=問題、橘=注意、綠=正常）')
        right.pack(side='left', fill='both', expand=True, padx=4, pady=4)
        self.checks = tk.Text(right, wrap='word', font=FONT, height=12, relief='flat', background='#fafafa')
        sb = ttk.Scrollbar(right, command=self.checks.yview)
        self.checks.configure(yscrollcommand=sb.set)
        self.checks.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')
        for level, color in LEVEL_COLOR.items():
            self.checks.tag_configure(level, foreground=color, font=FONT_B)
        self.checks.tag_configure('detail', lmargin1=18, lmargin2=18, spacing3=6)
        lower = ttk.LabelFrame(tab, text='最近 10 分鐘（第 1 條：ROVER 定位狀態；第 2 條：epoch 是否完整；下方：每秒位元組與共同雙頻衛星數；虛線＝你加的註記）')
        lower.pack(side='bottom', fill='x', padx=4, pady=4, before=upper)
        self.timeline = tk.Canvas(lower, height=230, background='white', highlightthickness=0)
        self.timeline.pack(fill='x', expand=True)

    def _build_frames(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text='RTCM 封包')
        cols = ['埠', '類型', '名稱', '數量', 'CRC錯', '平均B', '最小', '最大', 'Hz', '最後(秒前)', '基站送',
                '到達', '遺失', '送達率', '平均延遲ms', '最大延遲ms']
        frame, self.type_tree = self._tree(tab, cols, [110, 50, 230, 60, 55, 60, 50, 50, 50, 75, 60, 55, 55, 65, 85, 85], 9)
        frame.pack(fill='x', padx=4, pady=4)
        bar = ttk.Frame(tab)
        bar.pack(fill='x', padx=4)
        ttk.Label(bar, text='顯示：').pack(side='left')
        self.frame_filter = tk.StringVar(value='全部')
        filt = ttk.Combobox(bar, textvariable=self.frame_filter, state='readonly', width=20,
                            values=['全部'] + [ROLE_LABEL[r] for r in ('base_rtk', 'lora')] + ['只看 CRC 錯/遺失'])
        filt.pack(side='left')
        filt.bind('<<ComboboxSelected>>', lambda _e: self._reload_frames())
        self.frame_pause = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text='暫停更新', variable=self.frame_pause).pack(side='left', padx=8)
        ttk.Label(bar, text='點一列看完整解碼與 hex。「遺失」= 基站送出 8 秒內 LoRa 沒有收到一模一樣的 bytes。',
                  foreground='#5f6368').pack(side='left', padx=8)
        pane = ttk.PanedWindow(tab, orient='vertical')
        pane.pack(fill='both', expand=True, padx=4, pady=4)
        cols = ['時間', '埠', '類型', 'bytes', 'CRC', '站號', 'GPST', '衛星', 'cells', 'MMB', '狀態', '延遲ms', '內容']
        frame, self.frame_tree = self._tree(pane, cols, [95, 110, 50, 50, 45, 45, 150, 45, 45, 40, 90, 60, 520], 12)
        self.frame_tree.bind('<<TreeviewSelect>>', self._frame_selected)
        pane.add(frame, weight=3)
        detail = ttk.Frame(pane)
        self.frame_detail = tk.Text(detail, font=MONO, height=14, wrap='none')
        sb = ttk.Scrollbar(detail, command=self.frame_detail.yview)
        self.frame_detail.configure(yscrollcommand=sb.set)
        self.frame_detail.pack(side='left', fill='both', expand=True)
        sb.pack(side='right', fill='y')
        pane.add(detail, weight=2)

    def _build_epochs(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text='Epoch 比對')
        ttk.Label(tab, text='每個觀測時刻（epoch）基站送了哪些訊息、LoRa 收到哪些。紅色 = 這個 epoch 有缺；'
                            '缺 1074 就是那一秒 GPS 不能做 RTK，缺 1005 就沒有基站座標。',
                  foreground='#5f6368').pack(anchor='w', padx=6, pady=4)
        cols = ['GPST', '比對基準', '基站送', 'LoRa 收到', '缺少', '完整', '基站 bytes', 'LoRa bytes',
                '基站衛星數', 'LoRa 收齊時間ms', '觀測後多久收齊ms']
        frame, self.epoch_tree = self._tree(tab, cols, [150, 80, 230, 230, 150, 50, 80, 80, 260, 110, 120], 25)
        frame.pack(fill='both', expand=True, padx=4, pady=4)

    def _build_sats(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text='衛星')
        self.sat_summary = ttk.Label(tab, text='-', font=FONT_B, wraplength=1400, justify='left')
        self.sat_summary.pack(anchor='w', padx=6, pady=4)
        ttk.Label(tab, text='ROVER 欄位來自 RTK-DUAL 的 GSV/GSA；基站欄位來自 RTCM MSM 的 CNR 與 lock time。'
                            '橘色 = ROVER 看得到（仰角≥20°）但基站沒有 → 基站那個方位被擋；綠色 = 雙頻共同。',
                  foreground='#5f6368').pack(anchor='w', padx=6)
        cols = ['衛星', '仰角', '方位', 'ROVER L1', 'ROVER L5', 'ROVER 解算', '基站 L1', '基站 L5', '基站訊號碼',
                '基站 lock(s)', 'slip(10分)', '轉發源 L1', '轉發源 L5', '共同']
        frame, self.sat_tree = self._tree(tab, cols, [60, 50, 50, 75, 75, 80, 70, 70, 120, 90, 80, 80, 80, 90], 25)
        frame.pack(fill='both', expand=True, padx=4, pady=4)
        self.sat_tree.tag_configure('rover_only', background='#fde7d4')
        self.sat_tree.tag_configure('dual', background='#e6f4ea')
        self.sat_tree.tag_configure('single', background='#fef7e0')

    def _build_raw(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text='原始資料')
        bar = ttk.Frame(tab)
        bar.pack(fill='x', padx=4, pady=4)
        ttk.Label(bar, text='埠：').pack(side='left')
        self.raw_role = tk.StringVar(value=ROLE_LABEL['rover'])
        combo = ttk.Combobox(bar, textvariable=self.raw_role, values=[ROLE_LABEL[r] for r in ROLES],
                             state='readonly', width=20)
        combo.pack(side='left')
        combo.bind('<<ComboboxSelected>>', lambda _e: self._reload_raw())
        self.raw_pause = tk.BooleanVar(value=False)
        ttk.Checkbutton(bar, text='暫停', variable=self.raw_pause).pack(side='left', padx=8)
        ttk.Label(bar, text='NMEA/文字原樣顯示；RTCM 一個訊框一行；無法辨識的 bytes 以 hex 顯示。完整原始位元組在紀錄資料夾的 raw_*.bin。',
                  foreground='#5f6368').pack(side='left', padx=8)
        frame = ttk.Frame(tab)
        frame.pack(fill='both', expand=True, padx=4, pady=4)
        self.raw_text = tk.Text(frame, font=MONO, wrap='none')
        ysb = ttk.Scrollbar(frame, command=self.raw_text.yview)
        xsb = ttk.Scrollbar(frame, orient='horizontal', command=self.raw_text.xview)
        self.raw_text.configure(yscrollcommand=ysb.set, xscrollcommand=xsb.set)
        ysb.pack(side='right', fill='y')
        xsb.pack(side='bottom', fill='x')
        self.raw_text.pack(fill='both', expand=True)
        self.raw_text.tag_configure('bad', foreground=LEVEL_COLOR['bad'])
        self.raw_text.tag_configure('rtcm', foreground='#1a73e8')
        self.raw_text.tag_configure('tx', foreground='#9334e6')

    def _build_rp_lora(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text='RP2040 / LoRa')
        left = ttk.LabelFrame(tab, text='基站 RP2040 最新 "RP stat"（每秒）')
        left.pack(side='left', fill='both', expand=True, padx=4, pady=4)
        frame, self.rp_tree = self._tree(left, ['欄位', '值', '意思'], [90, 160, 520], 16)
        frame.pack(fill='x', padx=4, pady=4)
        self.rp_events = tk.Text(left, font=MONO, height=12, wrap='word')
        self.rp_events.pack(fill='both', expand=True, padx=4, pady=4)
        right = ttk.LabelFrame(tab, text='ROVER LoRa（RYLR998）設定：唯讀查詢結果')
        right.pack(side='left', fill='both', expand=True, padx=4, pady=4)
        self.lora_status = ttk.Label(right, text='還沒查詢。按上方「現在重置並讀 LoRa 設定」，或連線時自動查詢。',
                                     wraplength=600, justify='left')
        self.lora_status.pack(anchor='w', padx=6, pady=4)
        frame, self.lora_tree = self._tree(right, ['項目', '讀到', 'rtcm.json 應為', '結果'], [110, 200, 160, 80], 10)
        frame.pack(fill='x', padx=4, pady=4)
        ttk.Label(right, text='基站那顆 RYLR998 的設定無法從這裡讀（它接在 RP2040 上）；如果 ROVER 這顆設定正確卻 10 秒收不到東西，'
                              '就是基站那顆設定不同、沒在發、或距離/干擾。', wraplength=600, justify='left',
                  foreground='#5f6368').pack(anchor='w', padx=6, pady=4)

    def _build_commands(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text='查詢指令')
        ttk.Label(tab, text='只放 datasheet 裡「查詢」用的指令，不會改設定。checksum 自動計算。'
                            'RP2040 的埠永遠不寫（會被送上 LoRa）。', foreground='#5f6368').pack(anchor='w', padx=6, pady=4)
        groups = [('基站 RTK-1612', 'base_rtk', [('韌體版本', 'PLSC,VER'), ('更新率', 'PLSC,FIXRATE,?'),
                                                ('基站座標設定值', 'PLSC,GETBASEXYZ')]),
                  ('ROVER RTK-DUAL', 'rover', [('韌體版本', 'PLSC,VER'), ('更新率', 'PLSC,FIXRATE,?'),
                                              ('天線距離', 'PLSC,UART2,{PLSC,ANTDIST,?}'),
                                              ('天線距離容許誤差', 'PLSC,UART2,{PLSC,ANTDISTDEV,?}'),
                                              ('PAIR431（repo 初始化腳本用的 RTCM 輸入檢查）', 'PAIR431')])]
        for title, role, cmds in groups:
            box = ttk.LabelFrame(tab, text=title)
            box.pack(fill='x', padx=6, pady=4)
            for label, body in cmds:
                ttk.Button(box, text=f'{label}  ${body}', command=lambda r=role, b=body: self.send_cmd(r, b)).pack(
                    side='left', padx=4, pady=4)
        custom = ttk.LabelFrame(tab, text='自訂（會先確認；FIXRATE 1→5 會把 RTK-1612 重置成出廠設定）')
        custom.pack(fill='x', padx=6, pady=4)
        self.cmd_role = tk.StringVar(value=ROLE_LABEL['rover'])
        ttk.Combobox(custom, textvariable=self.cmd_role, values=[ROLE_LABEL['base_rtk'], ROLE_LABEL['rover']],
                     state='readonly', width=16).pack(side='left', padx=4)
        ttk.Label(custom, text='$').pack(side='left')
        self.cmd_entry = ttk.Entry(custom, width=60, font=MONO)
        self.cmd_entry.pack(side='left', padx=2)
        ttk.Button(custom, text='送出', command=self.send_custom).pack(side='left', padx=4)
        ttk.Label(tab, text='回覆與送出紀錄：', font=FONT_B).pack(anchor='w', padx=6)
        self.cmd_log = tk.Text(tab, font=MONO, height=20, wrap='word')
        self.cmd_log.pack(fill='both', expand=True, padx=6, pady=4)

    def _build_datasheet(self, nb):
        tab = ttk.Frame(nb)
        nb.add(tab, text='Datasheet 重點')
        text = tk.Text(tab, wrap='word', font=FONT, padx=10, pady=8)
        sb = ttk.Scrollbar(tab, command=text.yview)
        text.configure(yscrollcommand=sb.set)
        sb.pack(side='right', fill='y')
        text.pack(fill='both', expand=True)
        for level, color in LEVEL_COLOR.items():
            text.tag_configure(level, foreground=color, font=('Microsoft JhengHei UI', 12, 'bold'), spacing1=10)
        text.tag_configure('item', lmargin1=14, lmargin2=28, spacing3=4)
        for title, level, items in NOTES:
            text.insert('end', title + '\n', level)
            for item in items:
                text.insert('end', '• ' + item + '\n', 'item')
        text.configure(state='disabled')

    # ------------------------------------------------------------------ port actions
    def scan_ports(self):
        if self.mode != 'serial':
            return
        from serial_worker import list_serial_ports
        ports = list_serial_ports()
        self.port_map = {label: device for device, label in ports}
        labels = [label for _, label in ports]
        for role, row in self.port_rows.items():
            row['combo'].configure(values=labels)
            current = row['port'].get()
            if current and current not in labels:
                same = [l for l in labels if l.split()[0] == current.split()[0]]
                row['port'].set(same[0] if same else current)

    def toggle_port(self, role):
        row = self.port_rows[role]
        if role in self.workers:
            self.workers.pop(role).stop()
            row['button'].configure(text='連線')
            return
        label = row['port'].get()
        device = self.port_map.get(label, label.split()[0] if label else '')
        if not device:
            messagebox.showwarning('沒有選埠', f'請先選 {ROLE_LABEL[role]} 的序列埠')
            return
        for other, worker in self.workers.items():
            if worker.device == device:
                messagebox.showerror('重複', f'{device} 已經是 {ROLE_LABEL[other]}')
                return
        if role == 'lora' and row['dtr'].get():
            if not messagebox.askyesno('DTR', 'LoRa 的 DTR 勾起來會把 RYLR998 壓在 reset、收不到任何資料。確定？'):
                return
        from serial_worker import PortWorker
        worker = PortWorker(role, device, row['baud'].get(), row['dtr'].get(), row['rts'].get(), self.q,
                            lora_probe=(role == 'lora' and self.lora_probe_var.get()))
        self.workers[role] = worker
        worker.start()
        row['button'].configure(text='中斷')
        self._save()

    def probe_lora(self):
        worker = self.workers.get('lora')
        if not worker:
            messagebox.showinfo('LoRa', '先連線 ROVER LoRa 接收埠')
            return
        worker.request_lora_probe()

    def apply_bridge(self):
        mapping = dict(BRIDGE_OPTIONS)
        with self.engine.lock:
            self.engine.bridge_source = mapping.get(self.bridge_var.get())
            self.engine.bridge_raw = bool(self.raw_var.get())
            self.engine.event(self.engine.now_fn(), 'info', f'RTCM 轉發設定：{self.bridge_var.get()}'
                              + ('（原始位元組）' if self.raw_var.get() else ''))
        self._save()

    def send_cmd(self, role, body):
        ok, text = self.engine.send_command(role, body)
        if not ok:  # successful sends already appear via the engine's '送出' event
            self.cmd_log.insert('end', f'{time.strftime("%H:%M:%S")} 失敗 {ROLE_LABEL[role]}: {text}\n')
            self.cmd_log.see('end')

    def send_custom(self):
        body = self.cmd_entry.get().strip()
        if not body:
            return
        role = 'base_rtk' if self.cmd_role.get() == ROLE_LABEL['base_rtk'] else 'rover'
        if not nmea.is_safe_query(body):
            if not messagebox.askyesno('確認', f'這不是查詢指令，可能改掉 {ROLE_LABEL[role]} 的設定：\n${body}\n\n確定要送？'):
                return
        self.send_cmd(role, body)

    def add_note(self):
        text = self.note_entry.get().strip()
        if not text:
            return
        with self.engine.lock:
            self.engine.event(self.engine.now_fn(), 'note', text)
        self.note_entry.delete(0, 'end')

    def open_folder(self):
        path = str(self.session.dir)
        if sys.platform == 'win32':
            os.startfile(path)  # noqa: S606 - opening the user's own log folder
        else:
            subprocess.Popen(['xdg-open', path])

    def write_summary(self):
        text, data = self.engine.summary()
        (self.session.dir / 'summary.txt').write_text(text, encoding='utf-8')
        self.cmd_log.insert('end', f'{time.strftime("%H:%M:%S")} 總結已寫到 {self.session.dir / "summary.txt"}\n')
        messagebox.showinfo('總結', text[:3000])

    def _save(self):
        data = {'ports': {r: {'port': row['port'].get(), 'baud': row['baud'].get(), 'dtr': row['dtr'].get(),
                              'rts': row['rts'].get()} for r, row in self.port_rows.items()},
                'bridge': self.bridge_var.get(), 'lora_probe': self.lora_probe_var.get()}
        save_settings(data)

    def on_close(self):
        self.stopping = True
        for worker in self.workers.values():
            worker.stop()
        try:
            if self.mode == 'serial':
                self._save()
            text, data = self.engine.summary()
            self.session.close(text, data)
        finally:
            self.root.destroy()

    # ------------------------------------------------------------------ refresh
    def refresh(self):
        try:
            snap = self.engine.snapshot(self.last_frame_seq, self.last_line_seq)
            self._update_ports(snap)
            self._update_banner(snap)
            self._update_overview(snap)
            self._update_frames(snap)
            self._update_epochs(snap)
            self._update_sats(snap)
            self._update_raw(snap)
            self._update_rp_lora(snap)
            self._update_cmd_log(snap)
            self._draw_timeline(snap)
        except Exception:  # noqa: BLE001 - never stop refreshing
            traceback.print_exc()
        if not self.stopping:
            self.root.after(700, self.refresh)

    def _update_ports(self, snap):
        for role, info in snap['ports'].items():
            row = self.port_rows[role]
            color = '#188038' if info['open'] else ('#d93025' if '錯誤' in info['status'] else '#5f6368')
            row['status'].configure(text=info['status'][:60], foreground=color)
            if info['total']:
                age = info['last_rx_age']
                text = (f'{info["bps1"]:5d}B/s 均{info["bps10"]:5.0f} 共{info["total"]}B RTCM{info["ok"]}/壞{info["bad"]} '
                        f'NMEA{info["nmea"]} 文字{info["text"]} ??{info["junk"]}B'
                        + (f' {age:.0f}s沒資料' if age and age > 2 else ''))
            else:
                text = ''
            row['rate'].configure(text=text)
            if self.mode == 'serial':
                row['button'].configure(text='中斷' if role in self.workers else '連線')

    def _update_banner(self, snap):
        level, text = snap['verdict']
        self.banner.configure(text=text, bg=LEVEL_COLOR.get(level, '#80868b'))

    def _update_overview(self, snap):
        rover = snap['rover']
        gga = rover['gga']
        sv = self.status_vars
        if gga:
            q = gga.get('quality')
            self.fix_label.configure(text=nmea.FIX_QUALITY.get(q, (str(q),))[0], bg=QCOLOR.get(q, '#5f6368'))
            sv['UTC'].set(gga.get('utc') or '-')
            sv['衛星(GGA)'].set(str(gga.get('nsat')))
            sv['HDOP'].set(str(gga.get('hdop')))
            sv['修正齡期'].set('-' if gga.get('age') is None else f'{gga["age"]:.1f} 秒')
            sv['參考站號'].set(gga.get('ref_id') or '-')
            sv['緯度'].set(f'{gga["lat"]:.9f}' if gga.get('lat') is not None else '-')
            sv['經度'].set(f'{gga["lon"]:.9f}' if gga.get('lon') is not None else '-')
            sv['高度(MSL)'].set(f'{gga["alt"]:.3f} m' if gga.get('alt') is not None else '-')
        else:
            self.fix_label.configure(text='沒有 GGA', bg=QCOLOR[None])
        p = rover['plshd']
        if p:
            sv['PLSHD'].set(f'旗標 {p.get("valid")}  ANT1 {p.get("sats_ant1")} / ANT2 {p.get("sats_ant2")} 顆  '
                            f'距離 {p.get("length")} m  仰角 {p.get("elevation")}')
            sv['航向'].set(f'{p.get("heading")}°')
        elif rover['hdt']:
            sv['航向'].set(f'{rover["hdt"].get("heading")}° (HDT)')
        sv['GSA 用於解算'].set(f'{rover["used"]} 顆')
        sv['PDOP/HDOP/VDOP'].set(' / '.join('-' if v is None else str(v) for v in rover['dop']))
        qt = rover['quality_time']
        total = sum(qt.values()) or 1
        sv['狀態時間比例'].set('  '.join(f'{nmea.FIX_QUALITY.get(int(k), (str(k),))[0]} {100 * v / total:.0f}%'
                                    for k, v in sorted(qt.items(), key=lambda kv: -kv[1])) or '-')
        sv['第一次 FIXED'].set(f'開始後 {rover["first_fixed"]:.0f} 秒' if rover['first_fixed'] else '還沒有')
        src = snap['bridge_source']
        sv['RTCM 來源'].set(ROLE_LABEL.get(src, '不轉發（LoRa 直接接 RTK-DUAL）') if src else '不轉發（LoRa 直接接 RTK-DUAL）')
        b = snap['bridge']
        sv['寫入 RTK-DUAL'].set(f'{b["frames"]} 訊框 / {b["bytes"]} B，錯誤 {b["errors"]}，未連線略過 {b["skipped"]}')
        bp = snap['base_pos'].get('base_rtk') or snap['base_pos'].get('lora')
        if bp and bp.get('llh'):
            lat, lon, h = bp['llh']
            sv['基站座標(1005)'].set(f'站號 {bp["station"]}  {lat:.8f}, {lon:.8f}, {h:.3f} m（橢球高）')
        if rover['ubx']:
            pvt = rover['ubx'].get('NAV-PVT', {})
            sv['UBX'].set(f'{", ".join(rover["ubx"])}  {pvt.get("carr_text", "")} {pvt.get("correction_age", "")}')
        lines = []
        for c in snap['checks']:
            lines.append((c['level'], f'{LEVEL_TEXT.get(c["level"], c["level"])}  {c["title"]}\n'))
            lines.append(('detail', c['detail'] + '\n'))
        text = ''.join(t for _, t in lines)
        if text != self.checks_text:
            self.checks_text = text
            pos = self.checks.yview()[0]
            self.checks.configure(state='normal')
            self.checks.delete('1.0', 'end')
            for tag, t in lines:
                self.checks.insert('end', t, tag)
            self.checks.configure(state='disabled')
            self.checks.yview_moveto(pos)

    def _frame_visible(self, rec):
        f = self.frame_filter.get()
        if f == '全部':
            return True
        if f == '只看 CRC 錯/遺失':
            return not rec['ok'] or rec['status'] == '遺失'
        return ROLE_LABEL.get(rec['role']) == f

    def _frame_values(self, rec):
        t = rec['t']
        stamp = time.strftime('%H:%M:%S', time.localtime(t)) + f'.{int(t * 1000) % 1000:03d}'
        return (stamp, ROLE_LABEL.get(rec['role'], rec['role']), rec['type'], rec['len'], 'OK' if rec['ok'] else '錯',
                '' if rec['station'] is None else rec['station'], rtcm3.format_tow(rec['tow']) if rec['tow'] is not None else '',
                '' if rec['nsat'] is None else rec['nsat'], '' if rec['ncell'] is None else rec['ncell'],
                '' if rec['mmb'] is None else rec['mmb'], rec['status'],
                f'{rec["latency"] * 1000:.0f}' if rec['latency'] is not None else '', rec['summary'])

    def _update_frames(self, snap):
        rows = []
        for r in snap['type_rows']:
            judged = r['delivered'] + r['lost']
            rows.append((ROLE_LABEL.get(r['role'], r['role']), r['type'], r['name'], r['count'], r['bad'],
                         f'{r["avg"]:.0f}', r['min'], r['max'], f'{r["rate"]:.2f}' if r['rate'] else '',
                         f'{r["age"]:.1f}' if r['age'] is not None else '', r['sent'] or '', r['delivered'] or '',
                         r['lost'] or '', f'{100 * r["delivered"] / judged:.1f}%' if judged else '',
                         f'{r["lat_avg"] * 1000:.0f}' if r['lat_avg'] is not None else '',
                         f'{r["lat_max"] * 1000:.0f}' if r['lat_max'] is not None else '',
                         'bad' if r['lost'] or r['bad'] else ''))
        self.type_tree.delete(*self.type_tree.get_children())
        for values in rows:
            self.type_tree.insert('', 'end', values=values[:-1], tags=(values[-1],) if values[-1] else ())
        for rec in snap['frames']:
            self.frame_recs[rec['seq']] = rec
        while len(self.frame_recs) > 3000:
            self.frame_recs.popitem(last=False)
        if snap['frames']:
            self.last_frame_seq = snap['frames'][-1]['seq']
        if self.frame_pause.get():
            return
        tree = self.frame_tree
        at_bottom = tree.yview()[1] > 0.98
        for rec in snap['frames']:
            if self._frame_visible(rec):
                tree.insert('', 'end', iid=str(rec['seq']), values=self._frame_values(rec),
                            tags=('bad',) if not rec['ok'] else ())
        # Base frames get their delivered/lost status later: refresh the last rows' status.
        for iid in tree.get_children()[-300:]:
            rec = self.frame_recs.get(int(iid))
            if rec and rec['role'] == 'base_rtk':
                values = tree.item(iid, 'values')
                if values and values[10] != rec['status']:
                    tree.item(iid, values=self._frame_values(rec), tags=('bad',) if rec['status'] == '遺失' else ())
        children = tree.get_children()
        if len(children) > 2000:
            tree.delete(*children[:len(children) - 2000])
        if at_bottom and snap['frames']:
            tree.yview_moveto(1.0)

    def _reload_frames(self):
        self.frame_tree.delete(*self.frame_tree.get_children())
        for rec in list(self.frame_recs.values())[-2000:]:
            if self._frame_visible(rec):
                self.frame_tree.insert('', 'end', iid=str(rec['seq']), values=self._frame_values(rec),
                                       tags=('bad',) if not rec['ok'] or rec['status'] == '遺失' else ())

    def _frame_selected(self, _event=None):
        sel = self.frame_tree.selection()
        if not sel:
            return
        rec = self.frame_recs.get(int(sel[0]))
        if not rec:
            return
        out = [f'{ROLE_LABEL.get(rec["role"])}  RTCM {rec["type"]} {rec["name"]}  {rec["len"]} bytes  '
               f'CRC {"正確" if rec["ok"] else "錯誤/不完整"}  狀態 {rec["status"]}'
               + (f'  延遲 {rec["latency"] * 1000:.0f} ms' if rec['latency'] is not None else ''), '']
        info = rec.get('info')
        if info:
            skip = {'cells', 'sats', 'name', 'type', 'length', 'payload_length', 'signals'}
            for key, value in info.items():
                if key not in skip:
                    out.append(f'  {key:20s} {value}')
            if info.get('tow_ms') is not None:
                out.append(f'  {"GPST":20s} {rtcm3.format_tow(info["tow_ms"])}')
            if 'sats' in info:
                out.append(f'  {"signals":20s} {" ".join(info["signals"])}')
                out.append('')
                out.append('  衛星   粗略距離(km)  擴充資訊')
                for s in info['sats']:
                    rng = f'{s["rough_ms"] * 299.792458:10.1f}' if s['rough_ms'] is not None else '        -'
                    out.append(f'  {rtcm3.sat_name(s["key"]):5s} {rng}    {"" if s["ext_info"] is None else s["ext_info"]}')
                out.append('')
                out.append('  衛星   訊號 頻段  CNR   lock(ms)   半周 相位有效 偽距有效  偽距(m)')
                for c in info['cells']:
                    out.append(f'  {rtcm3.sat_name(c["sat"]):5s} {c["code"]:4s} {c["band"]:4s} '
                               f'{c.get("cnr", "-")!s:5s} {c.get("lock_ms", "-")!s:10s} {c.get("half_cycle", "-")!s:4s} '
                               f'{"是" if c.get("ph_valid") else "否":6s} {"是" if c.get("pr_valid") else "否":6s} '
                               f'{c["pr_m"]:14.2f}' if c.get('pr_m') else
                               f'  {rtcm3.sat_name(c["sat"]):5s} {c["code"]:4s} {c["band"]:4s} {c.get("cnr", "-")!s:5s}')
        out.append('')
        out.append('  hex：')
        data = rec['bytes']
        for i in range(0, len(data), 16):
            chunk = data[i:i + 16]
            out.append(f'  {i:04X}  {chunk.hex(" "):48s}  {"".join(chr(b) if 32 <= b < 127 else "." for b in chunk)}')
        self.frame_detail.delete('1.0', 'end')
        self.frame_detail.insert('end', '\n'.join(out))

    def _update_epochs(self, snap):
        tree = self.epoch_tree
        at_bottom = tree.yview()[1] > 0.98
        added = False
        for c in snap['compares']:
            key = (c['tow'], c['basis'])
            if key in self.epoch_rows:
                continue
            self.epoch_rows[key] = True
            sats = ' '.join(f'{rtcm3.SYSTEM_LETTER.get(k, k)}{v}' for k, v in sorted(c['base_sats'].items()))
            tree.insert('', 'end', values=(rtcm3.format_tow(c['tow']), '基站' if c['basis'] == 'base' else '平常組合',
                                           ' '.join(map(str, c['sent'])), ' '.join(map(str, c['got'])),
                                           ' '.join(map(str, c['missing'])), '是' if c['complete'] else '否',
                                           c['base_bytes'] or '', c['lora_bytes'] or 0, sats,
                                           f'{c["span_ms"]:.0f}' if c.get('span_ms') is not None else '',
                                           f'{c["delay_ms"]:.0f}' if c.get('delay_ms') is not None else ''),
                        tags=('bad',) if not c['complete'] else ())
            added = True
        while len(self.epoch_rows) > 1500:
            self.epoch_rows.popitem(last=False)
        children = tree.get_children()
        if len(children) > 1500:
            tree.delete(*children[:len(children) - 1500])
        if added and at_bottom:
            tree.yview_moveto(1.0)

    def _update_sats(self, snap):
        tree = self.sat_tree
        tree.delete(*tree.get_children())
        counts = {}
        for row in snap['sat_rows']:
            rover = row['rover'] or {}
            bands = rover.get('bands', {})
            qb, fb = row['base_q'], row['base_fed']
            name = row['name']
            sysname = row['key'][0]
            c = counts.setdefault(sysname, {'rover': 0, 'base': 0, 'dual': 0, 'l1': 0})
            if any((v or 0) > 0 for v in bands.values()):
                c['rover'] += 1
            if qb:
                c['base'] += 1
            c['dual'] += row['l1'] and row['l5']
            c['l1'] += row['l1']
            common = '雙頻' if row['l1'] and row['l5'] else ('L1' if row['l1'] else ('L5' if row['l5'] else ''))
            tag = ()
            if common == '雙頻':
                tag = ('dual',)
            elif common:
                tag = ('single',)
            elif rover and not qb and (rover.get('elev') or 0) >= 20 and any((v or 0) > 0 for v in bands.values()):
                tag = ('rover_only',)
            lock = f'{row["lock"] / 1000:.1f}' if row['lock'] is not None else ''
            tree.insert('', 'end', values=(
                name, rover.get('elev', ''), rover.get('az', ''), bands.get('L1') or '', bands.get('L5') or '',
                '是' if row['used'] else '', qb.get('L1', {}).get('cnr', ''), qb.get('L5', {}).get('cnr', ''),
                row['codes'], lock, row['slips'] or '', fb.get('L1', {}).get('cnr', '') if fb else '',
                fb.get('L5', {}).get('cnr', '') if fb else '', common), tags=tag)
        fed = ROLE_LABEL.get(snap['fed_role'], '-')
        qrole = ROLE_LABEL.get(snap['quality_role'], '-')
        parts = [f'{s}: ROVER {c["rover"]} / 基站 {c["base"]} / 共同雙頻 {c["dual"]}'
                 for s, c in sorted(counts.items(), key=lambda kv: rtcm3.SYSTEM_ORDER.index(kv[0]) if kv[0] in rtcm3.SYSTEM_ORDER else 9)]
        total_dual = sum(c['dual'] for c in counts.values())
        self.sat_summary.configure(text=f'共同雙頻合計 {total_dual} 顆　｜　' + '　'.join(parts)
                                   + f'　｜　基站欄位來源：{qrole}；轉發源欄位：{fed}')

    def _update_raw(self, snap):
        for role, lines in snap['lines'].items():
            self.raw_buffers[role].extend(lines)
        new_lines = [l for lines in snap['lines'].values() for l in lines]
        if new_lines:
            self.last_line_seq = max(self.last_line_seq, max(l[0] for l in new_lines))
        if self.raw_pause.get():
            return
        role = next((r for r in ROLES if ROLE_LABEL[r] == self.raw_role.get()), 'rover')
        lines = snap['lines'].get(role, [])
        if lines:
            self._append_raw(lines)

    def _append_raw(self, lines):
        text = self.raw_text
        at_bottom = text.yview()[1] > 0.98
        for _, t, line in lines:
            stamp = time.strftime('%H:%M:%S', time.localtime(t)) + f'.{int(t * 1000) % 1000:03d}  '
            tag = 'bad' if ('BAD' in line[:12] or line.startswith('??') or 'checksum 錯' in line) else (
                'rtcm' if line.startswith('RTCM') else ('tx' if line.startswith('>>') else ''))
            text.insert('end', stamp + line + '\n', tag)
        count = int(text.index('end-1c').split('.')[0])
        if count > 4000:
            text.delete('1.0', f'{count - 4000}.0')
        if at_bottom:
            text.see('end')

    def _reload_raw(self):
        self.raw_text.delete('1.0', 'end')
        role = next((r for r in ROLES if ROLE_LABEL[r] == self.raw_role.get()), 'rover')
        self._append_raw(list(self.raw_buffers[role]))

    RP_MEANING = {
        'rxB': '本秒從 RTK 收到的 bytes', 'ok': '本秒 CRC 正確的 RTCM 訊框', 'bad': '本秒 CRC 錯的訊框',
        'noise': '本秒不屬於 RTCM 的 bytes（通常是 RTK 的 NMEA）', 'part': '本秒半包逾時次數',
        'ov': '累計解析緩衝溢位', 'q': '目前佇列中的訊框數（容量 32）', 'drop': '累計佇列滿丟掉的舊訊框',
        'sent': '累計完整寫進 LoRa UART 的訊框', 'txB': '累計寫進 LoRa UART 的 bytes（不是空中收到）',
        'mode': '透傳模式', 'raw': '本秒前 12 個原始 bytes', 'skipped': '日誌佇列滿略過的行數',
        'lora_check': '開機時 LoRa 是否回 +OK', 'pace': '每批 bytes / 批間停頓',
    }

    def _update_rp_lora(self, snap):
        tree = self.rp_tree
        tree.delete(*tree.get_children())
        stat = snap['rp'] or {}
        info = snap['rp_info']
        tree.insert('', 'end', values=('fw', info.get('fw') or '-', '韌體版本'))
        tree.insert('', 'end', values=('boot', info.get('boot') or '-', '上次重開原因（POWER_ON 才會做 LoRa 開機檢查）'))
        for key, value in stat.items():
            tag = ()
            if key in ('drop', 'bad', 'ov') and value not in ('0', ''):
                tag = ('warn',)
            if key == 'lora_check' and value == 'NO_REPLY':
                tag = ('bad',)
            tree.insert('', 'end', values=(key, value, self.RP_MEANING.get(key, '')), tags=tag)
        events = [e for e in snap['events'] if 'RP2040' in e[2] or 'LoRa' in e[2]]
        text = '\n'.join(f'{time.strftime("%H:%M:%S", time.localtime(t))} {msg}' for t, _, msg in events[-40:])
        if self.rp_events.get('1.0', 'end-1c') != text:
            self.rp_events.delete('1.0', 'end')
            self.rp_events.insert('end', text)
        at = snap['lora_at']
        if snap['lora_at_status']:
            self.lora_status.configure(text=snap['lora_at_status'])
        tree = self.lora_tree
        tree.delete(*tree.get_children())
        for key, value in at.items():
            expected = LORA_PROFILE.get(key, '')
            result = '' if not expected else ('相同' if value == expected else '不同！')
            tree.insert('', 'end', values=(key, value, expected, result),
                        tags=('bad',) if result == '不同！' else (('ok',) if result else ()))

    def _update_cmd_log(self, snap):
        replies = [e for e in snap['events'] if '回覆' in e[2] or e[2].startswith('送出')]
        marker = getattr(self, '_last_reply_t', 0)
        for t, _, msg in replies:
            if t > marker:
                self.cmd_log.insert('end', f'{time.strftime("%H:%M:%S", time.localtime(t))} {msg}\n')
                self.cmd_log.see('end')
                self._last_reply_t = t

    def _draw_timeline(self, snap):
        c = self.timeline
        c.delete('all')
        width = max(c.winfo_width(), 600)
        height = int(c['height'])
        left, right = 60, 175
        span = 600
        now = int(snap['now'])
        t0 = now - span
        hist = [h for h in snap['history'] if h['t'] >= t0]
        x = lambda t: left + (t - t0) / span * (width - left - right)
        c.create_text(4, 14, text='ROVER', anchor='w', font=FONT)
        c.create_text(4, 34, text='epoch', anchor='w', font=FONT)

        def strip(y0, y1, key, colors):
            run_start, run_color = None, None
            for h in hist + [{'t': now + 1, key: '__end__'}]:
                color = colors(h.get(key)) if h.get(key) != '__end__' else None
                if color != run_color:
                    if run_color is not None:
                        c.create_rectangle(x(run_start), y0, x(h['t']), y1, fill=run_color, outline='')
                    run_start, run_color = h['t'], color
        strip(6, 22, 'q', lambda q: QCOLOR.get(q, '#5f6368'))
        strip(27, 41, 'complete', lambda v: '#dadce0' if v is None else ('#34a853' if v else '#d93025'))
        top, bottom = 52, height - 22
        series = [('base', '基站 RTK B/s', '#1a73e8'), ('lora', 'LoRa 收 B/s', '#e8710a'),
                  ('bridge', '寫進 RTK-DUAL B/s', '#188038'), ('rp_tx', 'RP2040→LoRa B/s', '#9334e6')]
        ymax = max([1200] + [h.get(k, 0) or 0 for h in hist for k, _, _ in series])
        ymax = int((ymax + 499) // 500 * 500)
        y = lambda v: bottom - (v / ymax) * (bottom - top)
        for frac in (0, 0.5, 1):
            yy = y(ymax * frac)
            c.create_line(left, yy, width - right, yy, fill='#eeeeee')
            c.create_text(left - 4, yy, text=f'{int(ymax * frac)}', anchor='e', font=MONO)
        for i, (key, label, color) in enumerate(series):
            pts = []
            for h in hist:
                pts.extend((x(h['t']), y(h.get(key, 0) or 0)))
            if len(pts) >= 4:
                c.create_line(*pts, fill=color, width=1.5)
            c.create_text(width - right + 8, top + 4 + i * 18, text=label, anchor='w', fill=color, font=FONT)
        ys = lambda v: bottom - (v / 30.0) * (bottom - top)
        pts = []
        for h in hist:
            if h.get('common') is not None:
                pts.extend((x(h['t']), ys(min(30, h['common']))))
        if len(pts) >= 4:
            c.create_line(*pts, fill='#202124', width=1, dash=(3, 2))
        c.create_text(width - right + 8, top + 4 + 4 * 18, text='共同雙頻衛星(0–30)', anchor='w', fill='#202124', font=FONT)
        for k in range(0, span + 1, 120):
            xx = x(t0 + k)
            c.create_line(xx, bottom, xx, bottom + 4, fill='#888888')
            c.create_text(xx, bottom + 12, text=f'-{(span - k) // 60} 分' if k < span else '現在', font=MONO)
        for t, level, msg in snap['events']:
            if level == 'note' and t >= t0:
                xx = x(t)
                c.create_line(xx, 2, xx, bottom, fill='#202124', dash=(4, 3))
                c.create_text(xx + 3, top + 2, text=msg[:24], anchor='nw', font=MONO, fill='#202124')
        legend = [(4, 'FIXED'), (5, 'FLOAT'), (2, 'DGPS'), (1, 'SINGLE'), (None, '無')]
        for i, (q, label) in enumerate(legend):
            xx = width - right + 8 + (i % 3) * 56
            yy = 6 + (i // 3) * 16 + (height - 60)
            c.create_rectangle(xx, yy, xx + 10, yy + 10, fill=QCOLOR.get(q), outline='')
            c.create_text(xx + 13, yy + 5, text=label, anchor='w', font=MONO)


def run(mode='serial', replay_dir=None, speed=1.0, log_root=None):
    root = tk.Tk()
    try:
        from ctypes import windll
        windll.shcore.SetProcessDpiAwareness(1)
    except (ImportError, AttributeError, OSError):
        pass
    App(root, mode, replay_dir, speed, log_root)
    root.mainloop()
