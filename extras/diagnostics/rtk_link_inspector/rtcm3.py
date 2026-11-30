"""RTCM 3.3 framing and decoding used by the RTK link inspector.

Decodes what the LOCOSYS receivers in this project send or accept:
  RTK-1612 base mode (datasheet 5.2.2): 1005, 1074, 1084, 1094, 1124 (MSM4);
    a real capture from our base also contained 1114 (QZSS MSM4).
  RTK-1612 raw data (datasheet 4): MSM4 / MSM5 / MSM7 of 107x/108x/109x/111x/112x.
  RTK-DUAL input (datasheet 4): 1005, 1074, 1084, 1094, 1114, 1124 on UART0 or UART1.
All MSM1..MSM7 layouts are decoded so a configuration change still shows up correctly.
"""
from __future__ import annotations

import math

C_LIGHT = 299792458.0
GPS_LEAP_SECONDS = 18          # GPST - UTC (unchanged since 2017)
BDS_GPST_OFFSET_MS = 14000     # GPST - BDT
WEEK_MS = 604800000
DAY_MS = 86400000

# ----------------------------------------------------------------------------- CRC
_CRC_TABLE = []
for _i in range(256):
    _crc = _i << 16
    for _ in range(8):
        _crc <<= 1
        if _crc & 0x1000000:
            _crc ^= 0x1864CFB
    _CRC_TABLE.append(_crc & 0xFFFFFF)


def crc24q(data: bytes, crc: int = 0) -> int:
    for byte in data:
        crc = ((crc << 8) & 0xFFFFFF) ^ _CRC_TABLE[((crc >> 16) ^ byte) & 0xFF]
    return crc


def frame_ok(frame: bytes) -> bool:
    if len(frame) < 6 or frame[0] != 0xD3 or frame[1] & 0xFC:
        return False
    length = ((frame[1] & 3) << 8) | frame[2]
    if len(frame) != length + 6:
        return False
    return crc24q(frame[:-3]) == int.from_bytes(frame[-3:], 'big')


def build_frame(payload: bytes) -> bytes:
    """Wrap a payload into D3 + length + payload + CRC (used by tests and simulator)."""
    if len(payload) > 1023:
        raise ValueError('RTCM payload > 1023 bytes')
    head = bytes((0xD3, len(payload) >> 8, len(payload) & 0xFF)) + payload
    return head + crc24q(head).to_bytes(3, 'big')


def message_type(frame: bytes) -> int:
    if len(frame) < 5:
        return 0
    return (frame[3] << 4) | (frame[4] >> 4)


# ----------------------------------------------------------------------------- bits
class BitReader:
    def __init__(self, data: bytes):
        self.value = int.from_bytes(data, 'big')
        self.total = len(data) * 8
        self.pos = 0

    def u(self, bits: int) -> int:
        if bits == 0:
            return 0
        if self.pos + bits > self.total:
            raise ValueError(f'message too short: need bit {self.pos + bits}, have {self.total}')
        value = (self.value >> (self.total - self.pos - bits)) & ((1 << bits) - 1)
        self.pos += bits
        return value

    def s(self, bits: int) -> int:
        value = self.u(bits)
        if value >> (bits - 1):
            value -= 1 << bits
        return value


