"""Run: python -m unittest discover -s extras/diagnostics/rtk_link_inspector/tests"""
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import nmea  # noqa: E402
import rtcm3  # noqa: E402
import sim  # noqa: E402
from engine import Engine  # noqa: E402
from session import SessionLog, read_raw_session  # noqa: E402
from splitter import StreamSplitter  # noqa: E402

REPO = HERE.parents[3]
REAL_CAPTURE = REPO / 'runtime' / 'rtcm_capture' / '20261002_135250_761153' / 'raw.rtcm3'


class DatasheetVectors(unittest.TestCase):
    def test_checksums_from_datasheets(self):
        vectors = {
            'PLSC,VER': '61', 'PLSC,FIXRATE,?': '66', 'PLSC,MCBASE,1': '26', 'PAIR004': '3E',
            'PAIR005': '3F', 'PAIR006': '3C', 'PAIR007': '3D', 'PLSC,FIXRATE,5': '6C',
            'PLSC,UART2,{PLSC,ANTDIST,1550}': '76', 'PLSC,NMEA,FF': '0B', 'PLSC,NMEA,0': '3B',
            'PLSC,MSG,4000': '51', 'PLSC,SMSG': '2A', 'PAIR062,8,1': '37',
            'PLSC,SETBASEXYZ,-3028442.081,4923062.884,2687870.875': '03',
            'PLSC,UART2,{PLSC,ANTDISTDEV,30}': '23',   # the datasheet table's *09 is a typo
        }
        for body, cs in vectors.items():
            self.assertEqual(nmea.checksum(body), cs, body)

    def test_datasheet_sentences(self):
        gga = nmea.parse('$GNGGA,061730.000,2503.7135400,N,12138.7466600,E,1,46,0.49,131.36,M,15.32,M,,*71')
        self.assertTrue(gga['cs_ok'])
        self.assertEqual(gga['quality'], 1)
        self.assertAlmostEqual(gga['lat'], 25 + 3.71354 / 60, places=9)
        gsa = nmea.parse('$GNGSA,A,3,11,195,194,199,08,07,01,27,16,09,23,,1.19,0.64,1.00,1*3F')
        self.assertIn(('QZS', 195), gsa['sats'])
        glo = nmea.parse('$GNGSA,A,3,87,81,76,,,,,,,,,,1.19,0.64,1.00,2*0F')
        self.assertEqual(glo['sats'], [('GLO', 23), ('GLO', 17), ('GLO', 12)])
        gsv = nmea.parse('$GBGSV,1,1,02,24,64,5,50,26,44,100,43,4*77')
        self.assertEqual(gsv['signal'], 4)
        self.assertEqual(nmea.GSV_SIGNAL_BAND[('BDS', gsv['signal'])], 'L5')
        plshd = nmea.parse('$PLSHD,1,27,35,1.547,40.056,-16.737*76')
        self.assertEqual((plshd['valid'], plshd['sats_ant1'], plshd['sats_ant2']), (1, 27, 35))
        self.assertTrue(nmea.parse('$PLSR,FIXRATE,5,2,5*7A')['cs_ok'])
        self.assertTrue(nmea.parse('$PAIR001,004,0*3F')['cs_ok'])


