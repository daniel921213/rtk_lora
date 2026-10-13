#!/usr/bin/env python3
"""Send HELLO lines and an RTCM 1005 test frame from one transparent radio to another.

Both radios are connected to this computer through USB-TTL adapters, e.g.
python pc_link_test.py --tx COM5 --rx COM8
python pc_link_test.py --tx COM5 --rx COM8 --stream 60   # 6 frames/s like the base
Power the radios at least 10 seconds before running, so the boot AT window is over.
"""

import argparse
import time

import serial

from rtcm_transport import RTCMParser

# CRC-valid RTCM3 1005 test frame (25 bytes).
FRAME = bytes.fromhex('d3 00 13 3e d0 00 02 38 f4 5d 0b 00 0b 79 e9 b6 80 06 25 90 08 00 01 f4 05')


def stream(args):
    """Mimic the base station: a burst of 6 RTCM frames (150 bytes) once per second."""
    rtcm = RTCMParser()
    sent = received = 0
    with serial.Serial(args.rx, args.baud, timeout=0.05) as rx, \
            serial.Serial(args.tx, args.baud, timeout=0.05) as tx:
        rx.reset_input_buffer()
        start = time.time()
        for second in range(args.stream):
            tx.write(FRAME * 6)
            sent += 6
            while time.time() < start + second + 1:
                received += len(rtcm.feed(rx.read(4096)))
            if (second + 1) % 5 == 0:
                print(f'[{second + 1:3d}s] sent={sent} received_CRC_OK={received} '
                      f'CRC_BAD={rtcm.crc_errors}', flush=True)
        end = time.time() + 2
        while time.time() < end:
            received += len(rtcm.feed(rx.read(4096)))
    print(f'\nTotal: sent {sent} frames, received {received} CRC-OK '
          f'({100 * received / sent:.1f}%), CRC_BAD={rtcm.crc_errors}')


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--tx', required=True, help='Port of the sending radio, e.g. COM5')
    parser.add_argument('--rx', required=True, help='Port of the receiving radio, e.g. COM8')
    parser.add_argument('--baud', type=int, default=115200)
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--stream', type=int, default=0, metavar='SECONDS',
                        help='Instead of HELLO, send 6 frames back-to-back every second')
    args = parser.parse_args()
    if args.stream > 0:
        stream(args)
        return

    expected = bytearray()
    received = bytearray()
    with serial.Serial(args.rx, args.baud, timeout=0.05) as rx, \
            serial.Serial(args.tx, args.baud, timeout=0.05) as tx:
        rx.reset_input_buffer()
        for i in range(args.rounds):
            for chunk in (f'HELLO{i}\r\n'.encode('ascii'), FRAME):
                tx.write(chunk)
                expected += chunk
                print(f'{args.tx} sent {len(chunk)} bytes: {chunk!r}', flush=True)
                end = time.time() + 0.6
                while time.time() < end:
                    received += rx.read(4096)
        end = time.time() + 2
        while time.time() < end:
            received += rx.read(4096)
        reply = tx.read(4096)

    print(f'\n{args.rx} received {len(received)} of {len(expected)} bytes')
    print(repr(bytes(received)))
    print('All bytes received intact:', bytes(received) == bytes(expected))
    print(f'RTCM test frame received {bytes(received).count(FRAME)} of {args.rounds} times')
    print(f'{args.tx} replied: {reply!r} (empty means transparent mode)')


if __name__ == '__main__':
    main()
