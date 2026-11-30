"""UBX messages documented in the RTK-DUAL datasheet 5.4 (RTK-DUAL-C, 460800 bps)."""
from __future__ import annotations

import struct

NAMES = {(0x01, 0x07): 'NAV-PVT', (0x01, 0x04): 'NAV-DOP', (0x01, 0x3C): 'NAV-RELPOSNED',
         (0x01, 0x20): 'NAV-TIMEGPS'}
FIX_TYPE = {0: 'no fix', 1: 'dead reckoning', 2: '2D', 3: '3D', 4: 'GNSS+DR', 5: 'time only'}
CARR = {0: '無載波解', 1: 'RTK 浮點', 2: 'RTK 固定'}
CORRECTION_AGE = {0: '無', 1: '0-1s', 2: '1-2s', 3: '2-5s', 4: '5-10s', 5: '10-15s', 6: '15-20s',
                  7: '20-30s', 8: '30-45s', 9: '45-60s', 10: '60-90s', 11: '90-120s'}


def checksum(data: bytes):
    a = b = 0
    for byte in data:
        a = (a + byte) & 0xFF
        b = (b + a) & 0xFF
    return a, b


def decode(cls: int, msg_id: int, payload: bytes) -> dict:
    name = NAMES.get((cls, msg_id), f'UBX-{cls:02X}-{msg_id:02X}')
    out = {'name': name, 'class': cls, 'id': msg_id, 'length': len(payload)}
    try:
        if (cls, msg_id) == (0x01, 0x07) and len(payload) >= 92:
            v = struct.unpack_from('<IHBBBBBBIiBBBBiiiiIIiiiiiIIHH4sihH', payload)
            flags, flags3 = v[11], v[28]
            out.update(itow=v[0], fix_type=v[10], fix_text=FIX_TYPE.get(v[10], '?'),
                       gnss_fix_ok=flags & 1, diff_soln=flags >> 1 & 1, carr_soln=flags >> 6 & 3,
                       carr_text=CARR.get(flags >> 6 & 3, '?'), num_sv=v[13], lon=v[14] * 1e-7,
                       lat=v[15] * 1e-7, height=v[16] / 1000, h_acc=v[18] / 1000, v_acc=v[19] / 1000,
                       pdop=v[27] * 0.01, invalid_llh=flags3 & 1,
                       correction_age=CORRECTION_AGE.get(flags3 >> 1 & 0xF, '>=120s'))
        elif (cls, msg_id) == (0x01, 0x04) and len(payload) >= 18:
            v = struct.unpack_from('<I7H', payload)
            out.update(itow=v[0], gdop=v[1] * 0.01, pdop=v[2] * 0.01, tdop=v[3] * 0.01,
                       vdop=v[4] * 0.01, hdop=v[5] * 0.01, ndop=v[6] * 0.01, edop=v[7] * 0.01)
        elif (cls, msg_id) == (0x01, 0x3C) and len(payload) >= 64:
            v = struct.unpack_from('<BBHIiiiii4sbbbbIIIII4sI', payload)
            flags = v[21]
            out.update(ref_station=v[2], itow=v[3], rel_n=v[4] / 100 + v[10] / 10000,
                       rel_e=v[5] / 100 + v[11] / 10000, rel_d=v[6] / 100 + v[12] / 10000,
                       length=v[7] / 100 + v[13] / 10000, heading=v[8] * 1e-5,
                       acc_heading=v[19] * 1e-5, gnss_fix_ok=flags & 1, diff_soln=flags >> 1 & 1,
                       rel_pos_valid=flags >> 2 & 1, carr_soln=flags >> 3 & 3,
                       carr_text=CARR.get(flags >> 3 & 3, '?'), is_moving=flags >> 5 & 1,
                       ref_pos_miss=flags >> 6 & 1, ref_obs_miss=flags >> 7 & 1,
                       heading_valid=flags >> 8 & 1)
        elif (cls, msg_id) == (0x01, 0x20) and len(payload) >= 16:
            v = struct.unpack_from('<IihbBI', payload)
            out.update(itow=v[0], ftow=v[1], week=v[2], leap=v[3], valid=v[4], t_acc=v[5])
    except struct.error as exc:
        out['decode_error'] = str(exc)
    return out
