#!/usr/bin/env python3
"""Self-test for scope.py and analyze.py without hardware.

Run:  python selftest.py      (Windows)   /   python3 selftest.py   (Linux)
"""

from __future__ import annotations

import math
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import analyze  # noqa: E402
from scope import (  # noqa: E402
    MockTransport,
    Scope,
    ScopeError,
    SerialTransport,
    block_run,
    decode_waveform,
    encode_block,
    fft_peak,
    parse_block_header,
    peak_envelope,
    read_block,
    scp_unwrap,
    scp_wrap,
)

failures = []


def check(name, cond, detail=""):
    if cond:
        print(f"ok   {name}")
    else:
        print(f"FAIL {name} {detail}")
        failures.append(name)


def make_scope(handshake="DTR", fmt=b"BYTE"):
    block = encode_block(b"\x01\x0a\x11\x13")  # NL / XON / XOFF inside binary data
    ascii_block = encode_block(b"1.0E-01,-2.5E-01,9.9E+37,3.0E+00\n")
    script = [
        (b"*IDN?", b"AGILENT TECHNOLOGIES,54622D,US00000000,A.02.31\n"),
        (b"*TST?", b"+0\n"),
        (b"*OPC?", b"1\n"),
        (b":TER?", b"+1\n"),
        (b"^:MEASure:FREQuency?", b"+1.000000E+03\n"),
        (b"^:MEASure:VRMS?", b"+9.9E+37\n"),
        (b":WAVeform:PREamble?", b"+0,+0,+4,+1,+1.0E-06,-2.0E-06,+0,+1.0E-01,+0.0E+00,+128\n"),
        (b":WAVeform:FORMat?", fmt + b"\n"),
        (b":WAVeform:POINts?", b"+4\n"),
        (b":WAVeform:DATA?", ascii_block if fmt.startswith(b"ASC") else block),
        (b":SYSTem:ERRor?", b'+0,"No error"\n'),
        (b":OPER?", b"+0\n"),
        (b":STATus?", b"1\n"),
        (b":TRIGger:SWEep?", b"AUTO\n"),
    ]
    t = MockTransport(script, handshake=handshake)
    return Scope(t), t


def test_scope():
    scope, t = make_scope()
    check("idn", scope.idn().startswith("AGILENT TECHNOLOGIES"))
    check("selftest", scope.selftest() == 0)
    check("trigger_event", scope.trigger_event() == 1)
    check("measure freq", scope.measure("FREQuency", "CHAN1") == 1.0e3)
    check("measure invalid -> None", scope.measure("VRMS", "CHAN1") is None)
    pre = scope.preamble()
    check("preamble points", pre["points"] == 4)
    check("binary block with NL/XON/XOFF", scope.waveform() == b"\x01\x0a\x11\x13")
    check("errors empty", scope.errors() == [])
    scope.lock(True)
    scope.digitize("CHAN1", "CHAN2")
    check("commands sent", b":SYSTem:LOCK ON" in t.written and b":DIGitize CHAN1,CHAN2" in t.written,
          t.written)

    # XON link refuses binary transfers, but reads ASCii waveforms
    scope, t = make_scope(handshake="XON", fmt=b"ASCII")
    try:
        scope.learn()
        check("XON refuses *LRN?", False)
    except ScopeError:
        check("XON refuses *LRN?", True)
    times, volts, pre = scope.capture("CHAN1", points=1000)
    check("XON capture uses ASCii", any(b":WAVeform:FORMat ASCII" in w for w in t.written), t.written)
    check("ASCii decode + hole", volts == [0.1, -0.25, None, 3.0], volts)
    check("time axis", abs(times[0] + 2e-6) < 1e-12 and abs(times[1] + 1e-6) < 1e-12, times)


class SeqReply:
    """Reply callable returning successive values (last one repeats)."""

    def __init__(self, *values):
        self.values = list(values)

    def __call__(self, _req):
        return self.values.pop(0) if len(self.values) > 1 else self.values[0]


# measure()'s check_data_ready: a stopped (or AUTO) scope may be measured
READY = [(b":OPER?", b"+0\n"), (b"^:TRIGger:SWEep?", b"AUTO\n")]


class GlitchSim:
    """Glitch trigger on a line carrying pulses of ``widths``: fires iff one\n    qualifies (LESSthan / GREaterthan); NORMal sweep keeps running otherwise."""

    def __init__(self, widths):
        self.widths, self.qual, self.t = widths, None, None

    def less(self, req):
        self.qual, self.t = "LESS", float(req.split()[-1])
        return b""

    def greater(self, req):
        self.qual, self.t = "GRE", float(req.split()[-1])
        return b""

    def fires(self):
        if self.qual is None:
            return False
        if self.qual == "LESS":
            return any(w < self.t for w in self.widths)
        return any(w > self.t for w in self.widths)

    def transport(self):
        return MockTransport([
            (b"^:TRIGger:GLITch:LESSthan", self.less),
            (b"^:TRIGger:GLITch:GREaterthan", self.greater),
            (b"^:TRIGger?", b":TRIG:MODE EDGE;SWE AUTO;EDGE:SOUR CHAN2;LEV +2.5E+00\n"),
            (b"^:TRIGger:SWEep?", b"AUTO\n"),
            (b":OPER?", lambda _r: b"+0\n" if self.fires() else b"+8\n"),
            (b":TER?", lambda _r: b"+1\n" if self.fires() else b"+0\n"),
        ])


def test_guards():
    # measure: 9.9E+37 right after a setup change -> asked once more
    t = MockTransport(READY + [(b":MEASure:VPP?", SeqReply(b"+9.9E+37\n", b"+2.5E+00\n"))])
    v = Scope(t).measure("VPP", "CHAN1", retry_wait=0.01)
    check("measure retries 9.9E+37 once", v == 2.5
          and sum(b":MEASure:VPP?" in w for w in t.written) == 2, t.written)
    t = MockTransport(READY + [(b":MEASure:VPP?", b"+9.9E+37\n")])
    v = Scope(t).measure("VPP", retry_wait=0.01)
    check("measure gives up -> None", v is None
          and sum(b":MEASure:VPP?" in w for w in t.written) == 2, t.written)

    # data reads: an undisplayed channel is refused before any data query
    t = MockTransport([(b":STATus?", b"0\n"), (b":OPER?", b"+0\n"), (b":TRIGger:SWEep?", b"AUTO\n")])
    try:
        Scope(t).capture("CHAN2")
        check("undisplayed channel refused", False)
    except ScopeError as exc:
        check("undisplayed channel refused", "not displayed" in str(exc)
              and not any(b"DATA?" in w for w in t.written), (exc, t.written))
    t = MockTransport([(b":STATus?", b"1\n"), (b":OPER?", b"+0\n"), (b":TRIGger:SWEep?", b"AUTO\n")])
    Scope(t).check_data_ready("FUNC")
    check("displayed function accepted", any(b":STATus? FUNCtion" in w for w in t.written), t.written)

    # pulse-width search by glitch-trigger bisection
    sim = GlitchSim((80e-9, 1.2e-6, 300e-9))
    t = sim.transport()
    r = Scope(t).find_pulse_width("D3", wait=0.05)
    check("pulse-width shortest brackets 80 ns",
          r is not None and r[0] <= 80e-9 <= r[1] and r[1] / r[0] <= 1.05, r)
    check("pulse-width restores trigger + run",
          t.written[-4:] == [b":TRIGger:MODE EDGE", b":TRIG:MODE EDGE;SWE AUTO;EDGE:SOUR CHAN2;LEV +2.5E+00",
                             b":TRIGger:SWEep AUTO", b":RUN"], t.written[-4:])
    r = Scope(sim.transport()).find_pulse_width("D3", longest=True, wait=0.05)
    check("pulse-width longest brackets 1.2 us",
          r is not None and r[0] <= 1.2e-6 <= r[1] and r[1] / r[0] <= 1.05, r)
    r = Scope(GlitchSim(()).transport()).find_pulse_width("D3", wait=0.05)
    check("pulse-width no pulse -> None", r is None, r)

    # .SCP: scope floppy / IntuiLink setup file
    idn = "AGILENT TECHNOLOGIES,54622D,US00000000,A.02.31"
    setup = bytes(range(256)) * 7 + b"|#|"
    f = scp_wrap(setup, idn, "bench")
    check("scp header like the scope's", f.startswith(
        b"     123|scp|1|54622D|AGILENT TECHNOLOGIES|US00000000|A.02.31|bench|"), f[:130])
    check("scp block #8 padded", f[123:133] == b"#8%08d" % len(setup), f[118:136])
    info, back = scp_unwrap(f)
    check("scp round trip", back == setup and info["model"] == "54622D"
          and info["comment"] == "bench", info)
    try:
        scp_unwrap(b"     999" + f[8:])
        check("scp bad offset refused", False)
    except ScopeError:
        check("scp bad offset refused", True)


