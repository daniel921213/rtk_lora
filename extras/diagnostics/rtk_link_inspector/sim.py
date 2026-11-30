"""Synthetic base/RP2040/LoRa/RTK-DUAL streams for testing without hardware (--simulate).

Scenario (repeats every 150 s): 0-60 s clean LoRa; 60-150 s one 200-byte LoRa packet
lost every second (what 11-26 looked like). Two high-elevation satellites are blocked at the
base so the 'rover sees it, base does not' check has something to find.
"""
from __future__ import annotations

import math
import random

import nmea
import rtcm3

GPS_EPOCH_UNIX = 315964800
BASE_LLH = (25.0 + 2.5384271 / 60, 121.0 + 32.1127602 / 60, 26.97)
ROVER_OFFSET_EN = (18.0, 25.0)

# (system, mask index, has L5, elevation, azimuth)
SKY = [
    ('GPS', 2, True, 65, 40), ('GPS', 5, False, 30, 300), ('GPS', 10, True, 52, 120),
    ('GPS', 12, False, 18, 200), ('GPS', 18, True, 75, 10), ('GPS', 23, True, 41, 250),
    ('GPS', 25, True, 33, 80), ('GPS', 29, False, 22, 160),
    ('GLO', 3, False, 55, 90), ('GLO', 13, False, 38, 210), ('GLO', 22, False, 61, 330),
    ('GAL', 2, True, 47, 60), ('GAL', 7, True, 70, 280), ('GAL', 11, True, 25, 140),
    ('GAL', 30, True, 36, 20),
    ('BDS', 6, False, 50, 230), ('BDS', 19, True, 68, 110), ('BDS', 20, True, 44, 300),
    ('BDS', 22, True, 29, 60), ('BDS', 35, True, 58, 180), ('BDS', 37, True, 35, 350),
    ('BDS', 44, True, 26, 260),
    ('QZS', 3, True, 80, 170), ('QZS', 4, True, 45, 140),
]
BASE_BLOCKED = {('GPS', 25), ('BDS', 22)}
L1_SIG = {'GPS': 2, 'GLO': 2, 'GAL': 2, 'BDS': 2, 'QZS': 2}
L5_SIG = {'GPS': 23, 'GAL': 23, 'BDS': 23, 'QZS': 23}
MSM_TYPE = {'GPS': 1074, 'GLO': 1084, 'GAL': 1094, 'BDS': 1124, 'QZS': 1114}
GSV_TALKER = {'GPS': 'GP', 'QZS': 'GP', 'GLO': 'GL', 'GAL': 'GA', 'BDS': 'GB'}
GSV_SIG = {('GPS', 'L1'): 1, ('GPS', 'L5'): 8, ('QZS', 'L1'): 1, ('QZS', 'L5'): 8, ('GLO', 'L1'): 1,
           ('GAL', 'L1'): 7, ('GAL', 'L5'): 1, ('BDS', 'L1'): 1, ('BDS', 'L5'): 4}


def sentence(body: str) -> bytes:
    return nmea.build_command(body)


def encode_1005(station, ecef) -> bytes:
    w = rtcm3.BitWriter()
    w.u(12, 1005); w.u(12, station); w.u(6, 0); w.u(1, 1); w.u(1, 1); w.u(1, 1); w.u(1, 0)
    w.s(38, round(ecef[0] * 1e4)); w.u(1, 0); w.u(1, 0)
    w.s(38, round(ecef[1] * 1e4)); w.u(2, 0)
    w.s(38, round(ecef[2] * 1e4))
    return rtcm3.build_frame(w.to_bytes())


def encode_msm4(mt, station, epoch, sats, sigs, cells, mmb) -> bytes:
    """sats: mask indices; sigs: signal ids; cells: {(sat, sig): dict(rough, pr, ph, lock, half, cnr)}"""
    w = rtcm3.BitWriter()
    w.u(12, mt); w.u(12, station)
    if mt // 10 == 108:
        w.u(3, epoch[0]); w.u(27, epoch[1])
    else:
        w.u(30, epoch)
    w.u(1, mmb); w.u(3, 0); w.u(7, 0); w.u(2, 0); w.u(2, 0); w.u(1, 0); w.u(3, 0)
    w.u(64, sum(1 << (64 - s) for s in sats))
    w.u(32, sum(1 << (32 - g) for g in sigs))
    order = [(s, g) for s in sats for g in sigs]
    w.u(len(order), sum(1 << (len(order) - 1 - i) for i, sg in enumerate(order) if sg in cells))
    rough = {}
    for s in sats:
        anycell = next(c for (cs, _), c in cells.items() if cs == s)
        rough[s] = anycell['rough']
    for s in sats:
        w.u(8, int(rough[s]))
    for s in sats:
        w.u(10, int((rough[s] % 1) * 1024))
    present = [sg for sg in order if sg in cells]
    for sg in present:
        w.s(15, cells[sg]['pr'])
    for sg in present:
        w.s(22, cells[sg]['ph'])
    for sg in present:
        w.u(4, cells[sg]['lock'])
    for sg in present:
        w.u(1, cells[sg]['half'])
    for sg in present:
        w.u(6, cells[sg]['cnr'])
    return rtcm3.build_frame(w.to_bytes())


