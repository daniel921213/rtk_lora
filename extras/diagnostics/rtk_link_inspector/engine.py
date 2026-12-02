"""Analysis engine: consumes (role, host time, bytes) from up to four ports and works out
what the base sent, what LoRa delivered, what the RTK-DUAL received and why it is not FIXED.

Roles
  base_rtk : RTK-1612 base, its own micro-USB (same UART0 TX the RP2040 reads) -> full RTCM
  base_rp  : YD-RP2040 USB CDC diagnostic log ("RP stat ..."); never written to (it would go to LoRa)
  lora     : rover-side RYLR998 (CP2102 USB) in transparent mode -> RTCM as received over the air
  rover    : RTK-DUAL UART0 -> NMEA; RTCM can be written back to it (bridge)
All state changes happen under self.lock in the engine thread; the GUI only calls snapshot().
"""
from __future__ import annotations

import math
import re
import statistics
import threading
import time
from collections import Counter, OrderedDict, deque

import nmea
import rtcm3
import ubx
from session import ROLES, SessionLog
from splitter import StreamSplitter

ROLE_LABEL = {
    'base_rtk': '基站 RTK-1612',
    'base_rp': '基站 RP2040 日誌',
    'lora': 'ROVER LoRa 接收',
    'rover': 'ROVER RTK-DUAL',
}
ROLE_HELP = {
    'base_rtk': 'RTK-1612 自己的 micro-USB。和 RP2040 讀的是同一條 UART0 TX，所以這裡看到的就是基站送出的完整 RTCM。',
    'base_rp': 'YD-RP2040 的 USB（韌體 20261112-200x95）。只讀不寫：在這個埠打字會被當成資料送上 LoRa。',
    'lora': 'ROVER 端 RYLR998 透傳模組（CP2102）。DTR 必須是 False，否則模組被壓在 reset 收不到。',
    'rover': 'RTK-DUAL UART0：讀 NMEA；選「轉發」時程式把 RTCM 寫進同一個埠（datasheet：UART0/UART1 都可直接收 RTCM3）。',
}
DATASHEET_BASE_TYPES = {1005, 1074, 1084, 1094, 1124}   # RTK-1612 datasheet 5.2.2 (MCBASE,1)
LORA_PACKET_BYTES = 200        # RP2040 PACE_CHUNK_BYTES
# Team RTCM LoRa profile (given by the user on 2026-12-02); both modules must match.
LORA_PROFILE = {'BAND': '922000000', 'PARAMETER': '5,9,1,12', 'CRFOP': '22', 'ADDRESS': '0',
                'NETWORKID': '18', 'IPR': '115200', 'MODE': '0', 'VER': 'RYLR998_REYAX_V1.3.0T'}
MATCH_TIMEOUT_S = 8.0
EPOCH_CLOSE_S = 1.5
COMPARE_DELAY_S = 6.0
SAT_STALE_S = 4.0
# Signals weaker than this (mostly low elevation) lose lock all the time and the RTK engine barely
# uses them, so their slips are reported but do not count against the base.
STRONG_CNR = 35.0
# Below this the rover's best satellites are too weak for RTK to resolve ambiguities.
RTK_CN0 = 40.0
LEVEL_ORDER = {'bad': 0, 'warn': 1, 'info': 2, 'ok': 3, 'na': 4}
RP_KV = re.compile(r'(\w+)=("[^"]*"|\S+)')


def _median(values):
    values = [v for v in values if v is not None]
    return statistics.median(values) if values else None


def _pct(part, whole):
    return 100.0 * part / whole if whole else None


def _sod(utc: str):
    try:
        return int(utc[0:2]) * 3600 + int(utc[2:4]) * 60 + float(utc[4:])
    except (ValueError, IndexError, TypeError):
        return None


# ============================================================================ state holders
class PortState:
    def __init__(self, role):
        self.role = role
        self.open = False
        self.device = ''
        self.status = '未連線'
        self.open_since = None
        self.total = 0
        self.sec_bytes = Counter()
        self.last_rx = None
        self.frames_ok = 0
        self.frames_bad = 0
        self.junk = 0
        self.nmea = 0
        self.nmea_bad = 0
        self.text = 0
        self.ubx = 0
        self.bad_log = deque(maxlen=5000)
        self.junk_log = deque(maxlen=5000)

    def bps(self, now, window=10):
        end = int(now)
        return sum(self.sec_bytes.get(s, 0) for s in range(end - window, end)) / float(window)

    def last_second(self, now):
        return self.sec_bytes.get(int(now) - 1, 0)


class GnssClock:
    """Host time <-> GNSS time of day, from the latest GGA/RMC timestamp."""
    def __init__(self):
        self.host = None
        self.sod = None
        self.source = None

    def update(self, t, utc, source):
        sod = _sod(utc)
        if sod is not None:
            self.host, self.sod, self.source = t, sod, source

    def host_time_of_tow(self, tow_ms):
        if self.host is None or tow_ms is None:
            return None
        epoch_sod = ((tow_ms / 1000.0) - rtcm3.GPS_LEAP_SECONDS) % 86400
        diff = ((self.sod - epoch_sod + 43200) % 86400) - 43200
        return self.host - diff


class NmeaState:
    """Everything a LOCOSYS receiver says in NMEA (used for the rover and for the base)."""
    def __init__(self):
        self.gga = None
        self.gga_t = None
        self.rmc = None
        self.vtg = None
        self.hdt = None
        self.plshd = None
        self.plshd_t = None
        self.gst = None
        self.ubx = {}
        self.ubx_t = None
        self.gsa_t = 0.0
        self.gsa_burst = {}
        self.used = set()
        self.dop = (None, None, None)
        self.gsv_groups = {}
        self.sats = {}
        self.gga_hist = deque(maxlen=40000)
        self.quality_time = Counter()
        self.last_q = None
        self.last_q_t = None
        self.fix_events = deque(maxlen=500)
        self.first_t = None
        self.first_fixed_t = None
        self.last_fixed_t = None
        self.counts = Counter()
        self.cs_err = 0
        self.replies = deque(maxlen=300)
        self.pos_sum = [0.0, 0.0, 0.0]
        self.pos_n = 0

    def handle(self, t, msg):
        events = []
        kind = msg['kind']
        self.counts[kind] += 1
        if msg['cs_ok'] is False:
            self.cs_err += 1
            return events
        if self.first_t is None:
            self.first_t = t
        if kind == 'GGA' and msg.get('quality') is not None:
            q = msg['quality']
            if self.last_q_t is not None:
                self.quality_time[self.last_q] += min(t - self.last_q_t, 2.0)
            if q != self.last_q:
                events.append((self.last_q, q))
                self.fix_events.append((t, self.last_q, q))
            if q == 4:
                if self.first_fixed_t is None:
                    self.first_fixed_t = t
                self.last_fixed_t = t
            self.last_q, self.last_q_t = q, t
            self.gga, self.gga_t = msg, t
            self.gga_hist.append((t, q, msg.get('nsat'), msg.get('hdop'), msg.get('age'),
                                  msg.get('lat'), msg.get('lon'), msg.get('alt')))
            if q in (1, 2) and msg.get('lat') is not None and msg.get('alt') is not None:
                x, y, z = rtcm3.llh_to_ecef(msg['lat'], msg['lon'], msg['alt'] + (msg.get('geoid') or 0))
                self.pos_sum = [self.pos_sum[0] + x, self.pos_sum[1] + y, self.pos_sum[2] + z]
                self.pos_n += 1
        elif kind == 'RMC':
            self.rmc = msg
        elif kind == 'VTG':
            self.vtg = msg
        elif kind == 'HDT':
            self.hdt = msg
        elif kind == 'GST':
            self.gst = msg
        elif kind == 'PLSHD':
            self.plshd, self.plshd_t = msg, t
        elif kind == 'GSA':
            if t - self.gsa_t > 0.3:
                self.gsa_burst = {}
            self.gsa_t = t
            system = msg.get('system') or 'GN'
            self.gsa_burst.setdefault(system, set()).update(msg.get('sats', []))
            self.used = set().union(*self.gsa_burst.values()) if self.gsa_burst else set()
            self.dop = (msg.get('pdop'), msg.get('hdop'), msg.get('vdop'))
        elif kind == 'GSV' and msg.get('num') is not None:
            gkey = (msg['talker'], msg.get('signal'))
            if msg['num'] == 1:
                self.gsv_groups[gkey] = []
            group = self.gsv_groups.setdefault(gkey, [])
            group.extend(msg['sats'])
            if msg['num'] == msg.get('total'):
                for sat in group:
                    system = sat['key'][0]
                    band = nmea.GSV_SIGNAL_BAND.get((system, msg.get('signal') or 1),
                                                    f'S{msg.get("signal")}')
                    entry = self.sats.setdefault(sat['key'], {'bands': {}})
                    entry['elev'], entry['az'], entry['t'] = sat['elev'], sat['az'], t
                    entry['bands'][band] = (sat['cn0'], t)
                self.gsv_groups[gkey] = []
        elif kind in ('PLSR',) or kind.startswith('PAIR') or kind.startswith('PLSC'):
            self.replies.append((t, msg['raw']))
        return events

    def handle_ubx(self, t, info):
        self.ubx[info['name']] = info
        self.ubx_t = t

    def fresh_sats(self, now):
        out = {}
        for key, entry in self.sats.items():
            if now - entry.get('t', 0) > SAT_STALE_S:
                continue
            bands = {b: c for b, (c, bt) in entry['bands'].items() if now - bt <= SAT_STALE_S}
            out[key] = {'elev': entry.get('elev'), 'az': entry.get('az'), 'bands': bands}
        return out


