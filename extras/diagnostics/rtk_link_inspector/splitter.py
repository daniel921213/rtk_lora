"""Split a mixed serial byte stream into RTCM3 frames, NMEA, UBX, text lines and junk.

One splitter per port. RTCM is matched exactly like the RP2040 firmware does
(0xD3, 6 reserved bits = 0, 10-bit length, CRC-24Q), so frame counts are comparable.
A frame that never completes, or fails CRC, is reported as 'rtcm_bad' when its type
looks real; on the LoRa port that is what a lost radio packet looks like.
"""
from __future__ import annotations

from rtcm3 import crc24q

PRINTABLE = set(range(0x20, 0x7F)) | {0x0D, 0x0A, 0x09}
MAX_NMEA = 300
MAX_TEXT = 600


def plausible_type(mt: int) -> bool:
    return 1001 <= mt <= 1300 or 4000 <= mt <= 4095


class StreamSplitter:
    def __init__(self, stale_s: float = 1.0):
        self.buf = bytearray()
        self.last_t = 0.0
        self.stale_s = stale_s
        self.junk = bytearray()

    # ------------------------------------------------------------------ public
    def feed(self, data: bytes, t: float) -> list:
        self.buf += data
        self.last_t = t
        return self._parse(force=False)

    def flush(self, t: float) -> list:
        if self.buf and t - self.last_t > self.stale_s:
            return self._parse(force=True)
        if self.junk and t - self.last_t > self.stale_s:
            out = []
            self._emit_junk(out)
            return out
        return []

    # ------------------------------------------------------------------ helpers
    def _emit_junk(self, out):
        if self.junk:
            out.append(('junk', bytes(self.junk)))
            self.junk = bytearray()

    def _to_junk(self, count):
        self.junk += self.buf[:count]
        del self.buf[:count]

    def _valid_frame_at(self, pos):
        buf = self.buf
        if pos + 6 > len(buf) or buf[pos] != 0xD3 or buf[pos + 1] & 0xFC:
            return 0
        total = (((buf[pos + 1] & 3) << 8) | buf[pos + 2]) + 6
        if pos + total > len(buf):
            return 0
        end = pos + total
        if crc24q(bytes(buf[pos:end - 3])) == int.from_bytes(buf[end - 3:end], 'big'):
            return total
        return 0

    def _later_valid_frame(self, start):
        buf = self.buf
        j = buf.find(0xD3, start)
        while j >= 0:
            if self._valid_frame_at(j):
                return j
            j = buf.find(0xD3, j + 1)
        return -1

    # ------------------------------------------------------------------ parser
    def _parse(self, force: bool) -> list:
        out = []
        buf = self.buf
        while buf:
            b = buf[0]
            if b == 0xD3:
                if len(buf) < 3:
                    if force:
                        self._to_junk(1)
                        continue
                    break
                if buf[1] & 0xFC:
                    self._to_junk(1)
                    continue
                total = (((buf[1] & 3) << 8) | buf[2]) + 6
                mt = ((buf[3] << 4) | (buf[4] >> 4)) if len(buf) >= 5 else 0
                if len(buf) >= total:
                    if self._valid_frame_at(0):
                        self._emit_junk(out)
                        out.append(('rtcm', bytes(buf[:total])))
                        del buf[:total]
                        continue
                    nxt = self._later_valid_frame(1)
                    cut = nxt if 0 < nxt < total else total
                    if plausible_type(mt):
                        self._emit_junk(out)
                        out.append(('rtcm_bad', bytes(buf[:cut])))
                        del buf[:cut]
                    else:
                        self._to_junk(1)
                    continue
                # Incomplete: if a complete valid frame already sits behind it,
                # this header belonged to a frame that lost bytes (radio loss).
                nxt = self._later_valid_frame(1)
                if nxt > 0 or force:
                    cut = nxt if nxt > 0 else len(buf)
                    if len(buf) >= 5 and plausible_type(mt):
                        self._emit_junk(out)
                        out.append(('rtcm_bad', bytes(buf[:cut])))
                        del buf[:cut]
                    else:
                        self._to_junk(1)
                    continue
                break
            if b == 0xB5 and len(buf) >= 2 and buf[1] == 0x62:
                if len(buf) < 6:
                    if force:
                        self._to_junk(1)
                        continue
                    break
                length = buf[4] | (buf[5] << 8)
                if length > 4096:
                    self._to_junk(1)
                    continue
                total = length + 8
                if len(buf) < total:
                    if force:
                        self._to_junk(1)
                        continue
                    break
                a = c = 0
                for byte in buf[2:total - 2]:
                    a = (a + byte) & 0xFF
                    c = (c + a) & 0xFF
                if a == buf[total - 2] and c == buf[total - 1]:
                    self._emit_junk(out)
                    out.append(('ubx', buf[2], buf[3], bytes(buf[6:total - 2])))
                    del buf[:total]
                else:
                    self._to_junk(1)
                continue
            if b in PRINTABLE:
                limit = MAX_NMEA if b == 0x24 else MAX_TEXT
                end = -1
                bad = -1
                for i in range(min(len(buf), limit)):
                    c = buf[i]
                    if c == 0x0A:
                        end = i
                        break
                    if c not in PRINTABLE:
                        bad = i
                        break
                if end >= 0:
                    line = bytes(buf[:end + 1]).decode('ascii', 'replace').strip()
                    del buf[:end + 1]
                    if line:
                        self._emit_junk(out)
                        out.append(('nmea' if line.startswith('$') else 'text', line))
                    continue
                if bad >= 0:
                    self._to_junk(bad)
                    continue
                if len(buf) >= limit or force:
                    if force and len(buf) < limit:
                        line = bytes(buf).decode('ascii', 'replace').strip()
                        del buf[:]
                        if line:
                            self._emit_junk(out)
                            out.append(('nmea' if line.startswith('$') else 'text', line))
                        continue
                    self._to_junk(1)
                    continue
                break
            # Anything else is junk until the next possible start byte.
            i = 1
            while i < len(buf) and buf[i] != 0xD3 and buf[i] != 0xB5 and buf[i] not in PRINTABLE:
                i += 1
            self._to_junk(i)
        if force or not buf:
            self._emit_junk(out)
        return out