def test_extensions():
    # acquire_single: running, running, stopped -> done; TER says triggered
    oper = SeqReply(b"+8\n", b"+8\n", b"+0\n")
    t = MockTransport([(b":OPER?", oper), (b":TER?", SeqReply(b"+0\n", b"+0\n", b"+1\n"))])
    s = Scope(t)
    waited = s.acquire_single(timeout=5, poll=0.01)
    check("acquire_single completes", waited < 5 and b":SINGle" in t.written, t.written)

    # acquire_single timeout -> STOP + error
    t = MockTransport([(b":OPER?", b"+40\n"), (b":TER?", b"+0\n")])
    s = Scope(t)
    try:
        s.acquire_single(timeout=0.1, poll=0.02)
        check("acquire_single timeout raises", False)
    except ScopeError:
        check("acquire_single timeout raises + STOP", t.written[-1] == b":STOP", t.written[-3:])

    # check_data_ready: running, NORMal sweep, no trigger -> refuse
    t = MockTransport([(b":OPER?", b"+40\n"), (b":TRIGger:SWEep?", b"NORM\n"),
                       (b":TER?", b"+0\n")])
    try:
        Scope(t).check_data_ready()
        check("no-trigger data query refused", False)
    except ScopeError:
        check("no-trigger data query refused", True)

    # transfer-time guard
    class SlowMock(MockTransport):
        baudrate = 9600
    t = SlowMock([(b":WAVeform:POINts?", b"+1000000\n")])
    try:
        Scope(t)._check_transfer("ASCii")
        check("transfer guard", False)
    except ScopeError as exc:
        check("transfer guard", "would take" in str(exc), exc)

    # POD capture: bits of each byte -> D0..D7
    pod_block = encode_block(bytes([0x01, 0x80, 0xFF]))
    t = MockTransport([
        (b":POD1:DISPlay?", b"1\n"), (b":OPER?", b"+0\n"), (b":TRIGger:SWEep?", b"AUTO\n"),
        (b":WAVeform:PREamble?", b"+0,+0,+3,+1,+1.0E-06,+0.0E+00,+0,+1,+0,+0\n"),
        (b":WAVeform:POINts?", b"+3\n"), (b":WAVeform:FORMat?", b"BYTE\n"),
        (b":WAVeform:DATA?", pod_block)])
    times, bits, _ = Scope(t).capture("POD1")
    check("POD bits", bits["D0"] == [1, 0, 1] and bits["D7"] == [0, 1, 1] and len(bits) == 8, bits)

    # screenshot format by link: BMP over GPIB (the scope packs TIFF slowly), else TIFF
    for hs, want in (("GPIB", b"BMP,SCReen"), ("DTR", b"TIFF,SCReen")):
        t = MockTransport([(b":DISPlay:DATA?", encode_block(b"img"))], handshake=hs)
        Scope(t).screen_image()
        check(f"default screenshot format on {hs}", t.written[-1] == b":DISPlay:DATA? " + want, t.written)
    t = MockTransport([(b":DISPlay:DATA?", encode_block(b"img"))], handshake="GPIB")
    Scope(t).screen_image(area="GRATicule")
    check("GRATicule stays TIFF on GPIB", t.written[-1] == b":DISPlay:DATA? TIFF,GRATicule", t.written)

    # trigger helpers emit the commands verified on the hardware
    t = MockTransport([])
    s = Scope(t)
    s.trigger_duration({"D2": 0, "D3": 1}, less=100e-6)
    s.trigger_sequence(find_levels={"D14": 0}, trigger_edge=("D11", "POS"), count=5,
                       reset_timer=50e-6, sweep="NORMal")
    s.trigger_spi("D11", "D13", "D14", data=b"\x12\x34")
    s.trigger_i2c("D2", "D3", "WRITE", addr=0x50, data=0x12)
    w = set(t.written)
    expect = {b":TRIGger:MODE DURation", b":TRIGger:DURation:PATTern 8,12",
              b":TRIGger:DURation:QUALifier LESSthan", b":TRIGger:DURation:LESSthan 0.0001",
              b":TRIGger:MODE SEQuence", b":TRIGger:SEQuence:PATTern1 0,16384",
              b":TRIGger:SEQuence:FIND PATTern1,ENTered", b":TRIGger:SEQuence:EDGE2 DIGital11,POS",
              b":TRIGger:SEQuence:TRIGger EDGE2,COUNt", b":TRIGger:SEQuence:COUNt 5",
              b":TRIGger:SEQuence:TIMer 5e-05", b":TRIGger:SEQuence:RESet TIMer",
              b":TRIGger:SWEep NORMal", b':TRIGger:SPI:PATTern:DATA "0x2C48","0xFFFF"',
              b":TRIGger:SPI:FRAMing NOTC", b":TRIGger:IIC:TRIGger:TYPE WRITe7",
              b":TRIGger:IIC:PATTern:ADDRess 80"}
    check("trigger helper commands", expect <= w, sorted(expect - w))
    try:
        s.trigger_sequence(find_levels={"D14": 0}, trigger_levels={"D13": 1}, reset_levels={"D2": 1})
        check("sequence resource conflict detected", False)
    except ScopeError:
        check("sequence resource conflict detected", True)

    # state / restore_state round trip
    settings = {q: q.rstrip("?") + " X" for q in __import__("scope").STATE_QUERIES}
    t = MockTransport([
        (lambda r: r.endswith(b"?") and r[:-1].decode() + "?" in settings,
         lambda r: settings[r.decode()].encode() + b"\n"),
        (b":SYSTem:ERRor?", b'+0,"No error"\n'), (b"*IDN?", b"AGILENT X\n"),
        (b":OPER?", b"+8\n"), (b"*OPC?", b"1\n")])
    s = Scope(t)
    st = s.state()
    check("state collects all subsystems", len(st["settings"]) == len(settings) and st["running"],
          len(st["settings"]))
    t.written.clear()
    s.restore_state(st)
    check("restore_state replays", b":CHANnel1 X" in t.written and b":RUN" in t.written,
          t.written[:4])


def test_decode_protocols():
    import decode

    # UART 115200 8N1, 10 samples/bit, idle high, "Hi" + 0x55
    baud, spb = 115200, 10
    line = [1] * 30
    for byte in b"Hi\x55":
        frame = [0] + [(byte >> k) & 1 for k in range(8)] + [1]
        for b in frame:
            line += [b] * spb
        line += [1] * 7
    t = [i / (baud * spb) for i in range(len(line))]
    frames = decode.uart(t, line, baud)
    check("UART decode", [f["value"] for f in frames] == [0x48, 0x69, 0x55]
          and not any(f["errors"] for f in frames), frames)
    check("UART baud auto", decode.detect_baud(t, line) == 115200, decode.detect_baud(t, line))

    # SPI mode 0, MSB first, CS active low: 0xA5 / MISO 0x3C
    clk, mosi, miso, cs = [0] * 4, [0] * 4, [0] * 4, [1] * 4
    for k in range(8):
        mo, mi = (0xA5 >> (7 - k)) & 1, (0x3C >> (7 - k)) & 1
        for c in (0, 0, 1, 1):
            clk.append(c)
            mosi.append(mo)
            miso.append(mi)
            cs.append(0)
    for _ in range(4):
        clk.append(0)
        mosi.append(0)
        miso.append(0)
        cs.append(1)
    t = list(range(len(clk)))
    w = decode.spi(t, clk, mosi, miso, cs, mode=0)
    check("SPI decode", len(w) == 1 and w[0]["mosi"] == 0xA5 and w[0]["miso"] == 0x3C, w)

    # I2C: START, addr 0x50 W ACK, data 0x12 NACK, STOP
    scl, sda = [1, 1], [1, 1]

    def put(c, d):
        scl.append(c)
        sda.append(d)

    put(1, 0)  # START: SDA falls while SCL high
    for bit in [(0xA0 >> (7 - k)) & 1 for k in range(8)] + [0] \
            + [(0x12 >> (7 - k)) & 1 for k in range(8)] + [1]:
        put(0, bit)
        put(1, bit)
        put(0, bit)
    put(0, 0)
    put(1, 0)
    put(1, 1)  # STOP: SDA rises while SCL high
    t = list(range(len(scl)))
    ev = decode.i2c(t, scl, sda)
    kinds = [e["type"] for e in ev]
    check("I2C decode", kinds == ["START", "ADDR", "DATA", "STOP"]
          and ev[1]["addr"] == 0x50 and ev[1]["rw"] == "W" and ev[1]["ack"] == "ACK"
          and ev[2]["value"] == 0x12 and ev[2]["ack"] == "NACK", ev)

    # LIN 19200: break 13 bits, sync, PID(0x10)=0x50, data, enhanced checksum
    spb = 10
    def uart_bits(byte):
        return [0] + [(byte >> k) & 1 for k in range(8)] + [1]
    pid, data = 0x50, [1, 2, 3, 4]
    s_ = pid
    for b in data:
        s_ += b
        s_ -= 255 if s_ > 255 else 0
    chk = (~s_) & 0xFF
    line = [1] * 40 + [0] * (13 * spb) + [1] * spb
    for byte in [0x55, pid] + data + [chk]:
        for b in uart_bits(byte):
            line += [b] * spb
        line += [1] * 3
    line += [1] * 40
    t = [i / (19200 * spb) for i in range(len(line))]
    fr = decode.lin(t, line, 19200)
    check("LIN decode", len(fr) == 1 and fr[0]["id"] == 0x10 and fr[0]["pid_ok"]
          and fr[0]["data"] == data and fr[0]["enhanced_ok"], fr)

    # CAN 2.0A at 8 samples/bit, ID 0x123 [11 22 33 44] (encoder = Bosch spec)
    def can_levels(ident, payload):
        raw = [0] + [(ident >> i) & 1 for i in range(10, -1, -1)] + [0, 0, 0]
        raw += [(len(payload) >> i) & 1 for i in range(3, -1, -1)]
        for v in payload:
            raw += [(v >> i) & 1 for i in range(7, -1, -1)]
        crc = decode.can_crc15(raw)
        raw += [(crc >> i) & 1 for i in range(14, -1, -1)]
        out, run, last = [], 0, None
        for b in raw:
            out.append(b)
            run = run + 1 if b == last else 1
            last = b
            if run == 5:
                out.append(1 - b)
                last, run = 1 - b, 1
        return out + [1, 0, 1] + [1] * 7, crc
    lv, crc = can_levels(0x123, [0x11, 0x22, 0x33, 0x44])
    line = [1] * 100 + [b for b in lv for _ in range(8)] + [1] * 100
    t = [i / (125000 * 8) for i in range(len(line))]
    fr = decode.can(t, line, 125000)
    check("CAN decode", len(fr) == 1 and fr[0]["id"] == 0x123 and fr[0]["data"] == [0x11, 0x22, 0x33, 0x44]
          and fr[0]["crc_ok"] and fr[0]["ack"] and fr[0]["form_ok"] and fr[0]["crc"] == crc, fr)
    bad = list(line)
    k = 100 + 8 * 30 + 4                           # flip one data bit -> CRC (or stuff) error
    for j in range(k - 4, k + 4):
        bad[j] = 1 - bad[j]
    fr = decode.can(t, bad, 125000)
    check("CAN corrupted bit detected", fr and not fr[0]["crc_ok"], fr)

    # deglitch: a 1-sample spike inside a long run disappears, real pulses stay
    t = list(range(20))
    check("deglitch", decode.deglitch_bits([x * 5e-9 for x in t], [1] * 8 + [0] + [1] * 5 + [0] * 6, 10e-9)
          == [1] * 14 + [0] * 6)

    # analog thresholding
    check("to_logic hysteresis", decode.to_logic([0.0, 2.4, 2.6, 5.0, 2.6, 2.4, 0.1]) ==
          [0, 0, 0, 1, 1, 1, 0])