class ObsState:
    """Latest MSM observations per satellite/signal for one RTCM stream, with slip detection."""
    def __init__(self):
        self.sats = {}
        self.prev_lock = {}
        self.slips = deque(maxlen=20000)
        self.slip_count = Counter()
        self.cell_log = deque(maxlen=4000)
        self.last_t = None

    def update(self, t, info):
        tow = info.get('tow_ms')
        system = info['system']
        present = set()
        slips = []
        n_ph_bad = n_half = n_strong = 0
        for cell in info['cells']:
            key, code = cell['sat'], cell['code']
            present.add(key)
            entry = self.sats.setdefault(key, {'sigs': {}})
            if entry.get('tow') != tow:
                entry['sigs'] = {}
            entry['t'], entry['tow'] = t, tow
            slip = False
            if 'lock_ms' in cell:
                prev = self.prev_lock.get((key, code))
                if prev is not None and tow is not None and prev[0] is not None:
                    dt = (tow - prev[0]) % rtcm3.WEEK_MS
                    if 0 < dt < 30000 and (cell['lock_ms'] < prev[1] or
                                           (cell['lock_ms'] == 0 and prev[1] == 0)):
                        slip = True
                self.prev_lock[(key, code)] = (tow, cell['lock_ms'])
                if not cell.get('ph_valid', True):
                    n_ph_bad += 1
                if cell.get('half_cycle'):
                    n_half += 1
                if (cell.get('cnr') or 0) >= STRONG_CNR:
                    n_strong += 1
            if slip:
                slips.append((key, code))
                self.slips.append((t, key, code, cell.get('cnr') or 0))
                self.slip_count[key] += 1
            stored = dict(cell)
            stored['slip'] = slip
            entry['sigs'][code] = stored
        for key in [k for k in self.sats if k[0] == system and k not in present]:
            del self.sats[key]
        self.cell_log.append((t, system, len(info['cells']), n_ph_bad, n_half, n_strong))
        self.last_t = t
        return slips

    def fresh(self, now, stale=SAT_STALE_S):
        return {k: v for k, v in self.sats.items() if now - v.get('t', 0) <= stale}

    def bands(self, entry):
        out = {}
        for code, cell in entry['sigs'].items():
            band = cell['band']
            if band not in out or (cell.get('cnr') or 0) > (out[band].get('cnr') or 0):
                out[band] = cell
        return out


class EpochTracker:
    """Groups MSM messages of one stream by epoch (GPST TOW, 50 ms bins)."""
    def __init__(self, role):
        self.role = role
        self.open = OrderedDict()
        self.done = deque(maxlen=1500)
        self.index = OrderedDict()
        self.last_tow = None
        self.pending_other = []

    def add_msm(self, t, info, length):
        tow = info.get('tow_ms')
        if tow is None and info['system'] == 'GLO' and self.last_tow is not None:
            tow = rtcm3.tow_from_glo_tod(info['epoch_raw'][1], self.last_tow)
        if tow is None:
            return None
        if info['system'] != 'GLO':
            self.last_tow = tow
        key = int(round(tow / 50.0))
        ep = self.open.get(key)
        if ep is None:
            ep = {'key': key, 'tow': tow, 't_first': t, 't_last': t, 'types': {}, 'other': {},
                  'bytes': 0, 'sats': {}, 'cells': 0, 'end_seen': False, 'stations': set()}
            for other_t, mt, olen in self.pending_other:
                if t - other_t < 1.0:
                    ep['other'][mt] = olen
                    ep['bytes'] += olen
            self.pending_other = []
            self.open[key] = ep
        ep['t_last'] = max(ep['t_last'], t)
        ep['types'][info['type']] = length
        ep['bytes'] += length
        ep['sats'][info['system']] = len(info['sats'])
        ep['cells'] += len(info['cells'])
        ep['stations'].add(info.get('station'))
        if info.get('mmb') == 0:
            ep['end_seen'] = True
        return ep

    def add_other(self, t, mt, length):
        for ep in reversed(self.open.values()):
            if t - ep['t_last'] < 0.3 and not ep['end_seen']:
                ep['other'][mt] = length
                ep['bytes'] += length
                return
        self.pending_other = [p for p in self.pending_other if t - p[0] < 1.0]
        self.pending_other.append((t, mt, length))

    def close(self, now):
        closed = []
        for key in list(self.open):
            ep = self.open[key]
            if now - ep['t_last'] > EPOCH_CLOSE_S:
                del self.open[key]
                self.done.append(ep)
                self.index[key] = ep
                while len(self.index) > 1500:
                    self.index.popitem(last=False)
                closed.append(ep)
        return closed

    def find(self, key):
        return self.open.get(key) or self.index.get(key)

    def interval_ms(self):
        tows = [ep['tow'] for ep in list(self.done)[-30:]]
        diffs = [(b - a) % rtcm3.WEEK_MS for a, b in zip(tows, tows[1:])]
        diffs = [d for d in diffs if 0 < d < 10000]
        return _median(diffs)


class RpState:
    def __init__(self):
        self.stat = None
        self.stat_t = None
        self.prev_txb = None
        self.tx_per_sec = Counter()
        self.stat_hist = deque(maxlen=3600)
        self.fw = None
        self.boot = None
        self.lora_check = None
        self.events = deque(maxlen=300)
        self.lines = 0
        self.max_drop = 0

    def handle(self, t, line):
        if not line.startswith('RP '):
            return None
        self.lines += 1
        parts = line.split()
        kind = parts[1] if len(parts) > 1 else ''
        kv = {k: v.strip('"') for k, v in RP_KV.findall(line)}
        raw = re.search(r' raw=(.*?) skipped=', line)
        if raw:
            kv['raw'] = raw.group(1)
        if kind == 'stat':
            self.stat, self.stat_t = kv, t
            self.stat_hist.append((t, kv))
            try:
                txb = int(kv.get('txB', '0'))
                if self.prev_txb is not None and txb >= self.prev_txb:
                    self.tx_per_sec[int(t)] += txb - self.prev_txb
                self.prev_txb = txb
                self.max_drop = max(self.max_drop, int(kv.get('drop', '0')))
            except ValueError:
                pass
            if kv.get('lora_check'):
                self.lora_check = kv['lora_check']
        elif kind in ('boot', 'monitor'):
            self.fw = kv.get('fw', self.fw)
            self.boot = kv.get('boot', self.boot)
            self.lora_check = kv.get('lora_check', self.lora_check)
            self.events.append((t, line))
        elif kind == 'lora':
            if 'check OK' in line:
                self.lora_check = 'OK'
            elif 'NO_REPLY' in line:
                self.lora_check = 'NO_REPLY'
            self.events.append((t, line))
        elif kind not in ('forward', 'frame'):
            self.events.append((t, line))
        return kind, kv


