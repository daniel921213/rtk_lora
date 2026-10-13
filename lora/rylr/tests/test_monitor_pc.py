import io
import sys
import unittest
from collections import deque
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import monitor_pc
from rtcm_transport import crc24q


def make_frame(payload):
    data = b'\xd3' + len(payload).to_bytes(2, 'big') + payload
    return data + crc24q(data).to_bytes(3, 'big')


class TransparentMonitorTests(unittest.TestCase):
    def capture(self, chunks):
        clock = [0.0]

        class Port:
            def __init__(self):
                self.chunks = deque(chunks)

            @property
            def in_waiting(self):
                return len(self.chunks[0]) if self.chunks else 0

            def read(self, size):
                if not self.chunks:
                    raise KeyboardInterrupt
                clock[0] += 1.0
                return self.chunks.popleft()

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        output = io.StringIO()
        with patch.object(monitor_pc.serial, 'Serial', return_value=Port()), \
                patch.object(monitor_pc.time, 'monotonic', side_effect=lambda: clock[0]), \
                redirect_stdout(output):
            with self.assertRaises(KeyboardInterrupt):
                monitor_pc.run_transparent('COM_TEST', 115200, 32, diagnose=True)
        return output.getvalue()

    def test_raw_binary_large_frame_and_fragmented_headers(self):
        # Include every byte and text resembling an AT record inside a >240-byte frame.
        first = make_frame(b'\x3e\xd0' + bytes(range(256)) + b'\x00,\r\n+RCV=69,5,hello')
        second = make_frame(b'\x43\x20abc')
        output = self.capture([first[:1], first[1:3], first[3:100],
                               first[100:240], first[240:] + second] + [b''] * 5)
        self.assertIn(f'[RTCM 1] type=1005 bytes={len(first)} CRC=OK', output)
        self.assertIn('[RTCM 2] type=1074', output)
        self.assertIn('CRC_OK=2 CRC_BAD=0 discarded_bytes=0', output)
        self.assertNotIn('[packet', output)
        self.assertNotIn('RSSI=', output)

    def test_corruption_noise_and_timeout_then_recovery(self):
        bad = bytearray(make_frame(b'\x3e\xd0broken'))
        bad[-1] ^= 1
        good = make_frame(b'\x3e\xd0good')
        output = self.capture([b'$GNGGA,noise\r\n', bytes(bad), good[:3]] +
                              [b''] * 4 + [good] + [b''] * 2)
        self.assertEqual(output.count('[RTCM '), 1)
        self.assertIn(f'[RTCM 1] type=1005 bytes={len(good)} CRC=OK', output)
        self.assertIn('CRC_OK=1 CRC_BAD=1', output)
        self.assertIn('[serial] bytes/s=0 first=-', output)


if __name__ == '__main__':
    unittest.main()