def test_blocks():
    check("encode_block", encode_block(b"AB") == b"#12AB")
    check("encode_block 4000", encode_block(b"x" * 4000)[:6] == b"#44000")
    length, rest = parse_block_header(b"#248abc")
    check("parse_block_header", length == 48 and rest == b"abc", (length, rest))

    class T:
        handshake = "DTR"

        def __init__(self, data):
            self.buf = data

        def read_until(self, term=b"\n", timeout=None):
            head, sep, rest = self.buf.partition(term)
            self.buf = rest
            return head + sep

        def read_bytes(self, n, timeout=None):
            out, self.buf = self.buf[:n], self.buf[n:]
            return out

    payload = b"01\n23\n456789"
    t = T(encode_block(payload) + b"\n+0,\"No error\"\n")
    check("read_block byte-exact", read_block(t) == payload)
    check("read_block leaves next reply intact", t.buf == b'+0,"No error"\n', t.buf)
    t = T(encode_block(payload)[:-3])
    t.handshake = "XON"
    try:
        read_block(t)
        check("short block raises", False)
    except ScopeError as exc:
        check("short block raises with XON hint", "XON" in str(exc), exc)


class FakeBus:
    """Stands in for gpib_usb.NiUsbGpib: replies queue up per written command."""

    def __init__(self, replies):
        import gpib_usb
        self.err = gpib_usb.GpibError
        self.replies, self.out, self.sent = replies, b"", []
        self.cleared, self.timeout, self.partial = 0, 1.0, False
        self.busy, self.absent = 0, False  # writes refused / nobody at the address

    def clear(self, _pad):
        if self.absent:
            raise self.err("command 3f2704: no listener", 8)
        self.cleared += 1
        self.out = b""

    def dev_write(self, _pad, data, eoi):
        if self.busy:
            self.busy -= 1
            raise self.err("write: write timeout (0/6 bytes sent)", 14)
        self.sent.append((data, eoi))
        self.out += self.replies.get(data.rstrip(b"\n"), b"")

    def dev_read(self, _pad, n):
        if not self.out:
            raise self.err("read: timeout", 10, b"")
        if self.partial and len(self.out) > 3:  # bus timeout after 3 bytes
            self.partial = False
            data, self.out = self.out[:3], self.out[3:]
            raise self.err("read: timeout", 10, data)
        data, self.out = self.out[:n], self.out[n:]
        return data, not self.out  # END with the last byte


def test_gpib():
    import time

    import gpib_usb
    from scope import GpibTransport, parse_gpib_port

    check("gpib port gpib:7", parse_gpib_port("gpib:7") == (7, None))
    check("gpib port with adapter serial", parse_gpib_port("GPIB:12@0123ABCD") == (12, "0123ABCD"))
    check("gpib port VISA style", parse_gpib_port("GPIB0::7::INSTR") == (7, None)
          and parse_gpib_port("gpib::5") == (5, None))
    check("serial port is not gpib", parse_gpib_port("COM3") is None
          and parse_gpib_port("/dev/ttyUSB0") is None)
    try:
        parse_gpib_port("gpib:31")
        check("gpib address 31 rejected", False)
    except ScopeError:
        check("gpib address 31 rejected", True)

    def make(replies):
        t = GpibTransport.__new__(GpibTransport)  # no adapter: FakeBus instead
        t._GpibError, t.pad, t.port, t.timeout = gpib_usb.GpibError, 7, "gpib:7", 0.2
        t._buf, t._mid, t._g = bytearray(), False, FakeBus(replies)
        return t

    t = make({b"*IDN?": b"AGILENT TECHNOLOGIES,54622D,US00000000,A.02.31\n"})
    s = Scope(t)
    check("gpib query", s.idn().startswith("AGILENT") and t._g.sent == [(b"*IDN?\n", True)],
          t._g.sent)
    payload = bytes(range(256)) * 3 + b"\n\r\n"
    t = make({b"*LRN?": encode_block(payload) + b"\n"})
    s = Scope(t)
    check("gpib binary block byte-exact", s.queryblock("*LRN?") == payload and not t._buf
          and not t._mid)
    t = make({b":X?": b"0123456789\n"})
    t._g.partial = True
    check("gpib partial data on a bus timeout is kept", Scope(t).query(":X?") == "0123456789")
    t = make({})
    t0 = time.monotonic()
    got = t.read_until(b"\n", timeout=0.05)
    check("gpib idle timeout returns what came (nothing)", got == b""
          and time.monotonic() - t0 < 0.5)
    t._buf += b"junk"
    Scope(t).device_clear()
    check("gpib device clear drops the input", not t._buf and t._g.cleared == 1)
    try:
        Scope(MockTransport([])).device_clear()
        check("device clear refused on RS-232", False)
    except ScopeError:
        check("device clear refused on RS-232", True)
    t = make({b"*IDN?": b"AGILENT TECHNOLOGIES,54622D,US00000000,A.02.31\n"})
    t.SYNC_PAUSE, t._g.busy = 0, 2
    t._sync()
    check("gpib open waits for a busy scope", t._g.cleared == 3 and not t._buf
          and t._g.sent == [(b"*IDN?\n", True)], (t._g.cleared, t._g.sent))
    t = make({})
    t._g.absent = True
    t0 = time.monotonic()
    try:
        t._sync()
        ok = False
    except ScopeError as exc:
        ok = "no listener" in str(exc) and time.monotonic() - t0 < 0.5
    check("gpib open fails at once without a listener", ok)
    t = make({})
    t.SYNC_PAUSE, t.SYNC_TMO = 0, 0.3
    try:
        t._sync()
        ok = False
    except ScopeError as exc:
        ok = "not ready" in str(exc)
    check("gpib open gives up on a silent scope", ok)

    # USB-level failures (no adapter code): recover the adapter; retry the
    # operation once - but not after a USB timeout (it would wait again)
    class Recovering:
        recovers = 0

        def recover(self):
            self.recovers += 1
            return True

    def failing(err, calls):
        def op():
            calls.append(1)
            raise err
        return op

    t, calls = make({}), []
    t._g = Recovering()
    try:
        t._io(failing(gpib_usb.GpibError("adapter did not answer (USB timeout)",
                                         usb_timeout=True), calls))
        ok = False
    except ScopeError as exc:
        ok = "USB timeout" in str(exc)
    check("gpib USB timeout: adapter recovered, operation not repeated",
          ok and len(calls) == 1 and t._g.recovers == 1, (len(calls), t._g.recovers))
    t, calls = make({}), []
    t._g = Recovering()
    try:
        t._io(failing(gpib_usb.GpibError("USB error: [Errno 5] I/O error"), calls))
        ok = False
    except ScopeError as exc:          # not UnboundLocalError from the retry
        ok = "USB error" in str(exc)
    check("gpib USB error: recovered, retried once, failure reported",
          ok and len(calls) == 2 and t._g.recovers == 1, (len(calls), t._g.recovers))
    t, calls = make({}), []
    t._g = Recovering()
    try:
        t._io(failing(gpib_usb.GpibError("write: no listener", 5), calls))
    except ScopeError:
        pass
    check("gpib adapter error code: no recovery", len(calls) == 1 and t._g.recovers == 0)

    check("adapter timeout codes", [gpib_usb._timeout_code(x) for x in (0, 0.1, 0.3, 1, 5, 10)]
          == [0xF0, 0xF9, 0xFA, 0xFB, 0xFD, 0xFD])
    raw = bytes.fromhex("37002000aa55ffff0400000004000000000000000000000000000000000000"
                        "003800200af0ffffffe010000004000000")  # real reply: timeout, 16 asked
    check("adapter timeout reply: stale block bytes dropped",
          gpib_usb.NiUsbGpib._parse_read(raw, 16) == (b"", 0x20, 10))
    data = bytes(range(40))
    raw = (b"\x37\x00" + data[:30] + b"\x37\x00" + data[30:] + bytes(20)
           + bytes((0x38, 0x20, 0x20, 0, 0, 0, 0, 0)) + bytes(4) + bytes((4, 0, 0, 0)))
    check("adapter 2-block read reply", gpib_usb.NiUsbGpib._parse_read(raw, 40) == (data, 0x2020, 0))
    raw = (b"\x36" + b"hello\n" + bytes(9)
           + bytes((0x0B, 0x20, 0x20, 0, 0xF6, 0xFF, 0, 0)) + bytes(4) + bytes((4, 0, 0, 0)))
    try:
        gpib_usb.NiUsbGpib._parse_read(raw, 16)
        check("adapter read reply with an unknown status id raises", False)
    except gpib_usb.GpibError:
        check("adapter read reply with an unknown status id raises", True)
    try:
        gpib_usb.NiUsbGpib._parse_read(b"\x36" + bytes(15), 16)
        check("adapter read reply without status raises", False)
    except gpib_usb.GpibError:
        check("adapter read reply without status raises", True)


class SimDev:
    """A GPIB instrument for the bus simulator: a few SCPI-ish queries."""

    def __init__(self, pad):
        self.pad, self.inbuf, self.out, self.chunks = pad, b"", bytearray(), []
        self.stb, self.srq, self.triggers, self.clears, self.gtl, self.lockout = 0, False, 0, 0, 0, False

    def receive(self, data, eoi):
        self.chunks.append((data, eoi))
        self.inbuf += data
        if eoi or self.inbuf.endswith(b"\n"):
            msg, self.inbuf = self.inbuf.strip(), b""
            self.out += {b"*IDN?": b"SIM,GPIB,1,1.0\n", b"LIST?": b"1,2,3\n",
                         b"*TST?": b"0\n", b"BIG?": bytes(range(256)) * 300 + b"\n"}.get(msg, b"")
            if msg == b"SRQ":
                self.srq = True


