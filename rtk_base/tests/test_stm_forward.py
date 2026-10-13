import io
import sys
import unittest
from collections import deque
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import stm_forward


class ForwardDiagnosticsTests(unittest.TestCase):
    def run_forward(self, chunks, diagnose):
        clock = [0.0]

        class Source:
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

        class Destination:
            def __init__(self):
                self.output = bytearray()

            def write(self, data):
                # Force repeated partial writes to exercise byte counting.
                count = min(len(data), 3)
                self.output.extend(data[:count])
                return count

        class TCP:
            def __init__(self):
                self.output = bytearray()

            def pump(self, data=b''):
                self.output.extend(data)

        destination, tcp = Destination(), TCP()
        messages = io.StringIO()
        with patch.object(stm_forward.time, 'monotonic', side_effect=lambda: clock[0]), \
                redirect_stderr(messages):
            with self.assertRaises(KeyboardInterrupt):
                stm_forward.forward(Source(), destination, tcp, diagnose=diagnose)
        return bytes(destination.output), bytes(tcp.output), messages.getvalue()

    def test_diagnostics_count_partial_writes_without_modifying_uart_or_tcp(self):
        binary = b'\xd3\x00\x13\x00,\r\n\xff' + bytes(range(40))
        uart, tcp, messages = self.run_forward([b'', binary, b'\x00\r\n'], diagnose=True)
        self.assertEqual(uart, binary + b'\x00\r\n')
        self.assertEqual(tcp, uart)
        self.assertIn('inB=0 outB=0 totalIn=0 totalOut=0 raw=-', messages)
        self.assertIn(f'inB={len(binary)} outB={len(binary)}', messages)
        self.assertIn('raw=' + binary[:32].hex(' '), messages)
        self.assertIn(f'totalIn={len(uart)} totalOut={len(uart)}', messages)

    def test_default_forwarding_has_no_periodic_diagnostic_output(self):
        binary = b'\x00,\r\n\xff\xd3'
        uart, tcp, messages = self.run_forward([binary, b'', binary], diagnose=False)
        self.assertEqual(uart, binary * 2)
        self.assertEqual(tcp, uart)
        self.assertEqual(messages, '')

    def test_zero_write_still_stops_forwarding(self):
        class Source:
            in_waiting = 1
            def read(self, size):
                return b'\xd3'

        class Destination:
            def write(self, data):
                return 0

        with self.assertRaises(stm_forward.serial.SerialTimeoutException):
            stm_forward.forward(Source(), Destination(), diagnose=True)


if __name__ == '__main__':
    unittest.main()