def _ddmm(value, digits):
    deg = int(abs(value))
    minutes = (abs(value) - deg) * 60
    return f'{deg:0{digits}d}{minutes:010.7f}'


class Simulator:
    def __init__(self, seed=1):
        self.rng = random.Random(seed)
        self.lock = {}
        self.station = 0
        self.base_ecef = rtcm3.llh_to_ecef(*BASE_LLH)
        lat0 = math.radians(BASE_LLH[0])
        self.rover_llh = (BASE_LLH[0] + ROVER_OFFSET_EN[1] / 111320.0,
                          BASE_LLH[1] + ROVER_OFFSET_EN[0] / (111320.0 * math.cos(lat0)), BASE_LLH[2])
        self.rp_rxb = self.rp_txb = self.rp_ok = 0
        self.clean_since = None
        self.quality = 1

    def tow_ms(self, t):
        return int(round(((t - GPS_EPOCH_UNIX + rtcm3.GPS_LEAP_SECONDS) % 604800) * 1000))

    def lossy(self, t):
        return (t % 150) >= 60

    # ------------------------------------------------------------------ base frames
    def base_frames(self, t_epoch):
        tow = self.tow_ms(t_epoch)
        frames = [encode_1005(self.station, self.base_ecef)]
        systems = ['GPS', 'GLO', 'GAL', 'BDS', 'QZS']
        for n, system in enumerate(systems):
            sats = sorted(idx for s, idx, *_ in SKY if s == system and (s, idx if s != 'QZS' else idx + 192) not in BASE_BLOCKED and (s, idx) not in BASE_BLOCKED)
            sigs = [L1_SIG[system]] + ([L5_SIG[system]] if system in L5_SIG else [])
            cells = {}
            for s, idx, has_l5, elev, _ in SKY:
                if s != system or idx not in sats:
                    continue
                for sig in sigs:
                    if sig != L1_SIG[system] and not has_l5:
                        continue
                    lk = self.lock.get((s, idx, sig), 0)
                    if self.rng.random() < 0.003:
                        lk = 0
                    lk = min(lk + 1, 15) if lk or self.rng.random() < 0.95 else lk
                    self.lock[(s, idx, sig)] = lk
                    cnr = int(min(52, 30 + elev * 0.25 + self.rng.gauss(0, 1.5)))
                    cells[(idx, sig)] = {'rough': 70 + idx % 20 + 0.37, 'pr': self.rng.randint(-8000, 8000),
                                         'ph': self.rng.randint(-1000000, 1000000), 'lock': lk, 'half': 0,
                                         'cnr': cnr}
            if system == 'GLO':
                utc_ms = (tow - rtcm3.GPS_LEAP_SECONDS * 1000) % rtcm3.WEEK_MS
                msk = (utc_ms + 3 * 3600000) % rtcm3.WEEK_MS
                epoch = (msk // rtcm3.DAY_MS, msk % rtcm3.DAY_MS)
            elif system == 'BDS':
                epoch = (tow - rtcm3.BDS_GPST_OFFSET_MS) % rtcm3.WEEK_MS
            else:
                epoch = tow
            frames.append(encode_msm4(MSM_TYPE[system], self.station, epoch, sats, sigs, cells,
                                      0 if n == len(systems) - 1 else 1))
        return frames

    # ------------------------------------------------------------------ one second of everything
    def second(self, t0):
        """Return [(host_time, role, bytes)] for the second starting at integer time t0."""
        out = []
        frames = self.base_frames(t0)
        blob = b''.join(frames)
        t_base = t0 + 0.06
        out.append((t_base, 'base_rtk', blob))
        lat, lon, h = BASE_LLH
        lon_off = lon + 1.5 / (111320.0 * math.cos(math.radians(lat)))
        utc = self._utc(t0)
        out.append((t_base + 0.02, 'base_rtk',
                    sentence(f'GNGGA,{utc},{_ddmm(lat, 2)},N,{_ddmm(lon_off, 3)},E,1,30,0.6,{h - 17.0:.3f},M,17.000,M,,')))
        # RP2040 forwards in 200-byte chunks, 95 ms apart; LoRa delivers each ~85 ms later.
        self.rp_rxb += len(blob)
        self.rp_txb += len(blob)
        self.rp_ok += len(frames)
        out.append((t0 + 0.9, 'base_rp',
                    (f'RP stat rxB={len(blob) + 70} ok={len(frames)} bad=0 noise=70 part=0 ov=0 q=0 drop=0 '
                     f'sent={self.rp_ok} txB={self.rp_txb} mode=TRANSPARENT raw=D3 00 13 skipped=0 '
                     f'lora_check=OK pace=200/95ms\r\n').encode()))
        drop_index = self.rng.randint(0, max(0, len(blob) // 200 - 1)) if self.lossy(t0) else None
        for k in range(0, len(blob), 200):
            if drop_index is not None and k // 200 == drop_index:
                continue
            out.append((t_base + 0.09 + (k // 200) * 0.097, 'lora', blob[k:k + 200]))
        # Rover: quality follows how long LoRa has been clean.
        if self.lossy(t0):
            self.clean_since = None
        elif self.clean_since is None:
            self.clean_since = t0
        clean = t0 - self.clean_since if self.clean_since is not None else 0
        self.quality = 4 if clean > 12 else (5 if clean > 4 else 2)
        age = 0.6 if not self.lossy(t0) else round(1.0 + self.rng.random() * 3, 1)
        for half in (0.15, 0.65):
            out.extend(self._rover_nav(t0 + half, age))
        out.extend(self._rover_sky(t0 + 0.2))
        out.sort(key=lambda item: item[0])
        return out

    def _utc(self, t):
        sod = t % 86400
        return f'{int(sod // 3600):02d}{int(sod % 3600 // 60):02d}{sod % 60:06.3f}'

    def _rover_nav(self, t, age):
        lat, lon, h = self.rover_llh
        utc = self._utc(t)
        q = self.quality
        res = [(t, 'rover', sentence(f'GNGGA,{utc},{_ddmm(lat, 2)},N,{_ddmm(lon, 3)},E,{q},31,0.55,'
                                     f'{h - 17.0:.3f},M,17.000,M,{age:.1f},0000')),
               (t + 0.005, 'rover', sentence(f'GNRMC,{utc},A,{_ddmm(lat, 2)},N,{_ddmm(lon, 3)},E,0.01,0.00,'
                                             f'011226,,,{ {4: "R", 5: "F", 2: "D"}.get(q, "A") },V')),
               (t + 0.01, 'rover', sentence('GPHDT,40.056,T')),
               (t + 0.015, 'rover', sentence('PLSHD,1,27,24,1.547,40.056,-1.2'))]
        return res

    def _rover_sky(self, t):
        res = []
        used = {'GPS': [], 'GLO': [], 'GAL': [], 'BDS': []}
        for s, idx, has_l5, *_ in SKY:
            sysname = 'GPS' if s == 'QZS' else s
            prn = idx + 192 if s == 'QZS' else (idx + 64 if s == 'GLO' else idx)
            used[sysname].append(prn)
        sysid = {'GPS': 1, 'GLO': 2, 'GAL': 3, 'BDS': 4}
        for sysname, prns in used.items():
            for k in range(0, len(prns), 12):
                part = prns[k:k + 12] + [''] * (12 - len(prns[k:k + 12]))
                res.append((t, 'rover', sentence(f'GNGSA,A,3,{",".join(map(str, part))},1.0,0.55,0.8,{sysid[sysname]}')))
        groups = {}
        for s, idx, has_l5, elev, az in SKY:
            for band in ('L1', 'L5'):
                if band == 'L5' and not has_l5:
                    continue
                talker = GSV_TALKER[s]
                sig = GSV_SIG[(s, band)]
                prn = idx + 192 if s == 'QZS' else (idx + 64 if s == 'GLO' else idx)
                cn0 = int(min(52, 31 + elev * 0.25 + self.rng.gauss(0, 1.5)))
                groups.setdefault((talker, sig), []).append(f'{prn},{elev},{az},{cn0}')
        for (talker, sig), sats in groups.items():
            total = (len(sats) + 3) // 4
            for n in range(total):
                chunk = sats[n * 4:n * 4 + 4]
                res.append((t + 0.01, 'rover',
                            sentence(f'{talker}GSV,{total},{n + 1},{len(sats)},{",".join(chunk)},{sig}')))
        return res