class SimBus:
    """Stands in for gpib_usb.NiUsbGpib: addressing, data, SRQ, NDAC."""

    def __init__(self, devices):
        self.devs = {d.pad: d for d in devices}
        self.pad, self.timeout, self.ibsta, self.t1_ns = 0, 1.0, 0x20, 500
        self.atn, self.listeners, self.talker, self.board_listen, self.ren = False, set(), None, False, True
        self.commands = []

    def _sta(self):
        self.ibsta = 0x20 | (0x10 if self.atn else 0) | (0x1000 if self.lines()["SRQ"] else 0)
        return self.ibsta

    def take_control(self):
        self.atn = True
        return self._sta()

    def standby(self):
        self.atn = False
        if self.talker == self.pad:  # like the HS adapter: GTS ends board TACS
            self.talker = None
        return self._sta()

    def interface_clear(self):
        self.listeners, self.talker, self.board_listen = set(), None, False

    def remote_enable(self, on):
        self.ren = bool(on)

    def command(self, data):
        from gpib_usb import GpibError
        if not self.devs:
            raise GpibError("no devices", 5)
        assert self.atn, "command without ATN"
        for c in data:
            self.commands.append(c)
            targets = [self.devs[a] for a in self.listeners if a in self.devs]
            if c == 0x3F:
                self.listeners, self.board_listen = set(), False
            elif c == 0x5F:
                self.talker = None
            elif 0x20 <= c <= 0x3E:
                if c & 0x1F == self.pad:
                    self.board_listen = True
                else:
                    self.listeners.add(c & 0x1F)
            elif 0x40 <= c <= 0x5E:
                self.talker = c & 0x1F
            elif c == 0x04:
                for d in targets:
                    d.clears, d.out = d.clears + 1, bytearray()
            elif c == 0x14:
                for d in self.devs.values():
                    d.clears, d.out = d.clears + 1, bytearray()
            elif c == 0x08:
                for d in targets:
                    d.triggers += 1
            elif c == 0x01:
                for d in targets:
                    d.gtl += 1
            elif c == 0x11:
                for d in self.devs.values():
                    d.lockout = True
        self._sta()

    def write(self, data, eoi=True):
        from gpib_usb import GpibError
        if self.talker != self.pad:
            raise GpibError("addressing", 3)
        self.atn = False  # the adapter's write releases ATN itself
        targets = [self.devs[a] for a in self.listeners if a in self.devs]
        if not targets:
            raise GpibError("no listener", 8)
        for d in targets:
            d.receive(bytes(data), eoi)
        return len(data)

    def read(self, length=0xFFFF, eos=None, eos_8bit=True):
        from gpib_usb import GpibError
        if self.atn or not self.board_listen:
            raise GpibError("addressing", 3)
        d = self.devs.get(self.talker)
        if d is None or not d.out:
            raise GpibError("timeout", 10, b"")
        n = min(length, len(d.out))
        if eos is not None:
            i = d.out.find(bytes((eos,)))
            if 0 <= i < n:
                n = i + 1
        data = bytes(d.out[:n])
        del d.out[:n]
        return data, not d.out or (eos is not None and data[-1] == eos)

    def lines(self):
        listening = any(a in self.devs for a in self.listeners)
        return {"SRQ": any(d.srq for d in self.devs.values()), "REN": self.ren,
                "ATN": self.atn, "NDAC": not self.atn and listening, "NRFD": False,
                "DAV": False, "EOI": False, "IFC": False}

    def status(self):
        return self._sta()

    def set_pad(self, pad):
        self.pad = pad

    def set_t1(self, ns):
        self.t1_ns = ns
        return ns

    def listener(self, pad):
        self.take_control()
        self.command(bytes((0x3F, 0x20 | pad, 0x40 | self.pad)))
        self.standby()
        present = self.lines()["NDAC"]
        self.take_control()
        self.command(bytes((0x3F, 0x5F)))
        return present

    def serial_poll(self, pad):
        from gpib_usb import GpibError
        self.take_control()
        d = self.devs.get(pad)
        if d is None:
            raise GpibError("timeout", 10, b"")
        stb = d.stb | (0x40 if d.srq else 0)
        d.srq = False
        return stb

    def close(self):
        pass


def test_gpib488():
    import importlib

    import gpib488 as ni

    dev = SimDev(7)
    bus = SimBus([dev])

    def factory(index, _pad, _tmo):
        if index:
            raise ni._Fail(ni.ENEB)
        return bus

    ni._boards.clear()
    ni._devices.clear()
    ni._adapter_factory = factory
    try:
        ud = ni.ibdev(0, 7, 0, ni.T1s, 1, 0)
        check("ibdev", ud >= 32 and not ni.ibsta & ni.ERR, (ud, ni.ibsta, ni.iberr))
        sta = ni.ibwrt(ud, b"*IDN?\n")
        check("ibwrt: CMPL, ibcnt, EOI on the last byte",
              sta & ni.CMPL and not sta & ni.ERR and ni.ibcnt == 6 and dev.chunks[-1][1])
        data = ni.ibrd(ud, 100)
        check("ibrd: data, END, ibcnt", data == b"SIM,GPIB,1,1.0\n" and ni.ibsta & ni.END
              and ni.ibcnt == len(data), (data, hex(ni.ibsta)))
        ni.ibwrt(ud, "LIST?\n")
        ni.ibconfig(ud, ni.IbcEOSchar, ord(","))
        check("ibconfig leaves the previous value in iberr", ni.iberr == 0)
        ni.ibconfig(ud, ni.IbcEOSrd, 1)
        first = ni.ibrd(ud, 100)
        ni.ibconfig(ud, ni.IbcEOSrd, 0)
        rest = ni.ibrd(ud, 100)
        check("EOS read stops at the EOS byte with END", first == b"1," and rest == b"2,3\n",
              (first, rest))
        ni.ibeos(ud, ni.XEOS | ni.BIN | 0x0A)
        ni.ibeot(ud, 0)
        ni.ibwrt(ud, b"A\nB")
        check("XEOS: EOI with the EOS byte, EOT off at the end",
              dev.chunks[-2:] == [(b"A\n", True), (b"B", False)], dev.chunks[-2:])
        ni.ibeos(ud, 0)
        ni.ibeot(ud, 1)
        dev.inbuf = b""
        data = ni.ibrd(ud, 10)
        check("read with nothing to send: ERR|TIMO, EABO", data == b""
              and ni.ibsta & ni.ERR and ni.ibsta & ni.TIMO and ni.iberr == ni.EABO,
              (hex(ni.ibsta), ni.iberr))
        ud9 = ni.ibdev(0, 9)
        ni.ibwrt(ud9, "x")
        check("write to an empty address: ENOL", ni.ibsta & ni.ERR and ni.iberr == ni.ENOL)
        ni.ibwrt(ud, "BIG?\n")
        big = ni.ibrd(ud, 100000)
        check("read across the 64 kB request size", len(big) == 76801 and ni.ibsta & ni.END,
              len(big))
        ni.ibclr(ud)
        ni.ibtrg(ud)
        ni.ibloc(ud)
        ni.SendLLO(0)
        check("ibclr / ibtrg / ibloc / SendLLO", (dev.clears, dev.triggers, dev.gtl, dev.lockout)
              == (1, 1, 1, True), (dev.clears, dev.triggers, dev.gtl, dev.lockout))
        ni.ibwrt(ud, "SRQ\n")
        srq_before = ni.TestSRQ(0)
        sta = ni.ibwait(ud, ni.RQS | ni.TIMO)
        stb = ni.ibrsp(ud)
        check("SRQ: TestSRQ, ibwait(RQS), ibrsp gives the polled byte",
              srq_before and sta & ni.RQS and stb & 0x40 and not ni.TestSRQ(0), (hex(sta), stb))
        ni.ibtmo(0, ni.T10ms)
        sta = ni.ibwait(0, ni.SRQI | ni.TIMO)
        check("board ibwait(SRQI) times out without SRQ", sta & ni.TIMO and not sta & ni.SRQI)
        check("FindLstn / ibln", ni.FindLstn(0, range(1, 31)) == [7] and ni.ibcnt == 1
              and ni.ibln(0, 7) and not ni.ibln(0, 9))
        check("AllSpoll / ReadStatusByte", ni.AllSpoll(0, [7]) == [0]
              and ni.ReadStatusByte(0, 7) == 0)
        ni.Send(0, 7, b"*IDN?", ni.NLend)
        check("Send / Receive", ni.Receive(0, 7, 100, ni.STOPend) == b"SIM,GPIB,1,1.0\n")
        check("TestSys", ni.TestSys(0, [7]) == [0] and ni.ibcnt == 0)
        ni.ibconfig(ud, ni.IbcTMO, ni.T3s)
        check("ibask / previous value", ni.iberr == ni.T1s and ni.ibask(ud, ni.IbaTMO) == ni.T3s)
        check("iblines: REN asserted", ni.iblines(0) & ni.BusREN)
        sta = ni.ibppc(ud, 0)
        check("parallel poll: ECAP", sta & ni.ERR and ni.iberr == ni.ECAP)
        check("secondary address: ECAP", ni.ibdev(0, 7, 0x61) == -1 and ni.iberr == ni.ECAP)
        check("missing board: ENEB", ni.ibdev(1, 7) == -1 and ni.iberr == ni.ENEB)

        compat = os.path.join(os.path.dirname(os.path.abspath(__file__)), "compat")
        sys.path.insert(0, compat)
        try:
            gpib = importlib.import_module("gpib")
            Gpib = importlib.import_module("Gpib").Gpib
            inst = Gpib(0, 7, timeout=ni.T1s)
            inst.write(b"*IDN?\n")
            ok = inst.read(100).startswith(b"SIM") and gpib.ask(0, ni.IbaPAD) == 0
            ok = ok and gpib.listener(0, 7) and not gpib.listener(0, 9)
            try:
                inst.read(10)
                ok = False
            except gpib.GpibError as exc:
                ok = ok and exc.code == ni.EABO and gpib.ibsta() & ni.TIMO
            inst.close()
            check("compat gpib / Gpib (linux-gpib API, as pyvisa-py uses it)", ok)
        finally:
            sys.path.remove(compat)
    finally:
        ni._adapter_factory = None
        ni._boards.clear()
        ni._devices.clear()


def test_decode():
    pre = {"format": 0, "xincrement": 1e-3, "xorigin": 0.0, "xreference": 0,
           "yincrement": 0.01, "yorigin": 1.0, "yreference": 128}
    t, v = decode_waveform(pre, bytes([128, 228, 0, 28]))
    check("BYTE decode", v[0] == 1.0 and abs(v[1] - 2.0) < 1e-9 and v[2] is None
          and abs(v[3] - 0.0) < 1e-9, v)