class BitWriter:
    def __init__(self):
        self.value = 0
        self.bits = 0

    def u(self, bits: int, value: int) -> None:
        if bits == 0:
            return
        self.value = (self.value << bits) | (int(value) & ((1 << bits) - 1))
        self.bits += bits

    s = u  # two's complement masking above already handles negatives

    def to_bytes(self) -> bytes:
        pad = (-self.bits) % 8
        return (self.value << pad).to_bytes((self.bits + pad) // 8, 'big')


# ----------------------------------------------------------------------------- names
MSM_SYSTEMS = {107: 'GPS', 108: 'GLO', 109: 'GAL', 110: 'SBS', 111: 'QZS', 112: 'BDS', 113: 'IRN'}
SYSTEM_LETTER = {'GPS': 'G', 'GLO': 'R', 'GAL': 'E', 'SBS': 'S', 'QZS': 'J', 'BDS': 'C', 'IRN': 'I'}
SYSTEM_ORDER = ['GPS', 'GLO', 'GAL', 'BDS', 'QZS', 'SBS', 'IRN']

MESSAGE_NAMES = {
    1001: 'GPS L1 觀測(舊格式)', 1002: 'GPS L1 觀測(舊格式)', 1003: 'GPS L1/L2 觀測(舊格式)',
    1004: 'GPS L1/L2 觀測(舊格式)', 1005: '基站天線座標 ARP (ECEF)', 1006: '基站天線座標 ARP + 天線高',
    1007: '天線描述', 1008: '天線描述 + 序號', 1009: 'GLONASS L1 觀測(舊格式)',
    1010: 'GLONASS L1 觀測(舊格式)', 1011: 'GLONASS L1/L2 觀測(舊格式)',
    1012: 'GLONASS L1/L2 觀測(舊格式)', 1013: '系統參數', 1019: 'GPS 星曆', 1020: 'GLONASS 星曆',
    1029: 'Unicode 文字', 1033: 'RTK 與天線描述', 1041: 'NavIC 星曆', 1042: 'BeiDou 星曆',
    1044: 'QZSS 星曆', 1045: 'Galileo F/NAV 星曆', 1046: 'Galileo I/NAV 星曆',
    1230: 'GLONASS code-phase 偏差',
}
MSM_DESCRIPTION = {
    1: '僅偽距(粗)', 2: '僅載波相位', 3: '偽距+載波相位', 4: '偽距+載波相位+CNR',
    5: '偽距+相位+CNR+都卜勒', 6: '高解析偽距+相位+CNR', 7: '高解析偽距+相位+CNR+都卜勒',
}


def message_name(mt: int) -> str:
    if mt in MESSAGE_NAMES:
        return MESSAGE_NAMES[mt]
    if 1071 <= mt <= 1137 and (mt // 10) in MSM_SYSTEMS and 1 <= mt % 10 <= 7:
        return f'{MSM_SYSTEMS[mt // 10]} MSM{mt % 10} ({MSM_DESCRIPTION[mt % 10]})'
    if 4001 <= mt <= 4095:
        return '廠商自訂訊息'
    return '未知/未解碼'


def is_msm(mt: int) -> bool:
    return 1071 <= mt <= 1137 and (mt // 10) in MSM_SYSTEMS and 1 <= mt % 10 <= 7


# RTCM 10403.3 Tables 3.5-91/96/99/105/108: MSM signal ID (1..32) -> RINEX observation code.
_SIG = {
    'GPS': {2: '1C', 3: '1P', 4: '1W', 8: '2C', 9: '2P', 10: '2W', 15: '2S', 16: '2L', 17: '2X',
            22: '5I', 23: '5Q', 24: '5X', 30: '1S', 31: '1L', 32: '1X'},
    'GLO': {2: '1C', 3: '1P', 8: '2C', 9: '2P'},
    'GAL': {2: '1C', 3: '1A', 4: '1B', 5: '1X', 6: '1Z', 8: '6C', 9: '6A', 10: '6B', 11: '6X',
            12: '6Z', 14: '7I', 15: '7Q', 16: '7X', 18: '8I', 19: '8Q', 20: '8X', 22: '5I',
            23: '5Q', 24: '5X'},
    'QZS': {2: '1C', 9: '6S', 10: '6L', 11: '6X', 15: '2S', 16: '2L', 17: '2X', 22: '5I',
            23: '5Q', 24: '5X', 30: '1S', 31: '1L', 32: '1X'},
    'BDS': {2: '2I', 3: '2Q', 4: '2X', 8: '6I', 9: '6Q', 10: '6X', 14: '7I', 15: '7Q', 16: '7X',
            22: '5D', 23: '5P', 24: '5X', 25: '7D', 30: '1D', 31: '1P', 32: '1X'},
    'SBS': {2: '1C', 22: '5I', 23: '5Q', 24: '5X'},
    'IRN': {22: '5A'},
}


def signal_code(system: str, sig_id: int) -> str:
    return _SIG.get(system, {}).get(sig_id, f'id{sig_id}')


def signal_band(system: str, code: str) -> str:
    """Group a RINEX code into the two bands both receivers track: 'L1' or 'L5' (else other)."""
    if not code or code.startswith('id'):
        return '?'
    first = code[0]
    if system == 'BDS':
        return {'2': 'L1', '1': 'L1', '5': 'L5', '7': 'B2', '6': 'B3'}.get(first, '?')
    if system == 'GAL':
        return {'1': 'L1', '5': 'L5', '7': 'E5b', '8': 'E5', '6': 'E6'}.get(first, '?')
    return {'1': 'L1', '5': 'L5', '2': 'L2', '6': 'L6'}.get(first, '?')


def band_label(system: str, band: str) -> str:
    labels = {
        ('GPS', 'L1'): 'L1 C/A', ('GPS', 'L5'): 'L5', ('QZS', 'L1'): 'L1 C/A', ('QZS', 'L5'): 'L5',
        ('GLO', 'L1'): 'L1OF', ('GAL', 'L1'): 'E1', ('GAL', 'L5'): 'E5a',
        ('BDS', 'L1'): 'B1I', ('BDS', 'L5'): 'B2a',
    }
    return labels.get((system, band), band)


def sat_name(key) -> str:
    system, prn = key
    if system == 'QZS' and prn > 192:
        prn -= 192
    if system == 'SBS' and prn > 119:
        prn -= 100
    return f'{SYSTEM_LETTER.get(system, "?")}{prn:02d}'


def lock_time_ms(indicator: int, extended: bool) -> float:
    """DF402 (4-bit) or DF407 (10-bit) lock time indicator -> minimum lock time in ms."""
    if not extended:
        return 0.0 if indicator == 0 else float(2 ** (indicator + 4))
    i = indicator
    if i < 64:
        return float(i)
    table = [(96, 2, 64), (128, 4, 256), (160, 8, 768), (192, 16, 2048), (224, 32, 5120),
             (256, 64, 12288), (288, 128, 28672), (320, 256, 65536), (352, 512, 147456),
             (384, 1024, 327680), (416, 2048, 720896), (448, 4096, 1572864),
             (480, 8192, 3407872), (512, 16384, 7340032), (544, 32768, 15728640),
             (576, 65536, 33554432), (608, 131072, 71303168), (640, 262144, 150994944),
             (672, 524288, 318767104), (704, 1048576, 671088640)]
    for upper, mul, sub in table:
        if i < upper:
            return float(mul * i - sub)
    return 67108864.0 if i == 704 else float('nan')


# ----------------------------------------------------------------------------- time
def gpst_tow_ms(system: str, epoch) -> int | None:
    """Convert an MSM epoch field to GPS time of week (ms).

    GLONASS epochs are (day_of_week, time_of_day_ms) in Moscow time (UTC+3h).
    Day 7 means 'unknown'; the caller can resolve it with tow_from_glo_tod().
    """
    if system == 'GLO':
        dow, tod = epoch
        if dow == 7:
            return None
        return (dow * DAY_MS + tod - 3 * 3600000 + GPS_LEAP_SECONDS * 1000) % WEEK_MS
    if system == 'BDS':
        return (epoch + BDS_GPST_OFFSET_MS) % WEEK_MS
    return epoch


def tow_from_glo_tod(tod: int, reference_tow: int) -> int:
    """Resolve a GLONASS epoch with unknown day using the nearest GPST TOW."""
    day_part = (tod - 3 * 3600000 + GPS_LEAP_SECONDS * 1000) % DAY_MS
    base_day = reference_tow - reference_tow % DAY_MS
    best = None
    for day in (base_day - DAY_MS, base_day, base_day + DAY_MS):
        cand = (day + day_part) % WEEK_MS
        diff = abs(((cand - reference_tow + WEEK_MS // 2) % WEEK_MS) - WEEK_MS // 2)
        if best is None or diff < best[0]:
            best = (diff, cand)
    return best[1]


def format_tow(tow_ms: int | None) -> str:
    if tow_ms is None:
        return '-'
    day, rest = divmod(int(tow_ms), DAY_MS)
    h, rest = divmod(rest, 3600000)
    m, rest = divmod(rest, 60000)
    s = rest / 1000
    names = ['日', '一', '二', '三', '四', '五', '六']
    return f'週{names[day % 7]} {h:02d}:{m:02d}:{s:06.3f}'


# ----------------------------------------------------------------------------- geodesy
WGS84_A = 6378137.0
WGS84_F = 1 / 298.257223563
WGS84_E2 = WGS84_F * (2 - WGS84_F)


def ecef_to_llh(x: float, y: float, z: float):
    lon = math.atan2(y, x)
    p = math.hypot(x, y)
    if p < 1e-6:
        return (math.copysign(90.0, z), 0.0, abs(z) - WGS84_A * math.sqrt(1 - WGS84_E2))
    lat = math.atan2(z, p * (1 - WGS84_E2))
    h = 0.0
    for _ in range(12):
        n = WGS84_A / math.sqrt(1 - WGS84_E2 * math.sin(lat) ** 2)
        h = p / math.cos(lat) - n
        lat = math.atan2(z, p * (1 - WGS84_E2 * n / (n + h)))
    return math.degrees(lat), math.degrees(lon), h


def llh_to_ecef(lat_deg: float, lon_deg: float, h: float):
    lat, lon = math.radians(lat_deg), math.radians(lon_deg)
    n = WGS84_A / math.sqrt(1 - WGS84_E2 * math.sin(lat) ** 2)
    return ((n + h) * math.cos(lat) * math.cos(lon),
            (n + h) * math.cos(lat) * math.sin(lon),
            (n * (1 - WGS84_E2) + h) * math.sin(lat))


def enu_offset(ref_llh, ecef_point):
    """East/North/Up (m) of ecef_point relative to ref (lat, lon, h)."""
    rx, ry, rz = llh_to_ecef(*ref_llh)
    dx, dy, dz = ecef_point[0] - rx, ecef_point[1] - ry, ecef_point[2] - rz
    lat, lon = math.radians(ref_llh[0]), math.radians(ref_llh[1])
    e = -math.sin(lon) * dx + math.cos(lon) * dy
    n = -math.sin(lat) * math.cos(lon) * dx - math.sin(lat) * math.sin(lon) * dy + math.cos(lat) * dz
    u = math.cos(lat) * math.cos(lon) * dx + math.cos(lat) * math.sin(lon) * dy + math.sin(lat) * dz
    return e, n, u


# ----------------------------------------------------------------------------- decoders
def decode_1005(payload: bytes) -> dict:
    r = BitReader(payload)
    mt = r.u(12)
    out = {'type': mt, 'station': r.u(12), 'itrf_year': r.u(6), 'gps': r.u(1), 'glo': r.u(1),
           'gal': r.u(1), 'reference_station': r.u(1)}
    x = r.s(38) * 1e-4
    out['single_oscillator'] = r.u(1)
    r.u(1)
    y = r.s(38) * 1e-4
    out['quarter_cycle'] = r.u(2)
    z = r.s(38) * 1e-4
    out['antenna_height'] = r.u(16) * 1e-4 if mt == 1006 else None
    out['ecef'] = (x, y, z)
    out['llh'] = ecef_to_llh(x, y, z) if (x or y or z) else None
    return out


def decode_1033(payload: bytes) -> dict:
    r = BitReader(payload)
    out = {'type': r.u(12), 'station': r.u(12)}

    def text():
        n = r.u(8)
        return bytes(r.u(8) for _ in range(n)).decode('latin-1')

    out['antenna'] = text()
    out['setup_id'] = r.u(8)
    out['antenna_serial'] = text()
    out['receiver'] = text()
    out['firmware'] = text()
    out['receiver_serial'] = text()
    return out


def decode_1230(payload: bytes) -> dict:
    r = BitReader(payload)
    out = {'type': r.u(12), 'station': r.u(12), 'aligned': r.u(1)}
    r.u(3)
    mask = r.u(4)
    names = ['L1 C/A', 'L1 P', 'L2 C/A', 'L2 P']
    out['biases_m'] = {names[i]: r.s(16) * 0.02 for i in range(4) if mask >> (3 - i) & 1}
    return out


def decode_ephemeris_id(mt: int, payload: bytes) -> dict:
    r = BitReader(payload)
    r.u(12)
    if mt == 1044:
        prn = r.u(4) + 192
        return {'type': mt, 'sat': ('QZS', prn)}
    system = {1019: 'GPS', 1020: 'GLO', 1042: 'BDS', 1045: 'GAL', 1046: 'GAL', 1041: 'IRN'}[mt]
    return {'type': mt, 'sat': (system, r.u(6))}


def decode_msm(payload: bytes) -> dict:
    r = BitReader(payload)
    mt = r.u(12)
    system = MSM_SYSTEMS[mt // 10]
    msm = mt % 10
    out = {'type': mt, 'system': system, 'msm': msm, 'station': r.u(12)}
    if system == 'GLO':
        epoch = (r.u(3), r.u(27))
    else:
        epoch = r.u(30)
    out['epoch_raw'] = epoch
    out['tow_ms'] = gpst_tow_ms(system, epoch)
    out['mmb'] = r.u(1)
    out['iods'] = r.u(3)
    r.u(7)
    out['clock_steering'] = r.u(2)
    out['external_clock'] = r.u(2)
    out['smoothing'] = r.u(1)
    out['smoothing_interval'] = r.u(3)
    sat_mask = r.u(64)
    sig_mask = r.u(32)
    sats = [i + 1 for i in range(64) if sat_mask >> (63 - i) & 1]
    sigs = [i + 1 for i in range(32) if sig_mask >> (31 - i) & 1]
    ncell_bits = len(sats) * len(sigs)
    if ncell_bits > 64:
        raise ValueError(f'invalid MSM: {len(sats)} sats x {len(sigs)} signals > 64 cells')
    cell_mask = r.u(ncell_bits)
    cells = [(si, gi) for si in range(len(sats)) for gi in range(len(sigs))
             if cell_mask >> (ncell_bits - 1 - (si * len(sigs) + gi)) & 1]
    ns, nc = len(sats), len(cells)

    rough_int = [r.u(8) for _ in range(ns)] if msm in (4, 5, 6, 7) else [None] * ns
    ext_info = [r.u(4) for _ in range(ns)] if msm in (5, 7) else [None] * ns
    rough_mod = [r.u(10) for _ in range(ns)]
    rough_rate = [r.s(14) for _ in range(ns)] if msm in (5, 7) else [None] * ns

    high_res = msm in (6, 7)
    pr = ph = lock = half = cnr = rate = None
    if msm in (1, 3, 4, 5):
        pr = [r.s(15) for _ in range(nc)]
    elif high_res:
        pr = [r.s(20) for _ in range(nc)]
    if msm in (2, 3, 4, 5):
        ph = [r.s(22) for _ in range(nc)]
        lock = [r.u(4) for _ in range(nc)]
        half = [r.u(1) for _ in range(nc)]
    elif high_res:
        ph = [r.s(24) for _ in range(nc)]
        lock = [r.u(10) for _ in range(nc)]
        half = [r.u(1) for _ in range(nc)]
    if msm in (4, 5):
        cnr = [float(r.u(6)) for _ in range(nc)]
    elif high_res:
        cnr = [r.u(10) * 0.0625 for _ in range(nc)]
    if msm in (5, 7):
        rate = [r.s(15) for _ in range(nc)]
    out['bits_used'] = r.pos
    out['bits_total'] = r.total

    def sat_key(index):
        prn = sats[index]
        if system == 'QZS':
            prn += 192
        elif system == 'SBS':
            prn += 119
        return (system, prn)

    sat_list = []
    for i in range(ns):
        rough_ms = None
        if rough_int[i] is not None and rough_int[i] != 255:
            rough_ms = rough_int[i] + rough_mod[i] / 1024.0
        sat_list.append({'key': sat_key(i), 'rough_ms': rough_ms, 'ext_info': ext_info[i],
                         'rough_rate': rough_rate[i]})
    pr_invalid = -524288 if high_res else -16384
    ph_invalid = -8388608 if high_res else -2097152
    pr_scale = 2.0 ** -29 if high_res else 2.0 ** -24
    ph_scale = 2.0 ** -31 if high_res else 2.0 ** -29
    cell_list = []
    for k, (si, gi) in enumerate(cells):
        code = signal_code(system, sigs[gi])
        rough_ms = sat_list[si]['rough_ms']
        cell = {'sat': sat_list[si]['key'], 'sig_id': sigs[gi], 'code': code,
                'band': signal_band(system, code)}
        if pr is not None:
            cell['pr_valid'] = pr[k] != pr_invalid
            if cell['pr_valid'] and rough_ms is not None:
                cell['pr_m'] = (rough_ms + pr[k] * pr_scale) * C_LIGHT / 1000.0
        if ph is not None:
            cell['ph_valid'] = ph[k] != ph_invalid
            if cell['ph_valid'] and rough_ms is not None:
                cell['ph_m'] = (rough_ms + ph[k] * ph_scale) * C_LIGHT / 1000.0
            cell['lock_raw'] = lock[k]
            cell['lock_ms'] = lock_time_ms(lock[k], high_res)
            cell['half_cycle'] = half[k]
        if cnr is not None:
            cell['cnr'] = cnr[k]
        if rate is not None:
            cell['fine_rate'] = rate[k]
        cell_list.append(cell)
    out['sats'] = sat_list
    out['signals'] = [signal_code(system, s) for s in sigs]
    out['cells'] = cell_list
    return out


def decode_frame(frame: bytes) -> dict:
    """Decode a CRC-valid frame. Always returns a dict with 'type' and 'name'."""
    payload = frame[3:-3]
    mt = message_type(frame)
    info = {'type': mt, 'name': message_name(mt), 'length': len(frame), 'payload_length': len(payload)}
    try:
        if mt in (1005, 1006):
            info.update(decode_1005(payload))
        elif is_msm(mt):
            info.update(decode_msm(payload))
        elif mt == 1033:
            info.update(decode_1033(payload))
        elif mt == 1230:
            info.update(decode_1230(payload))
        elif mt in (1019, 1020, 1041, 1042, 1044, 1045, 1046):
            info.update(decode_ephemeris_id(mt, payload))
        elif len(payload) >= 3:
            info['station'] = BitReader(payload[:3]).u(24) & 0xFFF
    except (ValueError, KeyError, IndexError) as exc:
        info['decode_error'] = str(exc)
    return info


def summarize(info: dict) -> str:
    mt = info.get('type')
    if info.get('decode_error'):
        return f'解碼錯誤: {info["decode_error"]}'
    if mt in (1005, 1006) and info.get('llh'):
        lat, lon, h = info['llh']
        text = f'站號{info["station"]} 緯{lat:.8f} 經{lon:.8f} 高{h:.3f}m'
        if info.get('antenna_height') is not None:
            text += f' 天線高{info["antenna_height"]:.4f}m'
        return text
    if 'cells' in info:
        per_band = {}
        for cell in info['cells']:
            per_band[cell['code']] = per_band.get(cell['code'], 0) + 1
        bands = ' '.join(f'{k}:{v}' for k, v in per_band.items())
        return (f'站號{info["station"]} {format_tow(info["tow_ms"])} 衛星{len(info["sats"])} '
                f'訊號[{bands}] cells{len(info["cells"])} MMB{info["mmb"]}')
    if mt == 1033:
        return f'天線 "{info["antenna"]}" RTK "{info["receiver"]}" 韌體 "{info["firmware"]}"'
    if 'sat' in info:
        return f'衛星 {sat_name(info["sat"])}'
    return ''
