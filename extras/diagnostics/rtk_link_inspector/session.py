"""Session folder writer: every raw byte plus decoded CSV tables, flushed once per second."""
from __future__ import annotations

import csv
import json
import os
import time
from pathlib import Path

ROLES = ('base_rtk', 'base_rp', 'lora', 'rover')

README = """RTK link inspector session
==========================
raw_<role>.bin        每個埠收到的原始位元組（完全未修改）
raw_<role>.idx.csv    每次讀取的主機時間、在 .bin 的位移與長度（用來 --replay 重播）
rtcm_<role>.rtcm3     該埠 CRC 正確的 RTCM 訊框（可直接丟 RTKLIB / rtkconv）
lines_<role>.txt      NMEA / RP2040 日誌 / LoRa AT 回覆，每行前面是主機時間
frames.csv            每個 RTCM 訊框（含 CRC 錯的）：類型、長度、站號、epoch、衛星數、配對延遲、完整 hex
epochs.csv            每個 epoch：基站送了哪些訊息、LoRa 收到哪些、缺了什麼
obs_<role>.csv        每個 epoch 每顆衛星每個訊號：CNR、lock time、半周、相位是否有效、是否 cycle slip
rover_sats.csv        RTK-DUAL GSV：每顆衛星仰角、方位、各頻段 C/N0
rover_status.csv      RTK-DUAL 每筆 GGA（含 PLSHD 航向）
bridge.csv            程式寫進 RTK-DUAL 的每一筆 RTCM
tx_commands.csv       程式送出的查詢指令
diagnosis.csv         每秒的診斷摘要
events.log            人看的事件紀錄（連線、FIX 變化、警告）
summary.txt / .json   結束時的總結
"""


class SessionLog:
    def __init__(self, root: Path, meta: dict | None = None, name: str | None = None):
        stamp = name or time.strftime('%Y%m%d_%H%M%S')
        self.dir = Path(root) / stamp
        self.dir.mkdir(parents=True, exist_ok=True)
        (self.dir / 'README.txt').write_text(README, encoding='utf-8')
        self.meta = dict(meta or {})
        self.meta['started'] = time.strftime('%Y-%m-%d %H:%M:%S')
        self._write_json('session.json', self.meta)
        self._raw = {}
        self._raw_offset = {}
        self._idx = {}
        self._rtcm = {}
        self._lines = {}
        self._csv = {}
        self._files = []
        self.events = self._open_text('events.log')
        self._last_flush = 0.0
        self.closed = False

    # ------------------------------------------------------------------ files
    def _open_text(self, name):
        handle = open(self.dir / name, 'a', encoding='utf-8', newline='')
        self._files.append(handle)
        return handle

    def _write_json(self, name, data):
        (self.dir / name).write_text(json.dumps(data, ensure_ascii=False, indent=2, default=str),
                                     encoding='utf-8')

    def table(self, name: str, header: list):
        if name not in self._csv:
            path = self.dir / name
            new = not path.exists()
            handle = open(path, 'a', encoding='utf-8-sig' if new else 'utf-8', newline='')
            self._files.append(handle)
            writer = csv.writer(handle)
            if new:
                writer.writerow(header)
            self._csv[name] = writer
        return self._csv[name]

    def row(self, name: str, header: list, values: list):
        if not self.closed:
            self.table(name, header).writerow(values)

    # ------------------------------------------------------------------ raw
    def raw(self, role: str, t: float, data: bytes):
        if self.closed:
            return
        if role not in self._raw:
            self._raw[role] = open(self.dir / f'raw_{role}.bin', 'ab')
            self._raw_offset[role] = self._raw[role].tell()
            self._files.append(self._raw[role])
            self._idx[role] = self.table(f'raw_{role}.idx.csv', ['host_time', 'offset', 'length'])
        self._idx[role].writerow([f'{t:.6f}', self._raw_offset[role], len(data)])
        self._raw[role].write(data)
        self._raw_offset[role] += len(data)

    def rtcm(self, role: str, frame: bytes):
        if self.closed:
            return
        if role not in self._rtcm:
            self._rtcm[role] = open(self.dir / f'rtcm_{role}.rtcm3', 'ab')
            self._files.append(self._rtcm[role])
        self._rtcm[role].write(frame)

    def line(self, role: str, t: float, text: str, direction: str = 'RX'):
        if self.closed:
            return
        if role not in self._lines:
            self._lines[role] = self._open_text(f'lines_{role}.txt')
        stamp = time.strftime('%H:%M:%S', time.localtime(t)) + f'.{int(t * 1000) % 1000:03d}'
        self._lines[role].write(f'{stamp}\t{t:.3f}\t{direction}\t{text}\n')

    def event(self, t: float, level: str, text: str):
        if self.closed:
            return
        stamp = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(t))
        self.events.write(f'{stamp}\t{level}\t{text}\n')

    # ------------------------------------------------------------------ lifecycle
    def flush(self, now: float | None = None, force: bool = False):
        now = now or time.time()
        if self.closed or (not force and now - self._last_flush < 1.0):
            return
        self._last_flush = now
        for handle in self._files:
            try:
                handle.flush()
            except (OSError, ValueError):
                pass

    def close(self, summary_text: str = '', summary: dict | None = None):
        if self.closed:
            return
        if summary_text:
            (self.dir / 'summary.txt').write_text(summary_text, encoding='utf-8')
        if summary is not None:
            self._write_json('summary.json', summary)
        self.meta['stopped'] = time.strftime('%Y-%m-%d %H:%M:%S')
        self._write_json('session.json', self.meta)
        self.closed = True
        for handle in self._files:
            try:
                handle.close()
            except (OSError, ValueError):
                pass