def test_analyze():
    fs, n = 5000.0, 1000
    t = [i / fs - 0.1 for i in range(n)]
    # mains-like: 50 Hz 100 mV + 5th harmonic 8 mV + 10 mV DC
    x = [0.01 + 0.1 * math.cos(2 * math.pi * 50 * ti) + 0.008 * math.cos(2 * math.pi * 250 * ti)
         for ti in t]
    r = analyze.analyze_channel(t, x, kmax=10, tones=(50.0, 1200.0))
    f = r["fundamental"]["freq"]
    h = r["harmonics"]["list"]
    check("sine f0", abs(f - 50) < 0.01, f)
    check("sine H1 amp", abs(h[1]["amp"] - 0.1) < 1e-3, h[1])
    check("sine H5 amp", abs(h[5]["amp"] - 0.008) < 1e-4, h[5])
    check("sine THD", abs(r["harmonics"]["thd"] - 0.08) < 2e-3, r["harmonics"]["thd"])
    check("sine DC", abs(h[0]["amp"] - 0.01) < 1e-4, h[0])
    check("FFT peak at 50 Hz", abs(r["spectrum"][0]["freq"] - 50) < 1.0, r["spectrum"][:2])
    check("FFT no window sidelobes", all(abs(p["freq"] - 50) > 20 or p is r["spectrum"][0]
                                         for p in r["spectrum"]), r["spectrum"])
    check("tone 1200 Hz absent", r["tones"][1]["amp"] < 1e-4, r["tones"])

    # 1 kHz square 0..5 V, 50 % duty, sampled at 200 kHz
    fs = 200e3
    t = [i / fs for i in range(1000)]
    x = [5.0 if (ti * 1000.0) % 1.0 < 0.5 else 0.0 for ti in t]
    r = analyze.analyze_channel(t, x, kmax=9)
    lv = r["levels"]
    h = r["harmonics"]["list"]
    check("square levels", abs(lv["top"] - 5) < 1e-6 and abs(lv["base"]) < 1e-6, lv)
    check("square duty", abs(lv["duty_pct"] - 50) < 1.0, lv)
    check("square H3 = H1/3", abs(h[3]["amp"] / h[1]["amp"] - 1 / 3) < 0.01, (h[1], h[3]))
    check("square even harmonics ~0", h[2]["amp"] < 0.02 * h[1]["amp"], h[2])


