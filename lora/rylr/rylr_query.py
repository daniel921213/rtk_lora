#!/usr/bin/env python3
"""Read-only: catch a transparent RYLR998's 10 s boot AT window and print its settings.

Run, then power-cycle the module (unplug/replug its USB-TTL), e.g.
python rylr_query.py --port COM8
Only queries are sent; nothing is changed.
"""

import argparse
import time

import serial

QUERIES = ('AT+BAND?', 'AT+PARAMETER?', 'AT+CRFOP?', 'AT+IPR?', 'AT+CPIN?')


def ask(port, command, wait):
    port.reset_input_buffer()
    port.write(command.encode('ascii') + b'\r\n')
    end = time.time() + wait
    reply = bytearray()
    while time.time() < end:
        reply += port.read(256)
    return reply.decode('ascii', errors='replace').strip()


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--port', required=True, help='USB-TTL port of the module, e.g. COM8')
    parser.add_argument('--baud', type=int, default=115200)
    parser.add_argument('--wait', type=float, default=300, help='Seconds to wait for the module')
    args = parser.parse_args()

    deadline = time.time() + args.wait
    print(f'Waiting for {args.port}; power-cycle the module now.', flush=True)
    while time.time() < deadline:
        try:
            with serial.Serial(args.port, args.baud, timeout=0.05) as port:
                while time.time() < deadline:
                    if '+OK' in ask(port, 'AT', 0.3):
                        for query in QUERIES:
                            print(f'{query:15} -> {ask(port, query, 0.5)}', flush=True)
                        return 0
        except serial.SerialException:
            time.sleep(0.3)  # Port busy or unplugged: retry until it is back.
    print('TIMEOUT: no +OK; was the module power-cycled while this was running?')
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