def read_raw_session(folder: Path):
    """Yield (host_time, role, bytes) from a session folder in time order (for --replay)."""
    folder = Path(folder)
    chunks = []
    for role in ROLES:
        idx = folder / f'raw_{role}.idx.csv'
        binf = folder / f'raw_{role}.bin'
        if not idx.exists() or not binf.exists():
            continue
        data = binf.read_bytes()
        with open(idx, encoding='utf-8-sig', newline='') as handle:
            for row in csv.DictReader(handle):
                offset, length = int(row['offset']), int(row['length'])
                chunks.append((float(row['host_time']), role, data[offset:offset + length]))
    chunks.sort(key=lambda item: item[0])
    return chunks


def replay_controls(chunks, folders=()):
    """(host_time, kind, arg) events to replay alongside the raw bytes, in time order.

    kind 'open' / 'closed' (arg = role): a port counts as open from just before its first recorded byte
    to shortly after its last one, so a port plugged in only for the last minute does not look
    'open but silent' for the whole session.
    kind 'bridge' (arg = None | 'lora' | 'base_rtk'): the RTCM bridge setting, read back from
    rover_status.csv, which records it with every GGA.
    """
    first, last = {}, {}
    for t, role, _ in chunks:
        first.setdefault(role, t)
        last[role] = t
    controls = [(first[r] - 1, 'open', r) for r in first] + [(last[r] + 3, 'closed', r) for r in last]
    for folder in folders:
        status = Path(folder) / 'rover_status.csv'
        if not status.exists():
            continue
        prev = object()
        with open(status, encoding='utf-8-sig', newline='') as handle:
            for row in csv.DictReader(handle):
                src = row.get('bridge_source')
                src = src if src in ('lora', 'base_rtk') else None
                if src != prev:
                    controls.append((float(row['host_time']), 'bridge', src))
                    prev = src
    controls.sort(key=lambda c: c[0])
    return controls


def default_log_root() -> Path:
    return Path(os.environ.get('RTK_INSPECTOR_LOGS', Path(__file__).resolve().parent / 'logs'))