def test_pmem():
    """pmem.py: native TIFF builder, decoder and the band splitter."""
    import pmem

    # a blank frame is the smallest native TIFF
    blank = pmem.frame_from_fn(lambda x, y: False)
    check("pmem frame size", len(blank) == 32768, len(blank))
    tif = pmem.native_tiff(1024, 256, blank)
    check("pmem blank TIFF is 686 B", len(tif) == 686, len(tif))
    check("pmem TIFF header", tif[:4] == b"MM\x00\x2a", tif[:4])
    w, h, raw = pmem.decode_native(tif)
    check("pmem round trip", (w, h) == (1024, 256) and raw == blank, (w, h))

    # pixel data survives the encoder
    pic = pmem.frame_from_fn(lambda x, y: (x // 7 + y // 5) % 3 == 0)
    _, _, back = pmem.decode_native(pmem.native_tiff(1024, 256, pic))
    check("pmem pixels survive", back == pic)

    # a picture that needs splitting
    wave = pmem.frame_from_fn(
        lambda x, y: abs(y / 255.0 - (0.5 + 0.35 * math.sin(2 * math.pi * 2 * x / 1024))) < 0.004)
    whole = len(pmem.native_tiff(1024, 256, wave))
    check("pmem wave needs splitting", whole > pmem.MAX_TIFF, whole)
    bands = pmem.split_bands(wave)
    check("pmem three bands", len(bands) == 3, len(bands))
    check("pmem every band fits one transfer",
          all(len(t) <= pmem.MAX_TIFF for _r, t in bands),
          [len(t) for _r, t in bands])
    merged = bytearray(pmem.FRAME_BYTES)
    for _rows, t in bands:
        _, _, part = pmem.decode_native(t)
        merged = bytes(a | b for a, b in zip(merged, part))
    check("pmem union of the bands is the picture", merged == wave)

    # a picture that fits one transfer stays in ONE memory (one overlay on
    # the screen is drawn exactly, several can come out partly drawn)
    small = pmem.frame_from_fn(lambda x, y: 100 <= x < 200 and 50 <= y < 90)
    one = pmem.split_bands(small)
    check("pmem small picture stays in one memory", len(one) == 1, len(one))
    check("pmem one memory fits one transfer",
          len(one[0][1]) <= pmem.MAX_TIFF, len(one[0][1]))
    _, _, part = pmem.decode_native(one[0][1])
    check("pmem one memory is the picture", part == small)

    # a picture too big even for three memories is refused, not silently cut
    import random
    rnd = random.Random(5)
    noise = pmem.frame_from_fn(lambda x, y: rnd.random() < 0.5)
    try:
        pmem.split_bands(noise)
        check("pmem refuses a picture that is too big", False)
    except ValueError as exc:
        check("pmem refuses a picture that is too big", "chunks" in str(exc), exc)

    check("pmem band capacity", pmem.band_capacity() == 4718, pmem.band_capacity())

    # every encoded row must fit the scope's row decoder (129 B); a longer
    # row is stored but never drawn (+107 "Invalid trace file")
    worst = 0
    rows_ok = True
    for row in (bytes(128), b"\xff" * 128, bytes(128),
                bytes(range(128)), bytes([0x55, 0xAA] * 64),
                bytes(rnd.randrange(256) for _ in range(128)),
                bytes(rnd.choice([0, 0, 255, 255]) for _ in range(128))):
        enc = pmem.packbits_row(row)
        worst = max(worst, len(enc))
        dec = bytearray()
        i = 0
        while i < len(enc):
            tok = enc[i]
            i += 1
            if tok <= 127:
                dec += enc[i:i + tok + 1]
                i += tok + 1
            else:
                dec += bytes([enc[i]]) * (257 - tok)
                i += 1
        rows_ok = rows_ok and bytes(dec) == row
    check("pmem encoded rows fit the scope (<= 129 B)",
          worst <= pmem.MAX_ROW_BYTES, worst)
    check("pmem encoded rows decode back", rows_ok)
    # the case the scope refused: 22 literal bytes, a repeat, then 104
    nasty = bytes([0x55] * 22 + [0xFF] * 2
                   + [(x * 7 + 1) % 251 for x in range(104)])
    check("pmem the +107 row now fits",
          len(pmem.packbits_row(nasty)) <= pmem.MAX_ROW_BYTES,
          len(pmem.packbits_row(nasty)))

    # the accumulation route: chunks of a dense picture, each one transfer
    chunks = pmem.chunk_rows(noise)
    check("pmem chunks cover every row",
          sorted(r for c in chunks for r in c) == list(range(256)),
          len(chunks))
    check("pmem every chunk fits one transfer",
          all(len(pmem.band_tiff(noise, c)) <= pmem.MAX_TIFF for c in chunks),
          [len(pmem.band_tiff(noise, c)) for c in chunks][:5])


def test_rs232():
    """RS-232 0xFF rule: the scope inserts a 0x00 after 2000 block bytes
    without a 0xFF, so blocks are re-encoded (pmem) or refused (transport)."""
    import pmem
    check("max_run", pmem.max_run(b"\x01\x02\xff\x03") == 2
          and pmem.max_run(b"\xff") == 0 and pmem.max_run(b"abc") == 3)
    check("block_run counts the block only",
          block_run(b":DISP:DATA " + encode_block(b"\x01" * 5 + b"\xff\x02")) == 5
          and block_run(b":SYSTem:DSP \"no block\"") == 0)
    pat = bytes([0x55, 0xAA] * 64)                  # no two equal neighbours
    check("FF row: a blank row carries 0xFF as 'FF 00 83 00'",
          pmem.packbits_row_ff(bytes(128)) == b"\xff\x00\x83\x00")
    check("FF row: none without two equal neighbours",
          pmem.packbits_row_ff(pat) is None)
    mid = bytearray(range(1, 129))
    mid[61] = mid[60]
    end = bytearray(range(1, 129))
    end[127] = end[126]
    v = pmem.packbits_row_ff(bytes(end))
    check("FF row: none when the pair would push the row over 129 B",
          pmem.packbits_row_ff(bytes(mid)) is None)
    check("FF row: a pair at the row end fits (129 B)",
          v is not None and len(v) <= pmem.MAX_ROW_BYTES and 0xFF in v
          and pmem.decode_native(pmem.tiff_with_strip(
              1024, 1, v))[2] == bytes(end), v and len(v))
    sparse = pmem.frame_from_fn(
        lambda x, y: y < 120 and 200 <= x < 800 and (x * 7 + y * 13) % 5 == 0)
    big = pmem.native_tiff(1024, 256, sparse)
    safe = pmem.rs232_tiff(big)
    check("rs232_tiff: a long stretch is re-encoded, same pixels",
          pmem.max_run(big) >= 2000 and pmem.max_run(safe) <= pmem.RS232_MAX_RUN
          and pmem.decode_native(safe)[2] == sparse
          and len(safe) - len(big) < 64,
          f"{len(big)} -> {len(safe)} B, stretch {pmem.max_run(big)} -> "
          f"{pmem.max_run(safe)}")
    small = pmem.native_tiff(1024, 256, pmem.frame_from_fn(lambda x, y: y == 9))
    check("rs232_tiff: a safe file is returned unchanged",
          pmem.rs232_tiff(small) is small)
    noise = b"".join(pat if y < 20 else bytes(128) for y in range(256))
    try:
        pmem.rs232_tiff(pmem.native_tiff(1024, 256, noise))
        refused = False
    except ValueError as exc:
        refused = "0xFF" in str(exc)
    check("rs232_tiff: noise rows that cannot carry 0xFF are refused", refused)

    class FakeSer:
        def __init__(self):
            self.sent = []

        def write(self, data):
            self.sent.append(data)
            return len(data)

        def flush(self):
            pass

    st = object.__new__(SerialTransport)
    st._ser = FakeSer()
    st.write(b":DISP:DATA " + encode_block(b"\x01" * 1999 + b"\xff" + b"\x02" * 1999))
    try:
        st.write(b":DISP:DATA " + encode_block(b"\x01" * 2000))
        refused = False
    except ScopeError as exc:
        refused = "0xFF" in str(exc)
    check("SerialTransport refuses a block with 2000 B without 0xFF (sends nothing)",
          refused and len(st._ser.sent) == 1, len(st._ser.sent))


def test_trace_restore():
    """A trace bigger than one GPIB transfer is restored in chunks + ':MERGe';
    over RS-232 it goes directly, re-encoded so that it carries a 0xFF byte
    every 1800 B - unless its rows cannot carry one (noise): chunks again."""
    from unittest import mock
    # the chunk route paces its :VIEW commands with real sleeps (~1 s per
    # chunk) - pointless against a mock, so they are skipped here
    with mock.patch("time.sleep"):
        _test_trace_restore()


def _test_trace_restore():
    import pmem
    import random
    rnd = random.Random(5)
    raw = pmem.frame_from_fn(lambda x, y: rnd.random() < 0.5)
    tiff = pmem.native_tiff(pmem.PMEM_W, pmem.PMEM_H, raw)
    chunks = pmem.chunk_rows(raw)
    if len(tiff) <= pmem.MAX_TIFF:                       # pragma: no cover
        check("trace-accumulate test image is big enough", False, len(tiff))
        return
    # a scope that stores what it is given and reads it back exactly
    script = [
        (b"^:STATus? CHANnel1", b"1\n"),
        (b"^:STATus? CHANnel2", b"0\n"),
        (b"^:STATus? POD1", b"0\n"),
        (b"^:STATus? POD2", b"0\n"),
        (b":DISPlay:DATA?", encode_block(tiff)),
        (b"^:SYSTem:ERRor?", b'+0,"No error"\n'),
        (b"^*OPC?", b"1\n"),
    ]
    # pixel memories of a GPIB scope: :DISP:DATA stores into the current
    # source; reading the target gives the restored picture (the merges are
    # not emulated), any other memory gives what was stored there
    small0 = pmem.native_tiff(pmem.PMEM_W, pmem.PMEM_H, pmem.frame_from_fn(
        lambda x, y: y == 30 and x < 600))
    big_other = pmem.native_tiff(pmem.PMEM_W, pmem.PMEM_H, pmem.frame_from_fn(
        lambda x, y: y < 40 and (x * 7 + y * 13) % 5 == 0))

    def gpib_scope(mem, target=2, rs232=False, target_tiff=None):
        state = {"src": 0}

        def source(req):
            state["src"] = int(req[len(b":DISPlay:SOURce PMEMory"):][:1])
            return b""

        def store(req):
            blk = req[len(b":DISP:DATA "):]
            d = blk[1] - 0x30
            size = int(blk[2:2 + d])
            mem[state["src"]] = bytes(blk[2 + d:2 + d + size])
            return b""

        def fetch(req):
            n = state["src"]
            if n == target and isinstance(target_tiff, list):
                # successive read-backs of the target (the last one repeats)
                data = target_tiff.pop(0) if len(target_tiff) > 1 else target_tiff[0]
            else:
                data = (target_tiff or tiff) if n == target else mem.get(n)
            return encode_block(data) if data is not None else b""

        t = MockTransport([
            (lambda r: r.startswith(b":DISPlay:SOURce PMEMory"), source),
            (lambda r: r.startswith(b":DISP:DATA "), store),
            (lambda r: r.startswith(b":DISPlay:DATA?"), fetch),
        ] + script)
        if rs232:
            t.BLOCK_RUN_LIMIT = 2000    # behave like SerialTransport
        else:
            t.MAX_WRITE = 2048          # behave like GpibTransport
        return t

    mem = {0: small0, 1: big_other, 2: None}
    try:
        t = gpib_scope(mem)
        scope = Scope(t)
        scope.write_trace(2, tiff)
        ok = True
    except ScopeError as exc:
        ok, t = False, None
        print("    ", exc)
    check("trace restore in chunks + ':MERGe' succeeds (GPIB)", ok)
    if not ok:
        return
    check("the borrowed scratch memory is put back verbatim",
          mem[0] == small0 and mem[1] == big_other,
          (len(mem[0] or b""), len(small0)))
    merges = [w for w in t.written if w.startswith(b":MERGe PMEMory2")]
    check("trace restore merges one chunk at a time",
          len(merges) == len(chunks), f"{len(merges)} merges / {len(chunks)} chunks")
    # +1 for the NL the real transports append to every message
    biggest = max(len(w) + 1 for w in t.written)
    check("every restore message fits the 2048-byte input buffer",
          biggest <= 2048, f"{biggest} B")
    data_msgs = [w for w in t.written if w.startswith(b":DISP:DATA ")]
    blank = b":DISP:DATA " + encode_block(
        pmem.native_tiff(pmem.PMEM_W, pmem.PMEM_H, bytes(pmem.FRAME_BYTES)))
    check("trace restore starts from a blank memory",
          data_msgs[0] == blank and data_msgs[1] == blank,
          [len(m) for m in data_msgs[:3]])
    # blank target + blank scratch, one write per chunk, scratch put back
    check("trace restore writes the chunks into the scratch memory",
          len(data_msgs) == len(chunks) + 3
          and all(len(m) > len(blank) for m in data_msgs[2:-1])
          and data_msgs[-1] == b":DISP:DATA " + encode_block(small0),
          f"{len(data_msgs)} writes")
    check("only the target memory is shown at the end",
          [w for w in t.written if w in (b":VIEW PMEMory2", b":VIEW PMEMory0",
                                         b":VIEW PMEMory1")][-1]
          == b":VIEW PMEMory2")
    # both other memories hold traces too big to put back: refuse up front
    mem = {0: big_other, 1: big_other, 2: None}
    t5 = gpib_scope(mem)
    try:
        Scope(t5).write_trace(2, tiff)
        refused = False
    except ScopeError as exc:
        refused = "scratch" in str(exc)
    check("restore refused when no memory can be put back (nothing written)",
          refused and not [w for w in t5.written
                           if w.startswith((b":DISP:DATA ", b":MERGe"))])
    # ... unless the caller names the memory to sacrifice
    t6 = gpib_scope(mem)
    Scope(t6).write_trace(2, tiff, scratch=1)
    check("an explicit scratch memory is used",
          len([w for w in t6.written if w.startswith(b":MERGe PMEMory2")]) == len(chunks)
          and b":VIEW PMEMory1" in t6.written and mem[0] == big_other)
    check("the shown channels are blanked and put back",
          b":BLANK CHANnel1" in t.written and b":VIEW CHANnel1" in t.written)
    # and a trace that fits one transfer still goes the direct route
    small = pmem.native_tiff(pmem.PMEM_W, pmem.PMEM_H,
                             pmem.frame_from_fn(
                                 lambda x, y: 100 <= y < 110 and (x // 4) % 2 == 0))
    t2 = MockTransport(script + [(b":DISPlay:DATA?", encode_block(small))])
    t2.MAX_WRITE = 2048
    Scope(t2).write_trace(1, small)
    check("a trace that fits one transfer is written directly",
          not [w for w in t2.written if w.startswith(b":MERGe")],
          f"{len(small)} B TIFF")
    # RS-232 (no MAX_WRITE, BLOCK_RUN_LIMIT): a big trace whose rows can
    # carry 0xFF goes in ONE message, re-encoded, no chunks
    sparse = pmem.frame_from_fn(
        lambda x, y: y < 120 and 200 <= x < 800 and (x * 7 + y * 13) % 5 == 0)
    sparse_tiff = pmem.native_tiff(pmem.PMEM_W, pmem.PMEM_H, sparse)

    def payloads(tr):
        return [w[len(b":DISP:DATA "):] for w in tr.written
                if w.startswith(b":DISP:DATA ")]

    def body(blk):
        d = blk[1] - 0x30
        return blk[2 + d:]

    t3 = MockTransport(script)
    t3.BLOCK_RUN_LIMIT = 2000
    Scope(t3).write_trace(2, sparse_tiff)
    p3 = payloads(t3)
    check("RS-232: a big trace is written directly, re-encoded with 0xFF bytes",
          len(p3) == 1 and pmem.max_run(sparse_tiff) >= 2000
          and pmem.max_run(body(p3[0])) <= pmem.RS232_MAX_RUN
          and pmem.decode_native(body(p3[0]))[2] == sparse
          and not [w for w in t3.written
                   if w.startswith((b":MERGe", b":BLANK", b":CDISplay"))],
          f"{len(p3)} data messages, {len(sparse_tiff)} B")
    # ... a dither trace (AA 55 ..: no 0xFF, no two equal neighbours) cannot
    # carry them: chunk route, every block safe.  (Random noise is fine - it
    # holds 0xFF bytes of its own.)
    dither = pmem.frame_from_fn(
        lambda x, y: y < 40 and ((x // 8) % 2 == 0) == (x % 2 == 0))
    dither_tiff = pmem.native_tiff(pmem.PMEM_W, pmem.PMEM_H, dither)
    check("random noise needs no re-encoding for RS-232",
          pmem.rs232_tiff(tiff) is tiff, pmem.max_run(tiff))
    mem = {0: small0, 1: big_other, 2: None}
    t7 = gpib_scope(mem, rs232=True, target_tiff=dither_tiff)
    Scope(t7).write_trace(2, dither_tiff)
    p7 = payloads(t7)
    check("RS-232: a dither trace goes the chunk route, every block < 2000 B "
          "without 0xFF",
          len([w for w in t7.written if w.startswith(b":MERGe PMEMory2")])
          == len(pmem.chunk_rows(dither)) > 1
          and max(pmem.max_run(body(p)) for p in p7) <= pmem.RS232_MAX_RUN
          and mem[0] == small0 and mem[1] == big_other,
          f"{len(p7)} writes, longest stretch "
          f"{max(pmem.max_run(body(p)) for p in p7)}")
    # ... and a big picture goes whole into PMEM0 (no bands, no chunks)
    t4 = MockTransport(script)
    t4.BLOCK_RUN_LIMIT = 2000
    used = Scope(t4).write_picture(sparse, verify=False)
    p4 = payloads(t4)
    check("RS-232: a big picture goes whole into PMEM0",
          used == [0] and len(p4) == 1
          and pmem.decode_native(body(p4[0]))[2] == sparse
          and not [w for w in t4.written if w.startswith(b":MERGe")],
          f"used {used}, {len(p4)} data messages")
    # ... while a dither picture is merged from chunks
    t8 = MockTransport(script)
    t8.BLOCK_RUN_LIMIT = 2000
    used = Scope(t8).write_picture(dither, verify=False)
    p8 = payloads(t8)
    check("RS-232: a dither picture is merged from chunks into PMEM0",
          used == [0]
          and len([w for w in t8.written if w.startswith(b":MERGe PMEMory0")])
          == len(pmem.chunk_rows(dither)) > 1
          and max(pmem.max_run(body(p)) for p in p8) <= pmem.RS232_MAX_RUN,
          f"used {used}, {len(p8)} data messages")
    # attempts (dead until 2026-12-07): a read-back with bands missing re-runs
    # the whole chunk restore, and the scratch memory is still put back
    partial = pmem.native_tiff(pmem.PMEM_W, pmem.PMEM_H, pmem.frame_from_fn(
        lambda x, y: y < 64 and raw[y * pmem.PMEM_W // 8 + x // 8] & (0x80 >> (x % 8))))
    mem = {0: small0, 1: big_other, 2: None}
    t9 = gpib_scope(mem, target_tiff=[partial, tiff])
    try:
        Scope(t9).write_trace(2, tiff, attempts=3)
        ok9 = True
    except ScopeError as exc:
        ok9 = False
        print("    ", exc)
    merges9 = [w for w in t9.written if w.startswith(b":MERGe PMEMory2")]
    check("an incomplete read-back re-runs the chunk restore once",
          ok9 and len(merges9) == 2 * len(chunks) and mem[0] == small0,
          f"{len(merges9)} merges / {len(chunks)} chunks")
    t10 = gpib_scope({0: small0, 1: big_other, 2: None}, target_tiff=[partial])
    try:
        Scope(t10).write_trace(2, tiff, attempts=2)
        msg = ""
    except ScopeError as exc:
        msg = str(exc)
    merges10 = [w for w in t10.written if w.startswith(b":MERGe PMEMory2")]
    check("a read-back that stays incomplete fails after the given attempts",
          "after 2 attempts" in msg and len(merges10) == 2 * len(chunks),
          msg or "no error")


def test_restore_pace():
    """RESTORE_PACE: a pause after each burst command on RS-232, none on GPIB.

    The default is 0 (off): re-measured 2026-12-08, the input-buffer overflow
    the pause was added for (2026-12-07: 3 of 8 unpaced restores posted
    -113/-103) did not come back in 36 unpaced bursts, and the pause cost
    ~0.43 s per RS-232 state restore.  Setting it non-zero brings the pause
    back - that is what the check below verifies, on both links.
    """
    from unittest import mock
    from scope import SerialTransport

    class SerialMock(MockTransport, SerialTransport):
        """A MockTransport that isinstance() takes for the serial link."""

    script = [(b"^*OPC?", b"1\n"), (b"^:SYSTem:ERRor?", b'+0,"No error"\n')]
    state = {"running": True, "settings": {
        ":TIMebase:SCALe?": ":TIMebase:SCALe 1E-03",
        ":CHANnel1:SCALe?": ":CHANnel1:SCALe 1.0"}}
    check("RESTORE_PACE is off by default (2026-12-08 re-measurement)",
          Scope.RESTORE_PACE == 0.0, f"{Scope.RESTORE_PACE}")
    default = Scope.RESTORE_PACE
    for pace, want in ((0.0, 0), (0.01, 4)):
        Scope.RESTORE_PACE = pace
        try:
            for name, tr, w in (("RS-232", SerialMock(list(script)), want),
                                ("GPIB", MockTransport(list(script), handshake="GPIB"), 0)):
                scope = Scope(tr)
                with mock.patch("time.sleep") as slept:
                    errs = scope.restore_state(state)
                paced = [c for c in slept.call_args_list if c.args == (pace,)]
                check(f"restore_state paces each command on {name} ({pace} s: {w} pauses)",
                      not errs and len(paced) == w,
                      f"{len(paced)} pauses, errors {errs}")
        finally:
            Scope.RESTORE_PACE = default


def test_record_kinds():
    """2026-12-06 docs-gap round: on_armed, AVER -> WORD, PEAK pairs, thresholds."""
    # on_armed: running (filling pre-trigger), armed, triggered -> called once
    # (sends :STOP, reads :AER? clear, :TER? clear, then :OPER?;:AER? until
    # armed, then :OPER?;:TER?).  The :TER? read right after the arming poll
    # says +1 here - the scope does that with nothing triggered, so it must
    # not stop on_armed
    calls = []
    t = MockTransport([(b":OPER?", SeqReply(b"+8\n", b"+8\n", b"+8\n", b"+0\n")),
                       (b":TER?", SeqReply(b"+0\n", b"+1\n", b"+0\n")),
                       (b":AER?", SeqReply(b"+0\n", b"+0\n", b"+1\n"))])
    Scope(t).acquire_single(timeout=5, poll=0.01, on_armed=calls.append)
    w = [x.strip() for x in t.written]
    check("acquire_single on_armed called once when armed (a false :TER? +1 ignored)", len(calls) == 1
          and b":OPER?;:AER?" in t.written and b":OPER?;:TER?;:AER?" not in t.written, (calls, t.written))
    check("on_armed: STOP and the :AER? clear come before :SINGle (no stale armed)",
          b":STOP" in w and b":SINGle" in w and w.index(b":STOP") < w.index(b":AER?") < w.index(b":SINGle"), w)
    # armed, but the acquisition has already ended at that poll (triggered at
    # once: the condition was already there) -> not called
    calls = []
    t = MockTransport([(b":OPER?", b"+0\n"), (b":TER?", SeqReply(b"+0\n", b"+1\n")),
                       (b":AER?", SeqReply(b"+0\n", b"+1\n"))])
    Scope(t).acquire_single(timeout=5, poll=0.01, on_armed=calls.append)
    check("on_armed not called when the acquisition ended on arming", calls == [], calls)
    # ended without ever reporting armed -> not called, still returns
    calls = []
    t = MockTransport([(b":OPER?", SeqReply(b"+8\n", b"+0\n")), (b":TER?", b"+0\n"), (b":AER?", b"+0\n")])
    Scope(t).acquire_single(timeout=5, poll=0.01, on_armed=calls.append)
    check("on_armed not called when the acquisition ended first", calls == [], calls)

    # averaged record (type 2): a defaulted BYTE becomes WORD (12 bits)
    words = encode_block(bytes([0x20, 0x8a, 0x10, 0x80]))   # 0x8a20, 0x8010 LSB first
    # the preamble is read again after the switch: its y scaling is per format
    t = MockTransport([(b":STATus?", b"1\n"), (b":OPER?", b"+0\n"), (b":TRIGger:SWEep?", b"AUTO\n"),
                       (b":WAVeform:PREamble?", SeqReply(
                           b"+0,+2,+2,+16,+1.0E-06,+0.0E+00,+0,+2.56E-02,+0.0E+00,+128\n",
                           b"+1,+2,+2,+16,+1.0E-06,+0.0E+00,+0,+1.0E-04,+0.0E+00,+32768\n")),
                       (b":WAVeform:DATA?", words)])
    _, volts, pre = Scope(t).capture("CHAN1")
    check("AVER record read as WORD with the WORD preamble", any(b"FORMat WORD" in w for w in t.written)
          and pre["format"] == 1.0 and pre["yreference"] == 32768
          and abs(volts[0] - (0x8a20 - 32768) * 1e-4) < 1e-9, (t.written, volts))
    t = MockTransport([(b":STATus?", b"1\n"), (b":OPER?", b"+0\n"), (b":TRIGger:SWEep?", b"AUTO\n"),
                       (b":WAVeform:PREamble?", b"+0,+2,+2,+16,+1.0E-06,+0.0E+00,+0,+1.0E-02,+0.0E+00,+128\n"),
                       (b":WAVeform:DATA?", encode_block(bytes([128, 130])))])
    Scope(t).capture("CHAN1", fmt="BYTE")
    check("an explicit BYTE stays BYTE", not any(b"FORMat WORD" in w for w in t.written), t.written)

    # PEAK pairs -> envelope
    tt, lo, hi = peak_envelope([0.0, 1.0, 2.0, 3.0, 4.0], [1.0, 5.0, 6.0, 2.0, 9.0])
    check("peak_envelope pairs", tt == [0.0, 2.0] and lo == [1.0, 2.0] and hi == [5.0, 6.0], (tt, lo, hi))
    tt, lo, hi = peak_envelope([0.0, 1.0], [None, 3.0])
    check("peak_envelope hole", lo == [None] and hi == [None], (lo, hi))

    # thresholds
    t = MockTransport([(b":SYSTem:ERRor?", b'+0,"No error"\n'),
                       (b":MEASure:DEFine?", b"THR,PERC,+80.0,+50.0,+20.0\n")])
    got = Scope(t).define_thresholds("PERC,80,50,20")
    check("define_thresholds PERCent", b":MEASure:DEFine THResholds,PERCent,80,50,20" in t.written
          and got.startswith("THR,PERC"), (t.written, got))
    for bad in ("PERC,20,50,80", "ABS,1,2", "PERC,120,50,10", "FOO"):
        try:
            Scope(MockTransport([])).define_thresholds(bad)
            check(f"define_thresholds refuses {bad}", False)
        except ScopeError:
            check(f"define_thresholds refuses {bad}", True)


def test_round3():
    """2026-12-06/07 round 3: counter check, medians, FFT peak, CLI options."""
    import contextlib
    import io

    import scope as scope_mod

    def counter_scope(level, vmin, vmax, extra=(), count=b"+9.9E+37\n"):
        return MockTransport(READY + list(extra) + [
            (b"^:TRIGger:EDGE:LEVel?", level),
            (b"^:MEASure:VMIN?", vmin), (b"^:MEASure:VMAX?", vmax),
            (b"^:MEASure:COUNter?", count)])

    def asked(t, what=b":MEASure:COUNter?"):
        return any(what in w for w in t.written)

    # a level outside the signal: the scope answers 9.9E+37 at once (no hang,
    # GPIB 2026-12-06) - COUNter is asked first, the reason looked up after
    t = counter_scope(b"+2.5E+00\n", b"+1.0E-01\n", b"+1.6E+00\n")
    s = Scope(t)
    v = s.measure("COUNter", "CHAN2", retry_wait=0.0)
    check("COUNter invalid + level outside the signal -> None, note says why",
          v is None and s.note and "outside" in s.note and asked(t), (v, s.note, t.written))
    check("counter check reads the source's own level", any(
        w.startswith(b":TRIGger:EDGE:LEVel? CHAN2") for w in t.written), t.written)
    t = counter_scope(b"+8.6E-01\n", b"+1.0E-01\n", b"+1.6E+00\n", count=b"+1.38E+02\n")
    s = Scope(t)
    check("COUNter valid -> value, no check, no note", s.measure("COUNter", "CHAN2") == 138.0
          and s.note is None and not asked(t, b":MEASure:VMIN?"), (s.note, t.written))
    # one screen of a slow signal shows part of the swing: the union decides
    t = counter_scope(b"+8.6E-01\n", SeqReply(b"+9.0E-01\n", b"+1.0E-01\n"),
                      SeqReply(b"+1.6E+00\n", b"+1.0E+00\n"))
    check("counter_check: union of records brackets the level -> no reason",
          Scope(t).counter_check("CHAN2") is None, t.written)
    t = counter_scope(b"+8.6E-01\n", b"+9.9E+37\n", b"+9.9E+37\n")
    check("counter_check: no data -> no reason", Scope(t).counter_check("CHAN2") is None)
    t = counter_scope(b"+2.5E+00\n", b"+1.0E-01\n", b"+1.6E+00\n")
    s = Scope(t)
    check("guard=False: no checks, no note",
          s.measure("COUNter", "CHAN2", retry_wait=0.0, guard=False) is None and s.note is None
          and not asked(t, b":MEASure:VMIN?") and not asked(t, b":OPER?"), (s.note, t.written))
    t = counter_scope(b"", b"", b"", extra=[(b":ACTivity?", b"+0,+8\n")])
    s = Scope(t)
    check("COUNter invalid on an idle digital line -> note",
          s.measure("COUNter", "D3", retry_wait=0.0) is None
          and "does not toggle (stays 1)" in (s.note or ""), (s.note, t.written))
    t = counter_scope(b"", b"", b"", extra=[(b":ACTivity?", b"+8,+0\n")])
    check("counter_check: toggling digital line -> no reason", Scope(t).counter_check("D3") is None)
    t = counter_scope(b"+2.5E+00\n", b"+1.0E-01\n", b"+1.6E+00\n",
                      extra=[(b"^:MEASure:VPP?", b"+1.5E+00\n")])
    s = Scope(t)
    check("measure resets the note", s.measure("COUNter", "CHAN2", retry_wait=0.0) is None and s.note
          and s.measure("VPP", "CHAN2") == 1.5 and s.note is None, s.note)

    # NORMal sweep without triggers: every :MEASure query would hang -> refused
    # unasked; a trigger latched before the call (a stale +1) does not count
    t = MockTransport([(b":OPER?", b"+40\n"), (b"^:TRIGger:SWEep?", b"NORM\n"),
                       (b":TER?", SeqReply(b"+1\n", b"+0\n")), (b"^:MEASure:", b"+1.0E+00\n")])
    s = Scope(t)
    check("measure: NORMal without triggers (stale :TER? latch) -> None unasked, note",
          s.measure("VMIN", "CHAN2") is None and "NORMal sweep without triggers" in (s.note or "")
          and not asked(t, b":MEASure:"), (s.note, t.written))
    t = MockTransport([(b":OPER?", b"+40\n"), (b"^:TRIGger:SWEep?", b"NORM\n"),
                       (b":TER?", b"+1\n"), (b"^:MEASure:", b"+1.0E+00\n")])
    check("measure: NORMal with triggers -> asked", Scope(t).measure("VMIN", "CHAN2") == 1.0, t.written)
    t = MockTransport([(b":OPER?", b"+40\n"), (b"^:TRIGger:SWEep?", b"NORM\n"), (b":TER?", b"+0\n")])
    try:
        with contextlib.redirect_stdout(io.StringIO()):
            scope_mod._cmd_measure(Scope(t), scope_mod._build_parser()[0].parse_args(
                ["measure", "CHAN2", "-q", "VMIN", "-q", "VMAX"]))
        refused = False
    except ScopeError as exc:
        refused = "NORMal sweep" in str(exc)
    check("CLI measure: NORMal without triggers refused once, nothing measured",
          refused and not asked(t, b":MEASure:"), t.written)

    # medians: a running scope is read n times, a stopped one takes :SINGle per round
    t = MockTransport([(b":OPER?", b"+8\n"), (b"^:TRIGger:SWEep?", b"AUTO\n"),
                       (b"^:MEASure:VAVerage?", SeqReply(b"+8.6E-01\n", b"+4.8E-01\n", b"+8.6E-01\n",
                                                         b"+8.5E-01\n", b"+8.7E-01\n")),
                       (b"^:MEASure:VPP?", b"+1.5E+00\n")])
    res = Scope(t).measure_medians(["VAVerage", "VPP"], "CHAN2", n=5, gap=0.0)
    check("measure_medians: the 0.48 outlier is outvoted", res["VAVerage"][0] == 0.86
          and len(res["VAVerage"][1]) == 5 and res["VPP"][0] == 1.5
          and not any(b":SINGle" in w for w in t.written), (res, t.written))
    t = MockTransport(READY + [(b":TER?", b"+1\n"),
                       (b"^:MEASure:VRMS?", SeqReply(b"+1.0E+00\n", b"+2.0E+00\n", b"+3.0E+00\n",
                                                     b"+9.9E+37\n", b"+4.0E+00\n"))])
    med, got = Scope(t).measure_median("VRMS", "CHAN2", n=4, gap=0.0)
    check("measure_median stopped: one :SINGle per round, even count -> mean of the middle two",
          sum(1 for w in t.written if w.strip() == b":SINGle") == 4 and med == 2.5
          and got == [1.0, 2.0, 3.0, 4.0], (med, got, t.written))
    t = MockTransport([(b":OPER?", b"+8\n"), (b"^:TRIGger:SWEep?", b"AUTO\n"),
                       (b"^:MEASure:VRMS?", b"+9.9E+37\n")])
    check("measure_median: nothing valid -> (None, [])",
          Scope(t).measure_median("VRMS", "CHAN2", n=2, gap=0.0) == (None, []))

    # FFT peak between the trace points
    fs = [float(i) for i in range(11)]
    pk = fft_peak(fs, [-(f - 4.3) ** 2 for f in fs])
    check("fft_peak refines a parabola's vertex", pk and abs(pk[0] - 4.3) < 1e-9 and abs(pk[1]) < 1e-9, pk)
    pk = fft_peak(fs, [-(f - 4.3) ** 2 for f in fs], interpolate=False)
    check("fft_peak without interpolation (FLATtop) keeps the trace point",
          pk[0] == 4.0 and abs(pk[1] + 0.09) < 1e-9, pk)
    check("fft_peak: middle of a flat top of equal points",
          fft_peak(fs, [-9, -8, -5, -2, -2, -2, -2, -5, -8, -9, -9], interpolate=False) == (4.5, -2), )
    check("fft_peak at the edge / without data", fft_peak(fs, [10 - f for f in fs]) == (0.0, 10.0)
          and fft_peak([1.0, 2.0], [None, None]) is None)

    # CLI options and the counter/frequency warning
    p, _ = scope_mod._build_parser()
    a = p.parse_args(["measure", "CHAN1", "--median", "5", "-q", "VAVerage"])
    b = p.parse_args(["fft", "CHAN2", "--peak"])
    check("CLI measure --median / fft --peak parse", a.median == 5 and b.peak)
    def tb_scope():
        return Scope(MockTransport([(b":TIMebase:SCALe?", b"+2.0E-03\n")]))

    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        scope_mod._counter_vs_freq(tb_scope(), "CHAN2", {"COUNter": 745.0, "FREQuency": 138.0})
    quiet = io.StringIO()
    with contextlib.redirect_stderr(quiet):
        # 1.5 % off at 2 ms/div: inside 2 % + two grid steps (FREQ's resolution)
        for cnt, frq in ((138.5, 138.0), (1201.8, 1220.0)):
            scope_mod._counter_vs_freq(tb_scope(), "CHAN2", {"COUNter": cnt, "FREQuency": frq})
    check("COUNter vs FREQuency warning only beyond FREQ's resolution",
          "HFReject" in err.getvalue() and quiet.getvalue() == "", (err.getvalue(), quiet.getvalue()))


def test_version():
    """One version number in scope.py, plugin.json and CHANGELOG.md (only in a full checkout)."""
    import json
    import re
    from pathlib import Path

    import scope
    root = Path(__file__).resolve().parents[2]
    plugin_json = root / ".claude-plugin" / "plugin.json"
    if not plugin_json.is_file():
        return
    plugin = json.loads(plugin_json.read_text(encoding="utf-8"))["version"]
    newest = re.search(r"^## (\d+\.\d+\.\d+)", (root / "CHANGELOG.md").read_text(encoding="utf-8"), re.M)
    check(f"version {scope.__version__} in scope.py, plugin.json ({plugin}) and CHANGELOG.md "
          f"({newest and newest.group(1)})", bool(newest) and scope.__version__ == plugin == newest.group(1))


def test_commands_index():
    """commands.json: every command has a syntax line and an own description; cmds.py works without the manual."""
    import io
    import json
    from contextlib import redirect_stdout
    from pathlib import Path

    import cmds
    here = Path(__file__).resolve().parent
    idx = json.loads((here / "commands.json").read_text(encoding="utf-8"))
    check("commands.json: 260 commands, each with syntax and summary",
          len(idx) == 260 and all(c["syntax"] and c["summary"] for c in idx))
    out = io.StringIO()
    with redirect_stdout(out):
        rc = cmds.main([":TRIG:EDGE:SOUR", "--doc", "--ref", str(here / "no-such-manual.md")])
    check("cmds.py --doc without the manual prints syntax + description", rc == 0
          and "Edge trigger source" in out.getvalue() and "docs/README.md" in out.getvalue(), out.getvalue()[:200])


def main():
    test_version()
    test_commands_index()
    test_scope()
    test_extensions()
    test_guards()
    test_decode_protocols()
    test_blocks()
    test_gpib()
    test_gpib488()
    test_decode()
    test_analyze()
    test_pmem()
    test_rs232()
    test_trace_restore()
    test_restore_pace()
    test_record_kinds()
    test_round3()
    print()
    if failures:
        print(f"{len(failures)} FAILURE(S): {failures}")
        return 1
    print("all checks passed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
