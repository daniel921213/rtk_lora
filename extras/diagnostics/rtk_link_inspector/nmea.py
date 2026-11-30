"""NMEA 0183 v4.1 + LOCOSYS proprietary sentences (RTK-DUAL / RTK-1612 datasheets)."""
from __future__ import annotations

FIX_QUALITY = {
    0: ('NO FIX', '沒有定位'), 1: ('SINGLE', '單點定位(沒用修正)'), 2: ('DGPS', '差分(只用到碼)'),
    4: ('RTK FIXED', 'RTK 固定解'), 5: ('RTK FLOAT', 'RTK 浮點解'), 6: ('DR', '推算定位'),
}
MODE_TEXT = {'N': '無定位', 'A': '單點', 'D': '差分', 'R': 'RTK固定', 'F': 'RTK浮點', 'E': '推算'}
GSA_SYSTEM = {1: 'GPS', 2: 'GLO', 3: 'GAL', 4: 'BDS', 5: 'QZS', 6: 'IRN'}
TALKER_SYSTEM = {'GP': 'GPS', 'GL': 'GLO', 'GA': 'GAL', 'GB': 'BDS', 'BD': 'BDS', 'GQ': 'QZS',
                 'QZ': 'QZS', 'GI': 'IRN'}
# RTK-DUAL datasheet Table 5.1-9 signal IDs: GPS/QZSS L1 C/A=1, L5Q=8; GLONASS L1 C/A=1;
# Galileo E1=7, E5a=1; BeiDou B1=1, B2a=4. (5/7 kept as NMEA 4.11 fallbacks.)
GSV_SIGNAL_BAND = {
    ('GPS', 1): 'L1', ('GPS', 8): 'L5', ('GPS', 7): 'L5', ('QZS', 1): 'L1', ('QZS', 8): 'L5',
    ('QZS', 7): 'L5', ('GLO', 1): 'L1', ('GAL', 7): 'L1', ('GAL', 1): 'L5', ('GAL', 2): 'E5b',
    ('BDS', 1): 'L1', ('BDS', 4): 'L5', ('BDS', 5): 'L5', ('IRN', 1): 'L5',
}

# Read-only queries that are safe to send (datasheets 5.2 / 5.3).
SAFE_QUERIES = ('PLSC,VER', 'PLSC,FIXRATE,?', 'PLSC,GETBASEXYZ', 'PLSC,UART2,{PLSC,ANTDIST,?}',
                'PLSC,UART2,{PLSC,ANTDISTDEV,?}', 'PAIR431')


def checksum(body: str) -> str:
    value = 0
    for char in body:
        value ^= ord(char)
    return f'{value:02X}'


def build_command(body: str) -> bytes:
    body = body.strip()
    if body.startswith('$'):
        body = body[1:]
    if '*' in body:
        body = body.split('*', 1)[0]
    return f'${body}*{checksum(body)}\r\n'.encode('ascii')


def is_safe_query(body: str) -> bool:
    body = body.strip().lstrip('$').split('*', 1)[0]
    return body in SAFE_QUERIES or body.endswith(',?') or body.endswith(',?}')


def _f(value: str):
    try:
        return float(value) if value != '' else None
    except ValueError:
        return None


def _i(value: str):
    try:
        return int(value) if value != '' else None
    except ValueError:
        try:
            return int(float(value))
        except ValueError:
            return None


def _latlon(value: str, hemi: str, degree_digits: int):
    if not value:
        return None
    try:
        deg = int(value[:degree_digits])
        minutes = float(value[degree_digits:])
    except ValueError:
        return None
    result = deg + minutes / 60.0
    return -result if hemi in ('S', 'W') else result


def sat_key(system: str | None, prn: int):
    """Map an NMEA satellite number to the (system, prn) key used for RTCM MSM satellites."""
    if prn is None or system is None:
        return None
    if system == 'GPS':
        if 193 <= prn <= 202:
            return ('QZS', prn)
        if 33 <= prn <= 64:
            return ('SBS', prn + 87)
        return ('GPS', prn)
    if system == 'QZS':
        return ('QZS', prn if prn > 192 else prn + 192)
    if system == 'GLO':
        return ('GLO', prn - 64 if prn > 64 else prn)
    if system == 'GAL':
        return ('GAL', prn - 300 if prn > 300 else prn)
    if system == 'BDS':
        if prn > 400:
            return ('BDS', prn - 400)
        if prn > 200:
            return ('BDS', prn - 200)
        return ('BDS', prn)
    return (system, prn)


