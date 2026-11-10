#!/usr/bin/env python3
"""Send HELLO lines and an RTCM 1005 test frame from one transparent radio to another.

Both radios are connected to this computer through USB-TTL adapters, e.g.
python pc_link_test.py --tx COM5 --rx COM8
python pc_link_test.py --tx COM5 --rx COM8 --stream 60   # 6 frames/s like the base
# Outdoor-sized epoch (about 1225 bytes/s), sent in one burst or paced:
python pc_link_test.py --tx COM5 --rx COM8 --stream 30 --frame-bytes 25,300,300,250,200,150
python pc_link_test.py --tx COM5 --rx COM8 --stream 30 --frame-bytes 25,300,300,250,200,150 --chunk 200 --gap-ms 60
Power the radios at least 10 seconds before running, so the boot AT window is over.
"""

import argparse
import time

import serial

from rtcm_transport import RTCMParser, crc24q

# CRC-valid RTCM3 1005 test frame (25 bytes).
FRAME = bytes.fromhex('d3 00 13 3e d0 00 02 38 f4 5d 0b 00 0b 79 e9 b6 80 06 25 90 08 00 01 f4 05')


def make_frame(size, seq):
    """CRC-valid RTCM3 frame of `size` bytes (6..1029) with a changing payload."""
    body = bytes((seq * 7 + i * 37) & 0xff for i in range(size - 6))
    frame = b'\xd3' + (size - 6).to_bytes(2, 'big') + body
    return frame + crc24q(frame).to_bytes(3, 'big')


def stream(args):
    """Mimic the base station: one burst of RTCM frames per second, optionally paced."""
    sizes = [int(value) for value in args.frame_bytes.split(',')] if args.frame_bytes else None
    if sizes and not all(6 <= size <= 1029 for size in sizes):
        raise SystemExit('--frame-bytes values must be 6..1029')
    rtcm = RTCMParser()
    sent = received = received_bytes = 0
    with serial.Serial(args.rx, args.baud, timeout=0.05) as rx, \
            serial.Serial(args.tx, args.baud, timeout=0.05) as tx:
        rx.reset_input_buffer()
        start = time.time()
        for second in range(args.stream):
            burst = (b''.join(make_frame(size, second * 16 + i) for i, size in enumerate(sizes))
                     if sizes else FRAME * 6)
            chunk = args.chunk or len(burst)
            for offset in range(0, len(burst), chunk):
                if offset and args.gap_ms:
                    end = time.time() + args.gap_ms / 1000
                    while time.time() < end:
                        data = rx.read(4096)
                        received_bytes += len(data)
                        received += len(rtcm.feed(data))
                tx.write(burst[offset:offset + chunk])
            sent += len(sizes) if sizes else 6
            if time.time() > start + second + 1:
                print(f'[{second + 1:3d}s] warning: paced burst took longer than 1 s', flush=True)
            while time.time() < start + second + 1:
                data = rx.read(4096)
                received_bytes += len(data)
                received += len(rtcm.feed(data))
            if (second + 1) % 5 == 0:
                print(f'[{second + 1:3d}s] sent={sent} received_CRC_OK={received} '
                      f'CRC_BAD={rtcm.crc_errors} rx_bytes/s={received_bytes / (second + 1):.0f}',
                      flush=True)
        end = time.time() + 2
        while time.time() < end:
            data = rx.read(4096)
            received_bytes += len(data)
            received += len(rtcm.feed(data))
    epoch = sum(sizes) if sizes else len(FRAME) * 6
    print(f'\nEpoch {epoch} bytes/s, chunk={args.chunk or "whole burst"}, gap={args.gap_ms} ms')
    print(f'Total: sent {sent} frames, received {received} CRC-OK '
          f'({100 * received / sent:.1f}%), CRC_BAD={rtcm.crc_errors}, '
          f'discarded_bytes={rtcm.discarded_bytes}')


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--tx', required=True, help='Port of the sending radio, e.g. COM5')
    parser.add_argument('--rx', required=True, help='Port of the receiving radio, e.g. COM8')
    parser.add_argument('--baud', type=int, default=115200)
    parser.add_argument('--rounds', type=int, default=3)
    parser.add_argument('--stream', type=int, default=0, metavar='SECONDS',
                        help='Instead of HELLO, send one burst of frames every second')
    parser.add_argument('--frame-bytes', metavar='N,N,...',
                        help='Frame sizes per second for --stream (default: six 25-byte frames)')
    parser.add_argument('--chunk', type=int, default=0,
                        help='Write each burst in pieces of this many bytes (0: whole burst)')
    parser.add_argument('--gap-ms', type=float, default=0,
                        help='Pause between pieces when --chunk is set')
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