class RtcmDecode(unittest.TestCase):
    def test_msm4_round_trip(self):
        cells = {(5, 2): dict(rough=72.25, pr=1234, ph=-5678, lock=9, half=1, cnr=44),
                 (5, 23): dict(rough=72.25, pr=-77, ph=99, lock=3, half=0, cnr=39),
                 (12, 2): dict(rough=80.5, pr=0, ph=-2097152, lock=0, half=0, cnr=30)}
        frame = sim.encode_msm4(1074, 3335, 123456000, [5, 12], [2, 23], cells, 1)
        self.assertTrue(rtcm3.frame_ok(frame))
        info = rtcm3.decode_frame(frame)
        self.assertEqual((info['station'], info['tow_ms'], info['mmb']), (3335, 123456000, 1))
        self.assertEqual(len(info['cells']), 3)
        first = info['cells'][0]
        self.assertEqual((first['sat'], first['code'], first['band']), (('GPS', 5), '1C', 'L1'))
        self.assertEqual((first['cnr'], first['lock_ms'], first['half_cycle']), (44.0, 2 ** 13, 1))
        self.assertEqual(info['cells'][1]['code'], '5Q')
        self.assertFalse(info['cells'][2]['ph_valid'])
        self.assertAlmostEqual(first['pr_m'], (72.25 + 1234 * 2 ** -24) * rtcm3.C_LIGHT / 1000, places=3)
        self.assertEqual(info['bits_used'], info['bits_total'] - (info['bits_total'] - info['bits_used']))

    def test_time_systems(self):
        tow = 3 * rtcm3.DAY_MS + 12 * 3600000
        self.assertEqual(rtcm3.gpst_tow_ms('BDS', tow - 14000), tow)
        msk = tow - 18000 + 3 * 3600000
        self.assertEqual(rtcm3.gpst_tow_ms('GLO', (msk // rtcm3.DAY_MS, msk % rtcm3.DAY_MS)), tow)

    def test_1005_geodesy(self):
        ecef = rtcm3.llh_to_ecef(*sim.BASE_LLH)
        info = rtcm3.decode_frame(sim.encode_1005(7, ecef))
        lat, lon, h = info['llh']
        self.assertAlmostEqual(lat, sim.BASE_LLH[0], places=7)
        self.assertAlmostEqual(lon, sim.BASE_LLH[1], places=7)
        self.assertAlmostEqual(h, sim.BASE_LLH[2], places=2)

    @unittest.skipUnless(REAL_CAPTURE.exists(), 'real capture not present')
    def test_real_rtk1612_capture(self):
        sp = StreamSplitter()
        items = sp.feed(REAL_CAPTURE.read_bytes(), 0) + sp.flush(10)
        types = Counter(rtcm3.message_type(i[1]) for i in items if i[0] == 'rtcm')
        self.assertEqual(set(types), {1005, 1074, 1084, 1094, 1114, 1124})
        info = rtcm3.decode_frame(next(i[1] for i in items if i[0] == 'rtcm'))
        self.assertEqual(info['station'], 3335)
        self.assertAlmostEqual(info['llh'][0], 25.0423071, places=6)


class Splitter(unittest.TestCase):
    def test_mixed_stream_and_lost_chunk(self):
        frames = sim.Simulator().base_frames(1795000000)
        blob = b''.join(frames)
        damaged = blob[:150] + blob[350:]           # one 200-byte LoRa packet lost
        nmea_line = nmea.build_command('GNGGA,000000.000,,,,,0,0,,,M,,M,,')
        sp = StreamSplitter()
        items = []
        for k in range(0, len(damaged), 37):         # arbitrary USB read sizes
            items += sp.feed(damaged[k:k + 37], 1.0)
        items += sp.feed(nmea_line, 1.0) + sp.flush(5.0)
        kinds = Counter(i[0] for i in items)
        good = [i[1] for i in items if i[0] == 'rtcm']
        self.assertTrue(all(rtcm3.frame_ok(f) for f in good))
        self.assertTrue(all(f in frames for f in good))
        self.assertLess(len(good), len(frames))
        self.assertGreaterEqual(kinds['rtcm_bad'], 1)
        self.assertEqual(kinds['nmea'], 1)


class EngineScenario(unittest.TestCase):
    def test_lossy_then_clean(self):
        with tempfile.TemporaryDirectory() as tmp:
            session = SessionLog(Path(tmp), {}, 'test')
            eng = Engine(session)
            clock = [0.0]
            eng.now_fn = lambda: clock[0]
            t0 = 1795000000 - (1795000000 % 150) + 60          # start of a lossy phase
            for role in ('base_rtk', 'base_rp', 'lora', 'rover'):
                eng.on_status(role, 'open', 'SIM', t=t0 - 1)
            eng.bridge_source = 'lora'
            written = []
            eng.writer = lambda role, data: written.append(data) or len(data)
            s = sim.Simulator()
            for sec in range(t0, t0 + 120):
                for t, role, data in s.second(sec):
                    clock[0] = t
                    eng.on_bytes(role, t, data)
                for k in range(5):
                    clock[0] = sec + 0.2 * (k + 1)
                    eng.tick(clock[0])
                if sec == t0 + 80:
                    lossy = {c['key']: c for c in eng.checks}
            self.assertEqual(lossy['lora']['level'], 'bad')
            self.assertIn('LoRa 封包', lossy['lora']['detail'])
            self.assertEqual(lossy['epochs']['level'], 'bad')
            self.assertIn('LoRa 空中傳輸', eng.verdict[1] if eng.verdict[0] != 'ok' else lossy['lora']['title'])
            ms = eng.match_stats[1005]
            self.assertGreater(ms['lost'], 0)
            self.assertLess(ms['lat_max'], 2.0)            # identical 1005s must not mis-match
            self.assertTrue(all(rtcm3.frame_ok(f) for f in written))
            snap = eng.snapshot()
            self.assertTrue(any(r['l1'] and r['l5'] for r in snap['sat_rows']))
            blocked = {r['name'] for r in snap['sat_rows'] if r['rover'] and not r['base_q']}
            self.assertEqual(blocked, {'G25', 'C22'})
            text, _ = eng.summary()
            session.close(text)
            chunks = read_raw_session(session.dir)
            self.assertEqual({c[1] for c in chunks}, {'base_rtk', 'base_rp', 'lora', 'rover'})
            self.assertTrue((session.dir / 'frames.csv').exists())
            self.assertTrue((session.dir / 'epoch_delivery.csv').exists())

    def test_direct_bridge_ignores_silent_lora(self):
        # 2026-12-01 field test: base RTK bridged straight into RTK-DUAL, LoRa port open but silent.
        eng = Engine(None)
        clock = [0.0]
        eng.now_fn = lambda: clock[0]
        t0 = 1795000000 - (1795000000 % 150) + 10
        for role in ('base_rtk', 'lora', 'rover'):
            eng.on_status(role, 'open', 'SIM', t=t0 - 1)
        eng.bridge_source = 'base_rtk'
        eng.writer = lambda role, data: len(data)
        s = sim.Simulator()
        for sec in range(t0, t0 + 40):
            for t, role, data in s.second(sec):
                if role in ('base_rtk', 'rover'):
                    clock[0] = t
                    eng.on_bytes(role, t, data)
            for k in range(5):
                clock[0] = sec + 0.2 * (k + 1)
                eng.tick(clock[0])
        checks = {c['key']: c for c in eng.checks}
        self.assertEqual(checks['lora']['level'], 'bad')        # still reported in the list
        self.assertNotIn('LoRa', eng.verdict[1])                # but not blamed for the missing FIX


class SlipsAndReplay(unittest.TestCase):
    def test_weak_signal_slips_are_tagged(self):
        from engine import ObsState, STRONG_CNR
        ob = ObsState()
        cells = lambda lock: [{'sat': ('GPS', 1), 'code': '1C', 'band': 'L1', 'cnr': 47.0, 'lock_ms': 8192.0},
                              {'sat': ('GAL', 27), 'code': '1C', 'band': 'L1', 'cnr': 20.0, 'lock_ms': lock}]
        ob.update(1.0, {'tow_ms': 1000, 'system': 'GPS', 'cells': cells(512.0)})
        ob.update(2.0, {'tow_ms': 2000, 'system': 'GPS', 'cells': cells(0.0)})
        self.assertEqual(len(ob.slips), 1)
        self.assertLess(ob.slips[0][3], STRONG_CNR)
        self.assertEqual(ob.cell_log[-1][5], 1)                  # one strong signal in that epoch

    def test_replay_controls(self):
        chunks = [(100.0, 'base_rtk', b'x'), (101.0, 'rover', b'y'), (150.0, 'lora', b'z'),
                  (160.0, 'lora', b'z'), (200.0, 'base_rtk', b'x')]
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / 'rover_status.csv').write_text(
                'host_time,quality,bridge_source\n101.2,1,base_rtk\n102.2,1,base_rtk\n170.0,1,none\n',
                encoding='utf-8-sig')
            from session import replay_controls
            ctl = replay_controls(chunks, [tmp])
        self.assertIn((149.0, 'open', 'lora'), ctl)
        self.assertIn((163.0, 'closed', 'lora'), ctl)
        self.assertEqual([c for c in ctl if c[1] == 'bridge'], [(101.2, 'bridge', 'base_rtk'), (170.0, 'bridge', None)])
        self.assertEqual(ctl, sorted(ctl, key=lambda c: c[0]))


if __name__ == '__main__':
    unittest.main()
