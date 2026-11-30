#!/usr/bin/env python3
"""RTK link inspector: base RTK-1612 -> RP2040 -> LoRa -> RTK-DUAL, recorded and explained.

  python rtk_link_inspector.py                 GUI with real serial ports
  python rtk_link_inspector.py --simulate      GUI with synthetic data (no hardware)
  python rtk_link_inspector.py --replay DIR    GUI replaying a recorded session folder
  python rtk_link_inspector.py --replay DIR --no-gui   print the analysis summary only
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from session import SessionLog, default_log_root, read_raw_session  # noqa: E402


def analyse_offline(folders, log_root: Path) -> int:
    from engine import Engine
    chunks = sorted((c for folder in folders for c in read_raw_session(folder)), key=lambda c: c[0])
    if not chunks:
        print(f'{folders}: 沒有 raw_*.bin / raw_*.idx.csv', file=sys.stderr)
        return 1
    session = SessionLog(log_root, {'mode': 'offline-replay', 'replay_of': [str(f) for f in folders]},
                         f'analysis_{folders[0].name}')
    engine = Engine(session)
    clock = [chunks[0][0]]
    engine.now_fn = lambda: clock[0]
    for role in {c[1] for c in chunks}:
        engine.on_status(role, 'open', '重播', t=chunks[0][0] - 1)
    next_tick = chunks[0][0]
    for t, role, data in chunks:
        while next_tick <= t:
            clock[0] = next_tick
            engine.tick(next_tick)
            next_tick += 0.2
        clock[0] = t
        engine.on_bytes(role, t, data)
    end = chunks[-1][0]
    for k in range(60):
        clock[0] = end + k * 0.2
        engine.tick(clock[0])
    text, data = engine.summary()
    session.close(text, data)
    sys.stdout.reconfigure(encoding='utf-8')
    print(text)
    print(f'分析結果（CSV）寫在 {session.dir}')
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--simulate', action='store_true', help='synthetic data, no hardware')
    parser.add_argument('--replay', type=Path, nargs='+',
                        help='session folder(s) recorded by this tool; give the base laptop and the '
                             'rover laptop folders together to merge them')
    parser.add_argument('--speed', type=float, default=1.0, help='replay speed factor')
    parser.add_argument('--no-gui', action='store_true', help='with --replay: analyse and print summary')
    parser.add_argument('--logs', type=Path, default=None, help='where session folders are written')
    args = parser.parse_args(argv)
    log_root = args.logs or default_log_root()
    if args.replay and args.no_gui:
        return analyse_offline(args.replay, log_root)
    import gui
    mode = 'replay' if args.replay else ('simulate' if args.simulate else 'serial')
    gui.run(mode, args.replay, args.speed, log_root)
    return 0


if __name__ == '__main__':
    sys.exit(main())