# ============================================================================ engine
class Engine:
    def __init__(self, session: SessionLog | None = None):
        self.lock = threading.RLock()
        self.session = session
        self.splitters = {r: StreamSplitter() for r in ROLES}
        self.ports = {r: PortState(r) for r in ROLES}
        self.bridge_source = None        # None | 'lora' | 'base_rtk'
        self.bridge_raw = False
        self.writer = None               # callable(role, bytes) -> int | None
        self.frame_seq = 0
        self.frames = deque(maxlen=4000)
        self.type_stats = {}
        self.pending = {}
        self.pending_order = deque()
        self.delivery = deque(maxlen=40000)
        self.match_stats = {}
        self.epochs = {'base_rtk': EpochTracker('base_rtk'), 'lora': EpochTracker('lora')}
        self.compare_queue = deque()
        self.lora_queue = deque()
        self.compares = deque(maxlen=3600)
        self.obs = {'base_rtk': ObsState(), 'lora': ObsState()}
        self.base_pos = {}
        self.station_ids = {r: Counter() for r in ROLES}
        self.base_nmea = NmeaState()
        self.rover = NmeaState()
        self.rp = RpState()
        self.clock = GnssClock()
        self.bridge = {'bytes': 0, 'frames': 0, 'errors': 0, 'skipped': 0, 'last_t': None,
                       'last_error': '', 'sec': Counter()}
        self.lora_at = {}
        self.lora_at_status = ''
        self.events = deque(maxlen=800)
        self.lines = {r: deque(maxlen=800) for r in ROLES}
        self.line_seq = 0
        self.checks = []
        self.active_checks = []
        self.verdict = ('na', '等待資料…')
        self.history = deque(maxlen=3600)
        self.last_history_sec = None
        self.last_diag_t = 0.0
        self.now_fn = time.time
        self.started = None
        self.verdict_counts = Counter()

    # ------------------------------------------------------------------ inputs
    def on_status(self, role, kind, text='', t=None, extra=None):
        t = t or self.now_fn()
        with self.lock:
            port = self.ports[role]
            if kind == 'open':
                port.open, port.device, port.open_since = True, text, t
                port.status = f'已連線 {text}'
                self.event(t, 'info', f'{ROLE_LABEL[role]} 連線 {text}')
            elif kind in ('closed', 'error'):
                if port.open or kind == 'error':
                    self.event(t, 'warn' if kind == 'error' else 'info',
                               f'{ROLE_LABEL[role]} {"錯誤" if kind == "error" else "中斷"} {text}')
                port.open = False
                port.status = ('錯誤: ' if kind == 'error' else '未連線 ') + text
            elif kind == 'lora_at':
                self.lora_at.update(extra or {})
                self.lora_at_status = text
                self.event(t, 'info', f'LoRa AT: {text} {extra or ""}')
                self._line(role, t, f'[AT] {text} {extra or ""}')
            elif kind == 'info':
                port.status = text
                self._line(role, t, f'[程式] {text}')

    def on_bytes(self, role, t, data):
        with self.lock:
            if self.started is None:
                self.started = t
            port = self.ports[role]
            port.total += len(data)
            port.sec_bytes[int(t)] += len(data)
            port.last_rx = t
            if self.session:
                self.session.raw(role, t, data)
            if self.bridge_raw and role == self.bridge_source:
                self._bridge_write(t, data, None)
            for item in self.splitters[role].feed(data, t):
                self._item(role, t, item)

    def tick(self, now=None):
        now = now or self.now_fn()
        with self.lock:
            for role in ROLES:
                for item in self.splitters[role].flush(now):
                    self._item(role, now, item)
            self._expire_matches(now)
            for role, tracker in self.epochs.items():
                for ep in tracker.close(now):
                    self._epoch_closed(role, ep)
            self._compare_epochs(now)
            sec = int(now)
            if self.last_history_sec is None:
                self.last_history_sec = sec - 1
            while self.last_history_sec < sec - 1:
                self.last_history_sec += 1
                self._history_entry(self.last_history_sec)
            if now - self.last_diag_t >= 1.0:
                self.last_diag_t = now
                self._diagnose(now)
                for port in self.ports.values():
                    for s in [s for s in port.sec_bytes if s < sec - 1200]:
                        del port.sec_bytes[s]
            if self.session:
                self.session.flush(now)

    def send_command(self, role, body):
        data = nmea.build_command(body)
        t = self.now_fn()
        with self.lock:
            if not self.writer:
                return False, '沒有開啟任何埠'
            try:
                n = self.writer(role, data)
            except Exception as exc:  # noqa: BLE001 - shown to the user
                return False, str(exc)
            if n is None:
                return False, f'{ROLE_LABEL[role]} 沒有連線'
            text = data.decode().strip()
            self._line(role, t, f'>> {text}')
            if self.session:
                self.session.line(role, t, text, 'TX')
                self.session.row('tx_commands.csv', ['host_time', 'role', 'command'], [f'{t:.3f}', role, text])
            self.event(t, 'info', f'送出 {ROLE_LABEL[role]}: {text}')
            return True, text

    def event(self, t, level, text):
        self.events.append((t, level, text))
        if self.session:
            self.session.event(t, level, text)

    # ------------------------------------------------------------------ parsing
    def _line(self, role, t, text):
        self.line_seq += 1
        self.lines[role].append((self.line_seq, t, text))

    def _item(self, role, t, item):
        kind = item[0]
        port = self.ports[role]
        if kind in ('rtcm', 'rtcm_bad'):
            self._frame(role, t, item[1], kind == 'rtcm')
        elif kind == 'nmea':
            port.nmea += 1
            self._nmea(role, t, item[1])
        elif kind == 'text':
            port.text += 1
            self._text(role, t, item[1])
        elif kind == 'ubx':
            port.ubx += 1
            info = ubx.decode(item[1], item[2], item[3])
            if role == 'rover':
                self.rover.handle_ubx(t, info)
            elif role == 'base_rtk':
                self.base_nmea.handle_ubx(t, info)
            self._line(role, t, f'UBX {info["name"]} {len(item[3])}B')
        elif kind == 'junk':
            port.junk += len(item[1])
            port.junk_log.append((t, len(item[1])))
            sample = item[1][:48].hex(' ')
            self._line(role, t, f'?? 無法辨識 {len(item[1])}B: {sample}{" …" if len(item[1]) > 48 else ""}')
            if self.session:
                self.session.line(role, t, f'JUNK {len(item[1])}B {item[1].hex()}')

    def _frame(self, role, t, frame, ok):
        port = self.ports[role]
        self.frame_seq += 1
        mt = rtcm3.message_type(frame)
        if ok:
            info = rtcm3.decode_frame(frame)
            port.frames_ok += 1
        else:
            info = {'type': mt, 'name': rtcm3.message_name(mt), 'length': len(frame)}
            port.frames_bad += 1
            port.bad_log.append((t, len(frame)))
        rec = {'seq': self.frame_seq, 't': t, 'role': role, 'type': mt, 'name': info.get('name', ''),
               'len': len(frame), 'ok': ok, 'station': info.get('station'), 'tow': info.get('tow_ms'),
               'nsat': len(info['sats']) if 'sats' in info else None,
               'ncell': len(info['cells']) if 'cells' in info else None,
               'mmb': info.get('mmb'), 'summary': rtcm3.summarize(info) if ok else 'CRC 錯誤/不完整',
               'status': '', 'latency': None, 'bytes': frame, 'info': info if ok else None}
        self.frames.append(rec)
        stats = self.type_stats.setdefault((role, mt), {'count': 0, 'bytes': 0, 'bad': 0, 'min': None,
                                                        'max': None, 'last_t': None, 'times': deque(maxlen=120)})
        stats['count'] += 1
        stats['bytes'] += len(frame)
        stats['last_t'] = t
        stats['times'].append(t)
        stats['min'] = len(frame) if stats['min'] is None else min(stats['min'], len(frame))
        stats['max'] = len(frame) if stats['max'] is None else max(stats['max'], len(frame))
        if not ok:
            stats['bad'] += 1
        if ok and info.get('station') is not None:
            self.station_ids[role][info['station']] += 1
        if ok and self.session:
            self.session.rtcm(role, frame)
        if ok and role in ('base_rtk', 'lora'):
            if role == 'base_rtk':
                self._base_sent(rec, frame)
            else:
                self._lora_received(rec, frame)
            if 'cells' in info and not info.get('decode_error'):
                self.epochs[role].add_msm(t, info, len(frame))
                slips = self.obs[role].update(t, info)
                self._log_obs(role, t, info, slips)
            else:
                self.epochs[role].add_other(t, mt, len(frame))
            if mt in (1005, 1006) and info.get('llh'):
                self.base_pos[role] = dict(info, t=t)
        if ok and not self.bridge_raw and role == self.bridge_source:
            self._bridge_write(t, frame, mt)
        flag = 'OK ' if ok else 'BAD'
        self._line(role, t, f'RTCM {mt} {flag} {len(frame)}B {rec["summary"]}')
        if self.session:
            self.session.row('frames.csv',
                             ['host_time', 'seq', 'role', 'type', 'name', 'bytes', 'crc_ok', 'station',
                              'gpst_tow_ms', 'mmb', 'n_sat', 'n_cell', 'summary', 'hex'],
                             [f'{t:.3f}', rec['seq'], role, mt, rec['name'], len(frame), int(ok),
                              rec['station'], rec['tow'], rec['mmb'], rec['nsat'], rec['ncell'],
                              rec['summary'], frame.hex()])

    def _log_obs(self, role, t, info, slips):
        if not self.session:
            return
        slipset = set(slips)
        header = ['host_time', 'gpst_tow_ms', 'msg', 'sat', 'code', 'band', 'cnr_dbhz', 'lock_ms',
                  'half_cycle', 'phase_valid', 'pr_valid', 'pseudorange_m', 'slip']
        for cell in info['cells']:
            self.session.row(f'obs_{role}.csv', header, [
                f'{t:.3f}', info.get('tow_ms'), info['type'], rtcm3.sat_name(cell['sat']), cell['code'],
                cell['band'], cell.get('cnr'), cell.get('lock_ms'), cell.get('half_cycle'),
                int(cell.get('ph_valid', False)), int(cell.get('pr_valid', False)),
                f'{cell["pr_m"]:.2f}' if cell.get('pr_m') else '',
                int((cell['sat'], cell['code']) in slipset)])

    def _nmea(self, role, t, line):
        msg = nmea.parse(line)
        if msg is None:
            return
        port = self.ports[role]
        if msg['cs_ok'] is False:
            port.nmea_bad += 1
        self._line(role, t, line + ('' if msg['cs_ok'] is not False else '   <-- checksum 錯'))
        if self.session:
            self.session.line(role, t, line)
        if role == 'rover':
            for old, new in self.rover.handle(t, msg):
                old_text = nmea.FIX_QUALITY.get(old, ('-',))[0] if old is not None else '開始'
                new_text = nmea.FIX_QUALITY.get(new, (str(new),))[0]
                level = 'ok' if new == 4 else ('warn' if new in (5, 2) else 'bad')
                self.event(t, level, f'ROVER 定位狀態 {old_text} -> {new_text}')
            if msg['kind'] == 'GGA' and msg.get('utc'):
                self.clock.update(t, msg['utc'], 'rover')
                self._log_rover(t, msg)
            if msg['kind'] == 'GSV' and msg.get('num') == msg.get('total') and self.session:
                self._log_rover_gsv(t, msg)
        elif role == 'base_rtk':
            self.base_nmea.handle(t, msg)
            if msg['kind'] == 'GGA' and msg.get('utc') and (
                    self.clock.source != 'rover' or self.rover.gga_t is None or t - self.rover.gga_t > 5):
                self.clock.update(t, msg['utc'], 'base')
        if msg['kind'] in ('PLSR',) or msg['kind'].startswith('PAIR'):
            self.event(t, 'info', f'{ROLE_LABEL[role]} 回覆 {line}')

    def _log_rover(self, t, msg):
        if not self.session:
            return
        p = self.rover.plshd or {}
        self.session.row('rover_status.csv',
                         ['host_time', 'utc', 'quality', 'quality_text', 'n_sat', 'hdop', 'age_s', 'ref_id',
                          'lat', 'lon', 'alt', 'plshd_valid', 'ant1_sats', 'ant2_sats', 'heading',
                          'bridge_source'],
                         [f'{t:.3f}', msg.get('utc'), msg.get('quality'),
                          nmea.FIX_QUALITY.get(msg.get('quality'), ('?',))[0], msg.get('nsat'),
                          msg.get('hdop'), msg.get('age'), msg.get('ref_id'), msg.get('lat'),
                          msg.get('lon'), msg.get('alt'), p.get('valid'), p.get('sats_ant1'),
                          p.get('sats_ant2'), p.get('heading'), self.bridge_source or 'none'])

    def _log_rover_gsv(self, t, msg):
        for key, entry in self.rover.sats.items():
            if entry.get('t') != t:
                continue
            for band, (cn0, bt) in entry['bands'].items():
                if bt == t:
                    self.session.row('rover_sats.csv',
                                     ['host_time', 'sat', 'band', 'elev', 'az', 'cn0'],
                                     [f'{t:.3f}', rtcm3.sat_name(key), band, entry.get('elev'),
                                      entry.get('az'), cn0])

    def _text(self, role, t, line):
        self._line(role, t, line)
        if self.session:
            self.session.line(role, t, line)
        if role == 'base_rp':
            result = self.rp.handle(t, line)
            if result and result[0] in ('boot', 'monitor'):
                self.event(t, 'info', f'RP2040: {line}')
            elif result and result[0] == 'lora' and 'check' in line:
                self.event(t, 'ok' if 'OK' in line else 'bad', f'RP2040: {line}')

    # ------------------------------------------------------------------ matching base -> LoRa
    def _base_sent(self, rec, frame):
        self.pending.setdefault(frame, deque()).append(rec)
        self.pending_order.append((rec['t'], frame, rec))
        ms = self.match_stats.setdefault(rec['type'], Counter())
        ms['sent'] += 1
        ms['sent_bytes'] += rec['len']

    def _lora_received(self, rec, frame):
        queue = self.pending.get(frame)
        base_rec = None
        if queue:
            # Identical frames repeat (1005 every second): take the newest one sent before now.
            for cand in reversed(queue):
                if cand['t'] <= rec['t'] + 0.05:
                    base_rec = cand
                    break
        if base_rec is not None:
            queue.remove(base_rec)
            if not queue:
                del self.pending[frame]
            latency = rec['t'] - base_rec['t']
            base_rec['status'], base_rec['latency'] = '已送達', latency
            rec['status'], rec['latency'] = '對到基站', latency
            ms = self.match_stats.setdefault(rec['type'], Counter())
            ms['delivered'] += 1
            ms['lat_sum'] += latency
            ms['lat_max'] = max(ms['lat_max'], latency)
            self.delivery.append((base_rec['t'], rec['type'], rec['len'], True, latency, base_rec['tow']))
            self._log_delivery(base_rec, '已送達', latency)
        elif self.ports['base_rtk'].open:
            rec['status'] = '基站沒有這筆'

    def _expire_matches(self, now):
        lora = self.ports['lora']
        while self.pending_order and now - self.pending_order[0][0] > MATCH_TIMEOUT_S:
            t0, frame, rec = self.pending_order.popleft()
            if rec['status']:
                continue
            queue = self.pending.get(frame)
            if queue and rec in queue:
                queue.remove(rec)
                if not queue:
                    del self.pending[frame]
            if lora.open and lora.open_since is not None and lora.open_since < t0 - 0.5:
                rec['status'] = '遺失'
                ms = self.match_stats.setdefault(rec['type'], Counter())
                ms['lost'] += 1
                ms['lost_bytes'] += rec['len']
                self.delivery.append((t0, rec['type'], rec['len'], False, None, rec['tow']))
                self._log_delivery(rec, '遺失', None)
            else:
                rec['status'] = '(LoRa 未連線)'

    def _log_delivery(self, rec, status, latency):
        if self.session:
            self.session.row('delivery.csv',
                             ['base_host_time', 'base_seq', 'type', 'bytes', 'gpst_tow_ms', 'status',
                              'latency_ms'],
                             [f'{rec["t"]:.3f}', rec['seq'], rec['type'], rec['len'], rec['tow'], status,
                              f'{latency * 1000:.0f}' if latency is not None else ''])

    # ------------------------------------------------------------------ epochs
    def _epoch_closed(self, role, ep):
        host_epoch = self.clock.host_time_of_tow(ep['tow'])
        ep['delay_ms'] = (ep['t_last'] - host_epoch) * 1000 if host_epoch else None
        ep['span_ms'] = (ep['t_last'] - ep['t_first']) * 1000
        if role == 'base_rtk':
            self.compare_queue.append(ep)
        else:
            self.lora_queue.append(ep)
        if self.session:
            self.session.row('epochs.csv',
                             ['role', 'gpst_tow_ms', 'gpst', 'host_first', 'host_last', 'span_ms',
                              'delay_after_epoch_ms', 'msm_types', 'other_types', 'bytes', 'sats_by_system',
                              'cells', 'last_msg_seen(mmb=0)', 'stations'],
                             [role, ep['tow'], rtcm3.format_tow(ep['tow']), f'{ep["t_first"]:.3f}',
                              f'{ep["t_last"]:.3f}', f'{ep["span_ms"]:.0f}',
                              f'{ep["delay_ms"]:.0f}' if ep['delay_ms'] is not None else '',
                              ' '.join(map(str, sorted(ep['types']))), ' '.join(map(str, sorted(ep['other']))),
                              ep['bytes'], ' '.join(f'{k}:{v}' for k, v in sorted(ep['sats'].items())),
                              ep['cells'], int(ep['end_seen']), ' '.join(map(str, sorted(ep['stations'], key=str)))])

    def _learned_types(self):
        recent = list(self.epochs['lora'].done)[-30:]
        if not recent:
            return set()
        counts = Counter()
        for ep in recent:
            counts.update(set(ep['types']) | set(ep['other']))
        return {mt for mt, n in counts.items() if n >= 0.6 * len(recent)}

    def _compare_epochs(self, now):
        lora = self.ports['lora']
        while self.compare_queue and now - self.compare_queue[0]['t_last'] > COMPARE_DELAY_S:
            ep = self.compare_queue.popleft()
            if not lora.open or lora.open_since is None or lora.open_since > ep['t_first'] - 0.5:
                continue
            lep = self.epochs['lora'].find(ep['key'])
            sent = set(ep['types']) | set(ep['other'])
            got = (set(lep['types']) | set(lep['other'])) if lep else set()
            self._add_compare(ep['tow'], ep['t_first'], sent, got, ep, lep, 'base')
        # Without a base port, judge LoRa epochs against the message set it normally has.
        if not self.ports['base_rtk'].open:
            expected = self._learned_types()
            interval = self.epochs['lora'].interval_ms()
            while self.lora_queue:
                lep = self.lora_queue.popleft()
                if self.compares and interval and self.compares[-1]['basis'] == 'learned':
                    gap = (lep['tow'] - self.compares[-1]['tow']) % rtcm3.WEEK_MS
                    for k in range(1, min(int(round(gap / interval)), 30)):
                        tow = (self.compares[-1]['tow'] + interval) % rtcm3.WEEK_MS
                        self._add_compare(tow, lep['t_first'], expected, set(), None, None, 'learned')
                got = set(lep['types']) | set(lep['other'])
                self._add_compare(lep['tow'], lep['t_first'], expected or got, got, None, lep, 'learned')
        else:
            self.lora_queue.clear()

    def _add_compare(self, tow, t, sent, got, bep, lep, basis):
        missing = sorted(sent - got)
        rec = {'tow': tow, 't': t, 'sent': sorted(sent), 'got': sorted(got), 'missing': missing,
               'complete': not missing and bool(got), 'basis': basis,
               'base_bytes': bep['bytes'] if bep else None, 'lora_bytes': lep['bytes'] if lep else 0,
               'base_sats': dict(bep['sats']) if bep else (dict(lep['sats']) if lep else {}),
               'delay_ms': lep.get('delay_ms') if lep else None,
               'span_ms': lep.get('span_ms') if lep else None}
        self.compares.append(rec)
        if self.session:
            self.session.row('epoch_delivery.csv',
                             ['gpst_tow_ms', 'gpst', 'basis', 'sent_types', 'received_types', 'missing_types',
                              'complete', 'base_bytes', 'lora_bytes', 'lora_delay_ms', 'lora_span_ms'],
                             [tow, rtcm3.format_tow(tow), basis, ' '.join(map(str, rec['sent'])),
                              ' '.join(map(str, rec['got'])), ' '.join(map(str, missing)), int(rec['complete']),
                              rec['base_bytes'], rec['lora_bytes'],
                              f'{rec["delay_ms"]:.0f}' if rec['delay_ms'] is not None else '',
                              f'{rec["span_ms"]:.0f}' if rec['span_ms'] is not None else ''])

    # ------------------------------------------------------------------ bridge
    def _bridge_write(self, t, data, mt):
        if not self.writer:
            return
        try:
            n = self.writer('rover', data)
        except Exception as exc:  # noqa: BLE001
            self.bridge['errors'] += 1
            self.bridge['last_error'] = str(exc)
            return
        if n is None:
            self.bridge['skipped'] += 1
            return
        self.bridge['bytes'] += len(data)
        self.bridge['sec'][int(t)] += len(data)
        self.bridge['last_t'] = t
        if mt is not None:
            self.bridge['frames'] += 1
        if self.session:
            self.session.row('bridge.csv', ['host_time', 'source', 'type', 'bytes'],
                             [f'{t:.3f}', self.bridge_source, mt if mt is not None else 'raw', len(data)])

    # ------------------------------------------------------------------ analysis helpers
    def fed_role(self, now):
        if self.bridge_source in ('lora', 'base_rtk'):
            return self.bridge_source
        for role in ('lora', 'base_rtk'):
            if self.obs[role].last_t and now - self.obs[role].last_t < 5:
                return role
        return None

    def quality_role(self, now):
        for role in ('base_rtk', 'lora'):
            if self.obs[role].last_t and now - self.obs[role].last_t < 5:
                return role
        return None

    def common_sats(self, now, role=None, stale=SAT_STALE_S):
        role = role or self.fed_role(now)
        rover = self.rover.fresh_sats(now)
        base = self.obs[role].fresh(now, stale) if role else {}
        rows = {}
        for key in set(rover) | set(base):
            rb = rover.get(key, {}).get('bands', {})
            bb = self.obs[role].bands(base[key]) if key in base else {}
            row = {'key': key, 'rover': rover.get(key), 'base': bb, 'used': key in self.rover.used}
            row['l1'] = (rb.get('L1') or 0) > 0 and (bb.get('L1', {}).get('cnr') or 0) > 0
            row['l5'] = (rb.get('L5') or 0) > 0 and (bb.get('L5', {}).get('cnr') or 0) > 0
            rows[key] = row
        return role, rows

    def _history_entry(self, sec):
        q = self.rover.gga.get('quality') if self.rover.gga and self.rover.gga_t and sec - self.rover.gga_t < 3 else None
        age = self.rover.gga.get('age') if q is not None else None
        last = self.compares[-1] if self.compares and sec - self.compares[-1]['t'] < 15 else None
        entry = {'t': sec, 'q': q, 'age': age,
                 'base': self.ports['base_rtk'].sec_bytes.get(sec, 0),
                 'lora': self.ports['lora'].sec_bytes.get(sec, 0),
                 'rover_rx': self.ports['rover'].sec_bytes.get(sec, 0),
                 'bridge': self.bridge['sec'].get(sec, 0),
                 'rp_tx': self.rp.tx_per_sec.get(sec, 0),
                 'complete': last['complete'] if last else None,
                 'common': getattr(self, '_last_common_dual', None),
                 'verdict': self.verdict[1][:60]}
        self.history.append(entry)
        if self.session:
            self.session.row('diagnosis.csv',
                             ['second', 'rover_quality', 'age_s', 'base_Bps', 'lora_Bps', 'bridge_Bps',
                              'rp_to_lora_Bps', 'last_epoch_complete', 'common_dual_freq_sats', 'verdict'],
                             [sec, q, age, entry['base'], entry['lora'], entry['bridge'], entry['rp_tx'],
                              '' if entry['complete'] is None else int(entry['complete']), entry['common'],
                              self.verdict[1]])
        for s in [s for s in self.bridge['sec'] if s < sec - 1200]:
            del self.bridge['sec'][s]
        for s in [s for s in self.rp.tx_per_sec if s < sec - 1200]:
            del self.rp.tx_per_sec[s]

    # ------------------------------------------------------------------ diagnosis
    def _diagnose(self, now):
        checks = []

        def add(key, level, title, detail):
            checks.append({'key': key, 'level': level, 'title': title, 'detail': detail})

        ports = self.ports
        rover = self.rover
        gga = rover.gga if rover.gga_t and now - rover.gga_t < 3 else None
        q = gga.get('quality') if gga else None

        # 1. RTK-DUAL link -------------------------------------------------------------
        rp = ports['rover']
        if not rp.open:
            add('rover_link', 'na', 'ROVER RTK-DUAL 連線', '沒有開 RTK-DUAL 的埠，看不到 FIX 狀態與 ROVER 衛星。')
        elif rp.last_rx is None or now - rp.last_rx > 3:
            add('rover_link', 'bad', 'ROVER RTK-DUAL 連線',
                '埠開著但 3 秒沒有任何資料。確認鮑率 115200 8N1（RTK-DUAL-A/B 出廠值；-C 是 460800 UBX）。'
                'RTK-DUAL datasheet 第 6 節註 1：上電時接頭若有接觸彈跳，模組可能不工作，要把 VCC 和 V_BCKP 都斷電再上電。')
        elif gga is None and rover.ubx_t and now - rover.ubx_t < 3:
            pvt = rover.ubx.get('NAV-PVT', {})
            add('rover_link', 'info', 'ROVER RTK-DUAL 連線',
                f'收到 UBX（{", ".join(rover.ubx)}），這是 RTK-DUAL-C 或設了 $PLSC,UBXMSK 的格式。'
                f'NAV-PVT：{pvt.get("fix_text", "-")}，{pvt.get("carr_text", "-")}，修正齡期 {pvt.get("correction_age", "-")}')
        elif gga is None:
            add('rover_link', 'bad', 'ROVER RTK-DUAL 連線',
                f'有資料（{rp.bps(now):.0f} B/s）但沒有 GGA。NMEA {rp.nmea} 行，checksum 錯 {rp.nmea_bad}，'
                f'無法辨識 {rp.junk} B → 多半是鮑率不對。')
        else:
            n_gga = sum(1 for h in rover.gga_hist if now - h[0] < 10)
            bad_ratio = _pct(rp.nmea_bad, rp.nmea) or 0
            level = 'warn' if bad_ratio > 1 else 'ok'
            add('rover_link', level, 'ROVER RTK-DUAL 連線',
                f'GGA {n_gga / 10:.1f} Hz（datasheet 預設 GGA/RMC/HDT/PLSHD 2 Hz、GSA/GSV 1 Hz），'
                f'checksum 錯 {bad_ratio:.2f}%。')

        # 2. Fix status ------------------------------------------------------------------
        if q is None:
            add('fix', 'na', 'ROVER 定位狀態', '還沒有 GGA。')
        else:
            text = nmea.FIX_QUALITY.get(q, (str(q), '?'))
            total = sum(rover.quality_time.values()) or 1
            share = ' / '.join(f'{nmea.FIX_QUALITY.get(k, (str(k),))[0]} {100 * v / total:.0f}%'
                               for k, v in sorted(rover.quality_time.items(), key=lambda kv: -kv[1]))
            ttff = (f'，第一次 FIXED 在開始後 {rover.first_fixed_t - rover.first_t:.0f} 秒'
                    if rover.first_fixed_t else '，本次紀錄還沒 FIXED 過')
            detail = {4: 'RTK 固定解（cm 級）。',
                      5: 'RTK 浮點解：載波相位有在用，但整數模糊度還沒固定。',
                      2: 'DGPS：RTK-DUAL 有吃到修正，但只做了碼（偽距）差分，載波相位 RTK 沒有成立。',
                      1: '單點定位：完全沒有使用基站修正。',
                      0: '沒有定位。',
                      6: '推算定位。'}.get(q, '')
            level = 'ok' if q == 4 else ('warn' if q == 5 else 'bad')
            add('fix', level, f'ROVER 定位狀態：{text[0]}',
                f'{detail} 衛星 {gga.get("nsat")} 顆、HDOP {gga.get("hdop")}。累計 {share}{ttff}。')

        # 3. Correction age ---------------------------------------------------------------
        feeding = self.bridge_source is not None and self.bridge['last_t'] and now - self.bridge['last_t'] < 5
        if gga:
            age = gga.get('age')
            ref = gga.get('ref_id') or '-'
            if age is None:
                if q == 1 and feeding:
                    add('age', 'bad', '修正資料齡期（GGA 第 13 欄）',
                        'RTCM 有寫進 RTK-DUAL，但 GGA 沒有齡期、定位是單點 → RTK-DUAL 沒有採用。'
                        '可能原因：訊息不完整/缺 1005、站號不一致、寫到錯的埠或鮑率不對。')
                elif q in (2, 4, 5):
                    add('age', 'info', '修正資料齡期（GGA 第 13 欄）', 'GGA 沒有填齡期欄位。')
                else:
                    add('age', 'na', '修正資料齡期（GGA 第 13 欄）', '目前沒有使用修正，GGA 齡期是空的。')
            else:
                level = 'ok' if age <= 2.0 else ('warn' if age <= 5.0 else 'bad')
                ages = [h[4] for h in rover.gga_hist if now - h[0] < 60 and h[4] is not None]
                add('age', level, '修正資料齡期（GGA 第 13 欄）',
                    f'現在 {age:.1f} 秒，近 60 秒中位數 {_median(ages) or 0:.1f}、最大 {max(ages) if ages else 0:.1f} 秒，'
                    f'參考站號 {ref}。基站 1 Hz 時正常應在 0~1.5 秒；越大代表修正一直斷斷續續。')

        # 4. RTCM into the rover ------------------------------------------------------------
        if self.bridge_source:
            rate = sum(self.bridge['sec'].get(s, 0) for s in range(int(now) - 10, int(now))) / 10
            src = ROLE_LABEL[self.bridge_source]
            if not ports['rover'].open:
                add('feed', 'bad', 'RTCM 寫進 RTK-DUAL', f'轉發來源是 {src}，但 RTK-DUAL 埠沒開。')
            elif not ports[self.bridge_source].open:
                add('feed', 'warn', 'RTCM 寫進 RTK-DUAL',
                    f'選了「{src} → RTK-DUAL」但 {src} 埠沒連線。如果 LoRa 模組是直接接在 RTK-DUAL 上，請改選「不轉發」。')
            elif rate == 0:
                add('feed', 'bad', 'RTCM 寫進 RTK-DUAL',
                    f'近 10 秒沒有寫任何 RTCM 進 RTK-DUAL（來源 {src}）。錯誤 {self.bridge["errors"]} 次 {self.bridge["last_error"]}')
            else:
                add('feed', 'ok', 'RTCM 寫進 RTK-DUAL',
                    f'{rate:.0f} B/s，來源 {src}（{"原始位元組" if self.bridge_raw else "只送 CRC 正確的完整訊框"}），'
                    f'累計 {self.bridge["frames"]} 個訊框 / {self.bridge["bytes"]} B，寫入錯誤 {self.bridge["errors"]}。')
        else:
            add('feed', 'info', 'RTCM 寫進 RTK-DUAL',
                '沒有轉發：假設 LoRa 模組直接接在 RTK-DUAL 的 UART1/UART0。程式只能從 GGA 齡期判斷 RTK-DUAL 有沒有收到。'
                '若 LoRa 同時也接到筆電，兩邊看到的是同一份資料。')

        # 5. Base output -------------------------------------------------------------------
        base = ports['base_rtk']
        btr = self.epochs['base_rtk']
        if not base.open:
            add('base_out', 'na', '基站 RTK-1612 輸出', '沒有接基站 RTK 的 micro-USB：無法知道基站「送了什麼」，只能從 LoRa 收到的推測。')
        elif base.last_rx is None or now - base.last_rx > 3:
            add('base_out', 'bad', '基站 RTK-1612 輸出',
                '3 秒沒有資料。RTK-1612 datasheet 第 6 節註 2：電源異常後模組可能不工作，要把 V_BCKP 也重新上電；'
                '確認 MCBASE 是 1（基站模式才會輸出 RTCM）。')
        else:
            recent = [ep for ep in btr.done if now - ep['t_last'] < 30]
            types = Counter()
            for ep in recent:
                types.update(set(ep['types']) | set(ep['other']))
            seen = set(types)
            interval = btr.interval_ms()
            last1005 = self.base_pos.get('base_rtk', {}).get('t')
            parts = [f'{base.bps(now):.0f} B/s', f'epoch 間隔 {interval:.0f} ms' if interval else 'epoch 間隔 -',
                     '訊息 ' + ', '.join(f'{mt}×{n}' for mt, n in sorted(types.items()))]
            level = 'ok'
            missing = DATASHEET_BASE_TYPES - seen
            if missing and recent:
                level = 'warn'
                parts.append(f'datasheet 基站模式應有但沒看到：{sorted(missing)}')
            extra = seen - DATASHEET_BASE_TYPES
            if extra:
                parts.append(f'datasheet 沒列但有送：{sorted(extra)}（1114 = QZSS MSM4）')
            if last1005 is None or now - last1005 > 30:
                level = 'bad'
                parts.append('超過 30 秒沒有 1005（基站座標）→ ROVER 無法做 RTK')
            zero = [ep for ep in recent if sum(ep['sats'].values()) == 0]
            if recent and len(zero) >= len(recent) * 0.5:
                level = 'bad'
                parts.append('MSM 裡是 0 顆衛星：基站還沒追到衛星（天線沒接/室內/剛開機/天線供電）。'
                             '這時 RTK-1612 仍照常送 1005+MSM 空殼，LoRa 看起來正常但沒有可用的觀測量')
            if recent and self.clock.host is not None:
                host_ep = self.clock.host_time_of_tow(recent[-1]['tow'])
                if host_ep is not None and abs(recent[-1]['t_first'] - host_ep) > 10:
                    level = 'bad'
                    parts.append(f'基站 epoch 時間和 GNSS 時間差 {recent[-1]["t_first"] - host_ep:+.0f} 秒（基站時間還沒對上）')
            if base.frames_bad:
                parts.append(f'CRC 錯 {base.frames_bad}')
            if self.base_nmea.counts:
                nm = sum(self.base_nmea.counts.values())
                parts.append(f'同一條 UART 還有 NMEA {nm} 行（RP2040 會當雜訊丟掉，但佔頻寬；datasheet 5.2.9 $PLSC,NMEA,0 可關）')
            if interval and interval < 900:
                level = 'warn'
                parts.append('基站不是 1 Hz：資料量變大，LoRa 傳不完會整批遺失（FIXRATE 1→5 還會重置成出廠設定）')
            if base.bps(now, 30) > 1300:
                level = 'warn'
                parts.append(f'平均 {base.bps(now, 30):.0f} B/s 超過 200B/95ms 實測可全收的 1200 B/s')
            add('base_out', level, '基站 RTK-1612 輸出', '；'.join(parts))

        # 6. RP2040 ---------------------------------------------------------------------------
        rpp = ports['base_rp']
        st = self.rp.stat
        if not rpp.open:
            add('rp', 'na', '基站 RP2040 轉發', '沒有接 RP2040 USB 日誌。')
        elif st is None or now - (self.rp.stat_t or 0) > 3:
            add('rp', 'warn', '基站 RP2040 轉發',
                '沒有收到 "RP stat" 行。韌體只在 USB 的 DTR 為 True 時輸出日誌，請勾 DTR。')
        else:
            try:
                drop, bad, noise = int(st.get('drop', 0)), int(st.get('bad', 0)), int(st.get('noise', 0))
                qn, part, skipped = int(st.get('q', 0)), int(st.get('part', 0)), int(st.get('skipped', 0))
            except ValueError:
                drop = bad = noise = qn = part = skipped = 0
            tx = sum(self.rp.tx_per_sec.get(s, 0) for s in range(int(now) - 10, int(now))) / 10
            level = 'ok'
            parts = [f'RTK→RP2040 {st.get("rxB")} B/s', f'寫給 LoRa UART {tx:.0f} B/s', f'佇列 {qn}',
                     f'累計丟棄 {drop}', f'lora_check={self.rp.lora_check or st.get("lora_check")}',
                     f'pace {st.get("pace")}']
            if self.rp.lora_check == 'NO_REPLY':
                level = 'bad'
                parts.append('開機時 LoRa 沒回 +OK：檢查 LoRa 3.3V/GND/GP4→RXD/TXD→GP5')
            if drop or self.rp.max_drop:
                level = 'warn' if level == 'ok' else level
                parts.append('佇列滿丟掉舊訊框 → LoRa 發送速度跟不上基站產出')
            if bad:
                parts.append(f'本秒 CRC 錯 {bad}')
            if noise:
                parts.append(f'本秒非 RTCM 位元組 {noise}（多半是 RTK-1612 的 NMEA）')
            if part:
                parts.append(f'半包逾時 {part}')
            if skipped:
                parts.append(f'日誌略過 {skipped} 行（不影響轉發）')
            if qn > 8:
                level = 'warn'
            add('rp', level, '基站 RP2040 轉發', '；'.join(parts))

        # 7. LoRa link ---------------------------------------------------------------------------
        lora = ports['lora']
        window = [d for d in self.delivery if now - d[0] < 120 + MATCH_TIMEOUT_S]
        if not lora.open:
            add('lora', 'na', 'LoRa 空中傳輸', '沒有接 ROVER 端 LoRa。')
        elif lora.last_rx is None or now - lora.last_rx > 10:
            add('lora', 'bad', 'LoRa 空中傳輸',
                '埠開著但 10 秒沒收到任何位元組：基站沒在發、兩端頻率/SF/BW/CR/preamble 不同、距離太遠，'
                '或 DTR 把 RYLR998 壓在 reset（本程式開 LoRa 埠預設 DTR=False）。')
        else:
            parts = []
            level = 'ok'
            lbps, bbps = lora.bps(now, 30), base.bps(now, 30) if base.open else None
            parts.append(f'收 {lbps:.0f} B/s' + (f'，基站送 {bbps:.0f} B/s' if bbps else ''))
            if window:
                ok_n = sum(1 for d in window if d[3])
                lost = [d for d in window if not d[3]]
                ratio = _pct(ok_n, len(window))
                lats = sorted(d[4] for d in window if d[3])
                p50 = lats[len(lats) // 2] * 1000 if lats else None
                p95 = lats[int(len(lats) * 0.95)] * 1000 if lats else None
                lost_types = Counter(d[1] for d in lost)
                parts.append(f'近 2 分鐘訊框送達 {ratio:.1f}%（{ok_n}/{len(window)}）')
                if lost:
                    parts.append('遺失 ' + ', '.join(f'{mt}×{n}' for mt, n in sorted(lost_types.items())))
                if p50 is not None:
                    parts.append(f'延遲 中位 {p50:.0f} ms / p95 {p95:.0f} ms')
                level = 'ok' if ratio >= 99 else ('warn' if ratio >= 90 else 'bad')
                if bbps and bbps > 0:
                    deficit = bbps - lbps
                    if deficit > 60:
                        parts.append(f'平均每秒少 {deficit:.0f} B ≈ {deficit / LORA_PACKET_BYTES:.2f} 個 {LORA_PACKET_BYTES} B LoRa 封包')
                lossy = self._lossy_epoch_pattern(now)
                if lossy:
                    parts.append(lossy)
            bad_recent = sum(1 for t, _ in lora.bad_log if now - t < 60)
            junk_recent = sum(n for t, n in lora.junk_log if now - t < 60)
            if bad_recent or junk_recent:
                parts.append(f'近 60 秒斷掉的訊框 {bad_recent}、無法辨識 {junk_recent} B（封包遺失會把訊框切斷）')
                if level == 'ok' and bad_recent > 2:
                    level = 'warn'
            at = self.lora_at
            if at:
                diffs = [f'{k}={at.get(k)}（應為 {v}）' for k, v in LORA_PROFILE.items()
                         if at.get(k) and at.get(k) != v]
                parts.append('AT 讀到 ' + ' '.join(f'{k}={v}' for k, v in at.items()))
                if diffs:
                    level = 'bad'
                    parts.append('設定不一致：' + '；'.join(diffs))
            add('lora', level, 'LoRa 空中傳輸', '；'.join(parts))

        # 8. Epoch completeness ----------------------------------------------------------------
        comps = [c for c in self.compares if now - c['t'] < 60 + COMPARE_DELAY_S]
        fed = self.fed_role(now)
        if self.bridge_source == 'base_rtk':
            add('epochs', 'ok', 'Epoch 完整性（ROVER 實際拿到的）',
                '轉發來源是基站直連（繞過 LoRa）：RTK-DUAL 拿到每個 epoch 的完整訊息。這是對照組。')
        elif comps:
            done = sum(1 for c in comps if c['complete'])
            miss = Counter(mt for c in comps for mt in c['missing'])
            ratio = _pct(done, len(comps))
            basis = '和基站逐 epoch 比對' if comps[-1]['basis'] == 'base' else '和 LoRa 平常收到的訊息組合比對'
            last1005 = self.base_pos.get('lora', {}).get('t')
            level = 'ok' if ratio >= 98 else ('warn' if ratio >= 85 else 'bad')
            detail = (f'近 60 秒 {done}/{len(comps)} 個 epoch 完整（{ratio:.0f}%，{basis}）。'
                      + ('缺：' + ', '.join(f'{mt}×{n}' for mt, n in sorted(miss.items())) + '。' if miss else ''))
            if last1005 is None or now - last1005 > 30:
                level = 'bad'
                detail += 'LoRa 超過 30 秒沒收到 1005（基站座標）！'
            detail += '一個 epoch 缺任何一個系統的 MSM，那個系統的衛星就不能拿來做 RTK。'
            add('epochs', level, 'Epoch 完整性（ROVER 實際拿到的）', detail)
        else:
            add('epochs', 'na', 'Epoch 完整性（ROVER 實際拿到的）', '還沒有足夠的 epoch（需要基站 RTK 或 LoRa 埠有資料）。')

        # 9. Common satellites -----------------------------------------------------------------
        role, rows = self.common_sats(now)
        rover_fresh = self.rover.fresh_sats(now)
        self._last_common_dual = None
        if not rover_fresh or not role:
            add('common', 'na', '基站 ↔ ROVER 共同衛星',
                '需要 ROVER 的 GSV 和基站的 MSM（基站 RTK 埠或 LoRa 埠）。')
        else:
            per = {}
            for row in rows.values():
                sysname = row['key'][0]
                d = per.setdefault(sysname, Counter())
                d['l1'] += row['l1']
                d['l5'] += row['l5']
                d['dual'] += row['l1'] and row['l5']
                d['any'] += row['l1'] or row['l5']
            dual = sum(d['dual'] for d in per.values())
            anyc = sum(d['any'] for d in per.values())
            self._last_common_dual = dual
            # Sky-view check uses the complete base stream when available; a lost LoRa message
            # must not look like a blocked base antenna, so LoRa-only data gets a longer window.
            sky_role = self.quality_role(now) or role
            _, sky_rows = self.common_sats(now, sky_role, SAT_STALE_S if sky_role == 'base_rtk' else 12.0)
            rover_only = sorted((r for r in sky_rows.values() if r['rover'] and not r['base'] and
                                 (r['rover'].get('elev') or 0) >= 20 and
                                 any((c or 0) > 0 for c in r['rover']['bands'].values())),
                                key=lambda r: -(r['rover'].get('elev') or 0))
            level = 'ok' if dual >= 10 else ('warn' if dual >= 6 else 'bad')
            detail = (f'用 {ROLE_LABEL[role]} 的 MSM 比對：共同 {anyc} 顆，其中雙頻（L1+L5）{dual} 顆。'
                      + ' '.join(f'{s} L1:{d["l1"]} L5:{d["l5"]}' for s, d in sorted(per.items(), key=lambda kv: rtcm3.SYSTEM_ORDER.index(kv[0]) if kv[0] in rtcm3.SYSTEM_ORDER else 9)) + '。')
            if rover_only:
                names = ', '.join(f'{rtcm3.sat_name(r["key"])}({r["rover"].get("elev")}°)' for r in rover_only[:12])
                detail += f' ROVER 看得到、仰角 ≥20° 但基站沒有：{names}'
                if len(rover_only) >= 4:
                    detail += ' → 基站天線視野被擋或訊號太弱（看這些衛星的方位就知道哪個方向被擋）。'
                    level = 'warn' if level == 'ok' else level
            add('common', level, '基站 ↔ ROVER 共同衛星', detail)

        # 10. Base signal quality -----------------------------------------------------------------
        qrole = self.quality_role(now)
        cn_gap = None  # median base−rover C/N0 over common satellites, used again by the rover check
        if not qrole:
            add('base_cnr', 'na', '基站訊號品質 (CNR)', '沒有基站 MSM。')
        else:
            obs = self.obs[qrole].fresh(now)
            l1 = [c.get('cnr') for e in obs.values() for c in e['sigs'].values() if c['band'] == 'L1' and c.get('cnr')]
            l5 = [c.get('cnr') for e in obs.values() for c in e['sigs'].values() if c['band'] == 'L5' and c.get('cnr')]
            zero = sum(1 for e in obs.values() for c in e['sigs'].values() if not c.get('cnr'))
            diffs = []
            for key, row in rows.items():
                if row['rover'] and row['base']:
                    for band in ('L1', 'L5'):
                        rc = row['rover']['bands'].get(band)
                        bc = row['base'].get(band, {}).get('cnr')
                        if rc and bc:
                            diffs.append(bc - rc)
            if not obs:
                add('base_cnr', 'bad', f'基站訊號品質 (CNR，{ROLE_LABEL[qrole]})',
                    '基站的 MSM 裡沒有任何衛星觀測量 → ROVER 不可能做 RTK。檢查基站天線、天線供電與天空視野。')
            mean_l1 = statistics.mean(l1) if l1 else None
            mean_l5 = statistics.mean(l5) if l5 else None
            weak = sum(1 for v in l1 + l5 if v < 35)
            level = 'ok'
            if mean_l1 is not None and mean_l1 < 35:
                level = 'bad'
            elif mean_l1 is not None and mean_l1 < 40:
                level = 'warn'
            dmed = cn_gap = _median(diffs)
            detail =(f'{len(obs)} 顆衛星；L1 平均 {mean_l1:.1f} dB-Hz' if mean_l1 is not None else f'{len(obs)} 顆衛星；L1 -')
            detail += f'，L5 平均 {mean_l5:.1f}' if mean_l5 is not None else '，L5 -'
            detail += f'；<35 dB-Hz 的訊號 {weak} 個；CNR=0（未計算）{zero} 個'
            if dmed is not None:
                detail += f'；同一顆衛星 基站−ROVER 中位數 {dmed:+.1f} dB'
                if dmed < -6:
                    level = 'warn' if level == 'ok' else level
                    detail += ' → 基站明顯比 ROVER 弱：基站天線位置、線材、或天線增益/供電不合 datasheet（見 Datasheet 頁）'
            if obs:
                add('base_cnr', level, f'基站訊號品質 (CNR，{ROLE_LABEL[qrole]})', detail + '。')

        # 11. Base carrier-phase continuity ---------------------------------------------------------
        if qrole:
            ob = self.obs[qrole]
            recent = [s for s in ob.slips if now - s[0] < 60]
            strong_slips = [s for s in recent if s[3] >= STRONG_CNR]
            weak_slips = Counter(rtcm3.sat_name(s[1]) for s in recent if s[3] < STRONG_CNR)
            cells = [c for c in ob.cell_log if now - c[0] < 60]
            ncell = sum(c[2] for c in cells)
            nstrong = sum(c[5] for c in cells)
            ph_bad = sum(c[3] for c in cells)
            half = sum(c[4] for c in cells)
            sats = Counter(rtcm3.sat_name(s[1]) for s in strong_slips)
            rate = _pct(len(strong_slips), nstrong) or 0.0
            level = 'ok' if rate < 1 else ('warn' if rate < 5 else 'bad')
            detail = (f'近 60 秒 ≥{STRONG_CNR:.0f} dB-Hz 的訊號 cycle slip（lock time 變小）{len(strong_slips)} 次，'
                      f'佔這些觀測 {rate:.1f}%'
                      + (f'：{", ".join(f"{k}×{v}" for k, v in sats.most_common(8))}' if sats else ''))
            detail += f'；載波相位無效 {_pct(ph_bad, ncell) or 0:.1f}%；半周未解 {_pct(half, ncell) or 0:.1f}%'
            if weak_slips:
                detail += (f'；另有 {sum(weak_slips.values())} 次發生在 <{STRONG_CNR:.0f} dB-Hz 的弱訊號'
                           f'（{", ".join(f"{k}×{v}" for k, v in weak_slips.most_common(5))}），'
                           '多半是低仰角衛星，RTK 幾乎不用，不計入判斷')
            detail += '。'
            if _pct(ph_bad, ncell) and _pct(ph_bad, ncell) > 20:
                level = 'warn' if level == 'ok' else level
                detail += '很多訊號沒有載波相位 → 這些訊號不能做 RTK。'
            if level != 'ok':
                detail += '強訊號也一直 slip，ROVER 的模糊度就一直要重解：檢查基站天線旁的遮蔽、反射面與線材，或基站是否剛重開。'
            add('base_slip', level, f'基站載波相位連續性（{ROLE_LABEL[qrole]}）', detail)
        else:
            add('base_slip', 'na', '基站載波相位連續性', '沒有基站 MSM。')

        # 12. Base position / station ID ---------------------------------------------------------
        bp = self.base_pos.get('base_rtk') or self.base_pos.get('lora')
        if not bp:
            add('base_pos', 'na', '基站座標 (1005) 與站號', '還沒收到 1005。')
        else:
            lat, lon, h = bp['llh']
            level = 'ok'
            detail = f'1005：站號 {bp["station"]}，緯 {lat:.8f} 經 {lon:.8f} 橢球高 {h:.3f} m'
            ids = set()
            for r in ('base_rtk', 'lora'):
                ids |= set(self.station_ids[r])
            if len(ids) > 1:
                level = 'bad'
                detail += f'；看到不同站號 {sorted(ids)}，RTK-DUAL 可能不把 MSM 和 1005 配在一起'
            if self.base_nmea.pos_n >= 10:
                n = self.base_nmea.pos_n
                avg = [v / n for v in self.base_nmea.pos_sum]
                e, nn, u = rtcm3.enu_offset((lat, lon, h), avg)
                dist = math.hypot(e, nn)
                detail += (f'；基站自己單點定位 {n} 筆平均，相對 1005：東 {e:+.2f} 北 {nn:+.2f} 高 {u:+.2f} m'
                           f'（水平 {dist:.2f} m；單點 CEP 1.5 m）')
                if dist > 30:
                    level = 'bad'
                    detail += ' → SETBASEXYZ 座標很可能設錯（差太多會影響 RTK 解算）'
                elif dist > 5:
                    level = 'warn'
                    detail += ' → SETBASEXYZ 座標可能有偏差（RTK 可以 FIX，但絕對位置會整體偏移）'
            if gga and gga.get('lat') is not None:
                x, y, z = rtcm3.llh_to_ecef(gga['lat'], gga['lon'], (gga.get('alt') or 0) + (gga.get('geoid') or 0))
                e, nn, u = rtcm3.enu_offset((lat, lon, h), (x, y, z))
                detail += f'；ROVER 離基站 {math.hypot(e, nn):.1f} m（RTK 精度 1 cm + 1 ppm）'
            add('base_pos', level, '基站座標 (1005) 與站號', detail + '。')

        # 13. Rover sky / antennas -------------------------------------------------------------------
        if rover_fresh:
            cn_l1 = [b.get('L1') for s in rover_fresh.values() for b in [s['bands']] if b.get('L1')]
            cn_l5 = [b.get('L5') for s in rover_fresh.values() for b in [s['bands']] if b.get('L5')]
            best = {k: max([c or 0 for c in s['bands'].values()] or [0]) for k, s in rover_fresh.items()}
            strong = sum(1 for v in best.values() if v >= STRONG_CNR)
            tracked = sum(1 for v in best.values() if v > 0)
            high = _median([best[k] for k, s in rover_fresh.items() if (s.get('elev') or 0) >= 45 and best[k] > 0])
            level = 'ok' if strong >= 15 else ('warn' if strong >= 8 else 'bad')
            # Conclusions first: the verdict line only shows the first three '；' segments.
            lead = []
            if high is not None:
                lead.append(f'仰角 ≥45° 的衛星 C/N0 中位數 {high:.0f} dB-Hz（RTK 要 ≥{RTK_CN0:.0f}）')
                if high < STRONG_CNR:
                    level = 'bad'
                elif high < RTK_CN0:
                    level = 'warn' if level == 'ok' else level
            if cn_gap is not None and cn_gap >= 6:
                lead.append(f'同一顆衛星 ROVER 比基站弱 {cn_gap:.0f} dB')
                level = 'bad' if cn_gap >= 10 else ('warn' if level == 'ok' else level)
                if cn_gap >= 10:
                    lead.append('每顆都一起弱 → 問題在 ROVER 天線這一端，不是天空：天線不要放在筆電上或旁邊'
                                '（USB 3.0／CPU 雜訊會把 C/N0 整體壓低，至少拉開 1–2 m），上方不能有屋簷、車頂、窗戶，'
                                '再檢查天線線材與天線供電電壓（RTK-DUAL V_ANT 2.9–3.3 V）')
            detail = '；'.join(lead + [f'GSV 有 C/N0 的衛星 {tracked} 顆（≥{STRONG_CNR:.0f} dB-Hz {strong} 顆）'])
            detail += f'；L1 平均 {statistics.mean(cn_l1):.1f}' if cn_l1 else '；L1 -'
            detail += f'，L5 平均 {statistics.mean(cn_l5):.1f}' if cn_l5 else '，L5 -'
            detail += f'；GSA 用於解算 {len(self.rover.used)} 顆'
            p = self.rover.plshd if self.rover.plshd_t and now - self.rover.plshd_t < 3 else None
            if p:
                detail += (f'；PLSHD 有效旗標 {p.get("valid")}（1=雙天線、9=MEMS、0=無效），ANT1 {p.get("sats_ant1")} 顆 / '
                           f'ANT2 {p.get("sats_ant2")} 顆，基線 {p.get("length")} m，航向 {p.get("heading")}°')
                a1, a2 = p.get('sats_ant1') or 0, p.get('sats_ant2') or 0
                if a1 and a2 < a1 * 0.6:
                    level = 'warn' if level == 'ok' else level
                    detail += ' → ANT2 衛星明顯比 ANT1 少：檢查 ANT2 天線/線材（不影響 RTK 位置，只影響航向）'
            add('rover_sky', level, 'ROVER 天空與天線', detail + '。位置解是 ANT1（datasheet 第 6 節 pin 9）。')
        else:
            add('rover_sky', 'na', 'ROVER 天空與天線', '沒有 GSV。')

        # 14. Latency ------------------------------------------------------------------------------
        delays = [c['delay_ms'] for c in comps if c.get('delay_ms') is not None]
        if fed == 'lora' and delays:
            med = _median(delays)
            level = 'ok' if med < 1500 else ('warn' if med < 3000 else 'bad')
            add('latency', level, 'LoRa 收齊一個 epoch 的時間',
                f'從觀測時刻到 LoRa 收完整個 epoch 的中位數 {med:.0f} ms（以 GGA 時間對時，約略值）。'
                '太慢會讓修正一直是舊的。')

        checks.sort(key=lambda c: LEVEL_ORDER.get(c['level'], 9))
        self.checks = checks
        if any(p.last_rx and now - p.last_rx < 2 for p in self.ports.values()):
            self.active_checks = checks
        self.verdict = self._verdict(now, q, checks)
        self.verdict_counts[self.verdict[1][:40]] += 1

    def _lossy_epoch_pattern(self, now):
        comps = [c for c in self.compares if now - c['t'] < 120 + COMPARE_DELAY_S and c['basis'] == 'base']
        if len(comps) < 20:
            return ''
        lossy = [c for c in comps if c['missing']]
        if not lossy:
            return ''
        share = len(lossy) / len(comps)
        lost_bytes = [(c['base_bytes'] or 0) - (c['lora_bytes'] or 0) for c in lossy]
        med = _median(lost_bytes) or 0
        text = f'{share * 100:.0f}% 的 epoch 有缺訊息，缺的 epoch 中位數少 {med:.0f} B'
        if share > 0.2 and 100 <= med <= 650:
            text += ('（剛好一兩個 LoRa 封包：像是有固定週期的東西在搶頻道，例如車上 GS LoRa 每秒一次 STATUS，'
                     '或同頻的其他 LoRa）')
        return text

    def _verdict(self, now, q, checks):
        if q == 4:
            return 'ok', 'RTK FIXED'
        by_key = {c['key']: c for c in checks}
        # Link problems first (no corrections at all), then signal strength at each end, because weak
        # signals also cause the symptoms the later checks measure (few common sats, slips).
        priority = ['rover_link', 'feed', 'base_out', 'rp', 'lora', 'epochs', 'age', 'rover_sky', 'base_cnr',
                    'common', 'base_pos', 'base_slip', 'latency']
        if self.bridge_source == 'base_rtk':
            # Base RTK bridged straight into RTK-DUAL: RP2040 and LoRa are not in the path,
            # so a silent or unplugged LoRa port cannot be what blocks FIX.
            priority = [k for k in priority if k not in ('rp', 'lora')]
        for level in ('bad', 'warn'):
            for key in priority:
                c = by_key.get(key)
                if c and c['level'] == level:
                    short = '；'.join(c['detail'].split('；')[:3])
                    if len(short) > 150:
                        short = short[:150] + '…'
                    return level, f'最可能卡住 FIX 的地方：{c["title"]} — {short}'
        if q is None:
            return 'na', '等待 ROVER 資料…'
        if q == 5:
            return 'warn', ('FLOAT 但鏈路與基站資料都正常：可能是多路徑/遮蔽（ROVER 或基站）、共同雙頻衛星不夠多，'
                            '或還在收斂（datasheet：3D fix 後典型 < 10 秒）。')
        return 'info', '資料看起來正常，等待收斂。'

    # ------------------------------------------------------------------ snapshot for GUI
    def snapshot(self, since_frame=0, since_line=0):
        now = self.now_fn()
        with self.lock:
            ports = {}
            for role, p in self.ports.items():
                ports[role] = {'open': p.open, 'status': p.status, 'bps1': p.last_second(now),
                               'bps10': p.bps(now), 'total': p.total, 'ok': p.frames_ok, 'bad': p.frames_bad,
                               'junk': p.junk, 'nmea': p.nmea, 'nmea_bad': p.nmea_bad, 'text': p.text,
                               'ubx': p.ubx, 'last_rx_age': (now - p.last_rx) if p.last_rx else None}
            gga = self.rover.gga if self.rover.gga_t and now - self.rover.gga_t < 3 else None
            rover = {'gga': dict(gga) if gga else None, 'plshd': self.rover.plshd, 'hdt': self.rover.hdt,
                     'rmc': self.rover.rmc, 'used': len(self.rover.used), 'dop': self.rover.dop,
                     'quality_time': dict(self.rover.quality_time),
                     'fix_events': list(self.rover.fix_events)[-30:], 'ubx': dict(self.rover.ubx),
                     'first_fixed': (self.rover.first_fixed_t - self.rover.first_t)
                     if self.rover.first_fixed_t and self.rover.first_t else None,
                     'replies': list(self.rover.replies)[-20:]}
            frames = [f for f in self.frames if f['seq'] > since_frame][-600:]
            lines = {r: [l for l in self.lines[r] if l[0] > since_line][-400:] for r in ROLES}
            type_rows = []
            for (role, mt), st in sorted(self.type_stats.items(), key=lambda kv: (kv[0][1], kv[0][0])):
                times = list(st['times'])
                rate = (len(times) - 1) / (times[-1] - times[0]) if len(times) > 1 and times[-1] > times[0] else None
                ms = self.match_stats.get(mt, Counter()) if role == 'base_rtk' else Counter()
                type_rows.append({'role': role, 'type': mt, 'name': rtcm3.message_name(mt), 'count': st['count'],
                                  'bad': st['bad'], 'avg': st['bytes'] / st['count'] if st['count'] else 0,
                                  'min': st['min'], 'max': st['max'], 'rate': rate,
                                  'age': now - st['last_t'] if st['last_t'] else None,
                                  'sent': ms.get('sent', 0), 'delivered': ms.get('delivered', 0),
                                  'lost': ms.get('lost', 0),
                                  'lat_avg': ms['lat_sum'] / ms['delivered'] if ms.get('delivered') else None,
                                  'lat_max': ms.get('lat_max') if ms.get('delivered') else None})
            role, rows = self.common_sats(now)
            qrole = self.quality_role(now)
            sat_rows = []
            qobs = self.obs[qrole].fresh(now) if qrole else {}
            slips_by_sat = Counter(s[1] for s in self.obs[qrole].slips if now - s[0] < 600) if qrole else Counter()
            for key in sorted(set(rows) | set(qobs), key=lambda k: (rtcm3.SYSTEM_ORDER.index(k[0]) if k[0] in rtcm3.SYSTEM_ORDER else 9, k[1])):
                row = rows.get(key, {'rover': None, 'base': {}, 'used': key in self.rover.used, 'l1': False, 'l5': False})
                qb = self.obs[qrole].bands(qobs[key]) if key in qobs else {}
                codes = ' '.join(sorted(qobs[key]['sigs'])) if key in qobs else ''
                lock = min((c.get('lock_ms') or 0 for c in qobs[key]['sigs'].values()), default=None) if key in qobs else None
                sat_rows.append({'key': key, 'name': rtcm3.sat_name(key), 'rover': row['rover'], 'used': row['used'],
                                 'base_fed': row['base'], 'base_q': qb, 'codes': codes, 'lock': lock,
                                 'slips': slips_by_sat.get(key, 0),
                                 'l1': row['l1'], 'l5': row['l5']})
            rp_stat = dict(self.rp.stat) if self.rp.stat else None
            base_pos = {r: {k: v for k, v in bp.items() if k in ('station', 'llh', 'ecef', 't', 'antenna_height', 'itrf_year')}
                        for r, bp in self.base_pos.items()}
            return {
                'now': now, 'ports': ports, 'rover': rover, 'checks': list(self.checks), 'verdict': self.verdict,
                'history': list(self.history)[-900:], 'frames': frames, 'frame_seq': self.frame_seq,
                'lines': lines, 'line_seq': self.line_seq, 'type_rows': type_rows,
                'compares': list(self.compares)[-180:], 'sat_rows': sat_rows, 'fed_role': role,
                'quality_role': qrole, 'rp': rp_stat, 'rp_info': {'fw': self.rp.fw, 'boot': self.rp.boot,
                                                                   'lora_check': self.rp.lora_check},
                'lora_at': dict(self.lora_at), 'lora_at_status': self.lora_at_status, 'base_pos': base_pos,
                'bridge': {k: v for k, v in self.bridge.items() if k != 'sec'},
                'bridge_source': self.bridge_source, 'events': list(self.events)[-80:],
                'session_dir': str(self.session.dir) if self.session else '',
                'base_nmea_n': self.base_nmea.pos_n,
            }

    # ------------------------------------------------------------------ summary
    def summary(self):
        now = self.now_fn()
        with self.lock:
            dur = now - (self.started or now)
            qt = self.rover.quality_time
            total_q = sum(qt.values()) or 1
            lines = [f'RTK link inspector 總結  {time.strftime("%Y-%m-%d %H:%M:%S")}',
                     f'紀錄長度 {dur / 60:.1f} 分鐘', '']
            lines.append('ROVER 定位狀態時間比例：' + ', '.join(
                f'{nmea.FIX_QUALITY.get(k, (str(k),))[0]} {100 * v / total_q:.1f}%' for k, v in sorted(qt.items())))
            if self.rover.first_fixed_t and self.rover.first_t:
                lines.append(f'第一次 FIXED：開始後 {self.rover.first_fixed_t - self.rover.first_t:.0f} 秒')
            lines.append('')
            lines.append('每個埠：')
            for role, p in self.ports.items():
                lines.append(f'  {ROLE_LABEL[role]:14s} {p.total} B, RTCM OK {p.frames_ok} / 壞 {p.frames_bad}, '
                             f'NMEA {p.nmea}（checksum 錯 {p.nmea_bad}）, 文字 {p.text}, 無法辨識 {p.junk} B')
            if self.match_stats:
                lines.append('')
                lines.append('基站 → LoRa 逐訊框送達（以 bytes 完全相同配對）：')
                for mt, ms in sorted(self.match_stats.items()):
                    judged = ms.get('delivered', 0) + ms.get('lost', 0)
                    lines.append(f'  {mt}: 送 {ms.get("sent", 0)}, 到 {ms.get("delivered", 0)}, 遺失 {ms.get("lost", 0)}'
                                 + (f'（送達率 {100 * ms.get("delivered", 0) / judged:.1f}%）' if judged else '')
                                 + (f', 平均延遲 {1000 * ms["lat_sum"] / ms["delivered"]:.0f} ms' if ms.get('delivered') else ''))
            if self.compares:
                done = sum(1 for c in self.compares if c['complete'])
                lines.append('')
                lines.append(f'Epoch 完整：{done}/{len(self.compares)}（{100 * done / len(self.compares):.1f}%）')
                miss = Counter(mt for c in self.compares for mt in c['missing'])
                if miss:
                    lines.append('  缺的訊息：' + ', '.join(f'{mt}×{n}' for mt, n in sorted(miss.items())))
            lines.append('')
            lines.append('最後一次有資料時的診斷：')
            for c in self.active_checks or self.checks:
                lines.append(f'  [{c["level"]}] {c["title"]}: {c["detail"]}')
            lines.append('')
            lines.append('診斷結論出現次數（秒）：')
            for text, n in self.verdict_counts.most_common(8):
                lines.append(f'  {n:6d}  {text}')
            data = {'duration_s': dur, 'quality_time': {str(k): v for k, v in qt.items()},
                    'match_stats': {str(k): dict(v) for k, v in self.match_stats.items()},
                    'ports': {r: {'bytes': p.total, 'rtcm_ok': p.frames_ok, 'rtcm_bad': p.frames_bad,
                                  'nmea': p.nmea, 'junk': p.junk} for r, p in self.ports.items()},
                    'checks': self.active_checks or self.checks}
            return '\n'.join(lines) + '\n', data
