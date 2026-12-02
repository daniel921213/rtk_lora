"""One reader thread per serial port; bytes go to a queue as ('data', role, host_time, bytes)."""
from __future__ import annotations

import threading
import time

import serial
from serial.tools import list_ports

LORA_QUERIES = ('AT+BAND?', 'AT+PARAMETER?', 'AT+CRFOP?', 'AT+NETWORKID?', 'AT+ADDRESS?', 'AT+MODE?',
                'AT+IPR?', 'AT+CPIN?', 'AT+VER?', 'AT+UID?')
REPLY_KEY = {'NETWORK': 'NETWORKID'}   # the RYLR manual shows +NETWORK= for AT+NETWORKID?


def list_serial_ports():
    ports = []
    for p in sorted(list_ports.comports(), key=lambda p: (len(p.device), p.device)):
        ident = f' [{p.vid:04X}:{p.pid:04X}]' if p.vid is not None else ''
        ports.append((p.device, f'{p.device}  {p.description}{ident}'))
    return ports


class PortWorker(threading.Thread):
    def __init__(self, role, device, baud, dtr, rts, out_queue, auto_reconnect=True, lora_probe=False):
        super().__init__(daemon=True, name=f'port-{role}')
        self.role = role
        self.device = device
        self.baud = int(baud)
        self.dtr = bool(dtr)
        self.rts = bool(rts)
        self.q = out_queue
        self.auto_reconnect = auto_reconnect
        self.stop_event = threading.Event()
        self.probe_event = threading.Event()
        self.lora_probe_on_connect = lora_probe
        self.ser = None
        self.wlock = threading.Lock()

    # ------------------------------------------------------------------ control
    def stop(self):
        self.stop_event.set()

    def request_lora_probe(self):
        self.probe_event.set()

    def write(self, data: bytes):
        with self.wlock:
            ser = self.ser
            if ser is None or not ser.is_open:
                return None
            return ser.write(data)

    # ------------------------------------------------------------------ thread
    def _open(self):
        # Preset DTR/RTS before open(): the rover LoRa board is a CP2102 whose DTR (asserted =
        # physical LOW) resets the RYLR998. pyserial would otherwise assert DTR on open.
        ser = serial.Serial(port=None, baudrate=self.baud, timeout=0.05, write_timeout=0.5,
                            rtscts=False, dsrdtr=False)
        ser.dtr = self.dtr
        ser.rts = self.rts
        ser.port = self.device
        ser.open()
        with self.wlock:
            self.ser = ser

    def _close(self):
        with self.wlock:
            ser, self.ser = self.ser, None
        if ser is not None:
            try:
                ser.close()
            except (serial.SerialException, OSError):
                pass

    def run(self):
        while not self.stop_event.is_set():
            try:
                self._open()
            except (serial.SerialException, OSError, ValueError) as exc:
                self.q.put(('status', self.role, 'error', f'{self.device}: {exc}', None))
                if not self.auto_reconnect:
                    break
                self.stop_event.wait(2.0)
                continue
            self.q.put(('status', self.role, 'open', f'{self.device} @ {self.baud} DTR={int(self.dtr)} RTS={int(self.rts)}', None))
            if self.lora_probe_on_connect:
                self.probe_event.set()
            try:
                while not self.stop_event.is_set():
                    if self.probe_event.is_set():
                        self.probe_event.clear()
                        self._lora_probe()
                    waiting = self.ser.in_waiting
                    data = self.ser.read(waiting if waiting else 1)
                    if data:
                        self.q.put(('data', self.role, time.time(), data))
            except (serial.SerialException, OSError, TypeError, AttributeError) as exc:
                if not self.stop_event.is_set():
                    self.q.put(('status', self.role, 'error', f'{self.device}: {exc}', None))
            finally:
                self._close()
            if not self.auto_reconnect:
                break
            self.stop_event.wait(2.0)
        self.q.put(('status', self.role, 'closed', self.device, None))

    # ------------------------------------------------------------------ RYLR998 boot-window read
    def _collect(self, seconds, stop_on=None):
        got = bytearray()
        end = time.monotonic() + seconds
        while time.monotonic() < end:
            waiting = self.ser.in_waiting
            data = self.ser.read(waiting if waiting else 1)
            if data:
                self.q.put(('data', self.role, time.time(), data))
                got += data
                if stop_on and stop_on in got:
                    break
        return bytes(got)

    def _lora_probe(self):
        """Pulse DTR (CP2102 active-low -> RYLR998 reset), then only *read* settings in the
        10-second AT window. Never sends a setting, and never writes after 8.5 s so no AT text
        can be transmitted over the air once the module is transparent again."""
        info = lambda text: self.q.put(('status', self.role, 'info', text, None))
        info('DTR 拉低 100 ms 重置 LoRa，接著在 AT 視窗內唯讀查詢設定…')
        self.ser.dtr = True
        time.sleep(0.1)
        self.ser.dtr = self.dtr
        released = time.monotonic()
        deadline = released + 8.5
        self._collect(0.3)
        ok = False
        attempts = 0
        while time.monotonic() < released + 2.8 and attempts < 10:
            attempts += 1
            self.ser.write(b'AT\r\n')
            if b'+OK' in self._collect(0.25, b'+OK'):
                ok = True
                break
        if not ok:
            self.q.put(('status', self.role, 'lora_at',
                        'AT 沒有回應：DTR 沒接到 RYLR998 reset、或不是 CP2102 板；模組可能一直在透傳模式', {}))
            return
        results = {}
        for cmd in LORA_QUERIES:
            if time.monotonic() >= deadline:
                break
            self.ser.write(cmd.encode() + b'\r\n')
            reply = self._collect(0.5, b'\n').decode('ascii', 'replace')
            for line in reply.splitlines():
                line = line.strip()
                if line.startswith('+ERR'):
                    results[cmd[3:-1]] = line          # file the error under the query that failed
                elif line.startswith('+') and '=' in line:
                    key, value = line[1:].split('=', 1)
                    key = key.strip()
                    results[REPLY_KEY.get(key, key)] = value.strip()
        left = max(0.0, released + 11.0 - time.monotonic())
        self.q.put(('status', self.role, 'lora_at',
                    f'AT 讀取完成；模組剛重開，約 {left:.0f} 秒後才開始透傳收資料', results))