def parse(line: str) -> dict | None:
    line = line.strip()
    if not line.startswith('$') or len(line) < 6:
        return None
    star = line.rfind('*')
    if star > 0 and len(line) >= star + 3:
        body = line[1:star]
        cs_ok = line[star + 1:star + 3].upper() == checksum(body)
    else:
        body, cs_ok = line[1:], None
    fields = body.split(',')
    head = fields[0]
    msg = {'raw': line, 'cs_ok': cs_ok, 'fields': fields}
    if head.startswith('P'):
        msg['talker'] = 'P'
        msg['kind'] = head
    else:
        msg['talker'] = head[:2]
        msg['kind'] = head[2:]
    try:
        decoder = _DECODERS.get(msg['kind'])
        if decoder:
            decoder(msg, fields)
        elif head.startswith('PAIR'):
            _pair(msg, fields)
    except (IndexError, ValueError):
        msg['decode_error'] = True
    return msg


def _gga(msg, f):
    msg.update(utc=f[1], lat=_latlon(f[2], f[3], 2), lon=_latlon(f[4], f[5], 3), quality=_i(f[6]),
               nsat=_i(f[7]), hdop=_f(f[8]), alt=_f(f[9]), geoid=_f(f[11]) if len(f) > 11 else None,
               age=_f(f[13]) if len(f) > 13 else None, ref_id=f[14] if len(f) > 14 else '')


def _rmc(msg, f):
    msg.update(utc=f[1], status=f[2], lat=_latlon(f[3], f[4], 2), lon=_latlon(f[5], f[6], 3),
               sog_kn=_f(f[7]), cog=_f(f[8]), date=f[9], mode=f[12] if len(f) > 12 else '',
               nav_status=f[13] if len(f) > 13 else '')


def _gll(msg, f):
    msg.update(lat=_latlon(f[1], f[2], 2), lon=_latlon(f[3], f[4], 3), utc=f[5], status=f[6],
               mode=f[7] if len(f) > 7 else '')


def _vtg(msg, f):
    msg.update(cog=_f(f[1]), sog_kn=_f(f[5]), sog_kmh=_f(f[7]), mode=f[9] if len(f) > 9 else '')


def _gsa(msg, f):
    prns = [_i(v) for v in f[3:15] if v != '']
    sysid = _i(f[18]) if len(f) > 18 else None
    system = GSA_SYSTEM.get(sysid) if sysid is not None else TALKER_SYSTEM.get(msg['talker'])
    msg.update(mode1=f[1], mode2=_i(f[2]), prns=prns, pdop=_f(f[15]), hdop=_f(f[16]),
               vdop=_f(f[17]), sysid=sysid, system=system,
               sats=[k for k in (sat_key(system, p) for p in prns) if k])


def _gsv(msg, f):
    rest = len(f) - 4
    blocks = rest // 4
    signal = _i(f[-1]) if rest % 4 == 1 else None
    system = TALKER_SYSTEM.get(msg['talker'])
    sats = []
    for b in range(blocks):
        prn = _i(f[4 + b * 4])
        key = sat_key(system, prn)
        if key is None:
            continue
        sats.append({'key': key, 'elev': _i(f[5 + b * 4]), 'az': _i(f[6 + b * 4]),
                     'cn0': _i(f[7 + b * 4])})
    msg.update(total=_i(f[1]), num=_i(f[2]), in_view=_i(f[3]), signal=signal, system=system, sats=sats)


def _hdt(msg, f):
    msg.update(heading=_f(f[1]))


def _gst(msg, f):
    msg.update(utc=f[1], rms=_f(f[2]), smaj=_f(f[3]), smin=_f(f[4]), orient=_f(f[5]),
               lat_sd=_f(f[6]), lon_sd=_f(f[7]), alt_sd=_f(f[8]))


def _plshd(msg, f):
    # RTK-DUAL Table 5.2-2: valid(0 invalid / 1 dual-antenna / 9 MEMS), sats ANT1, sats ANT2,
    # antenna distance (m), heading ANT1->ANT2, elevation.
    msg.update(valid=_i(f[1]), sats_ant1=_i(f[2]), sats_ant2=_i(f[3]), length=_f(f[4]),
               heading=_f(f[5]), elevation=_f(f[6]))


def _plsv(msg, f):
    msg.update(ve=_f(f[1]), vn=_f(f[2]), vd=_f(f[3]))


def _plsr(msg, f):
    msg.update(reply=f[1] if len(f) > 1 else '', values=f[2:])


def _pair(msg, f):
    if f[0] == 'PAIR001' and len(f) >= 3:
        msg.update(ack_cmd=f[1], ack_result=_i(f[2]))
    msg.update(values=f[1:])


_DECODERS = {'GGA': _gga, 'RMC': _rmc, 'GLL': _gll, 'VTG': _vtg, 'GSA': _gsa, 'GSV': _gsv,
             'HDT': _hdt, 'GST': _gst, 'PLSHD': _plshd, 'PLSV': _plsv, 'PLSVD': _plsv,
             'PLSR': _plsr}
