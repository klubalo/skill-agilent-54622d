# siggen.py - MicroPython (ESP32) signal generator for the scope test rig.
#
# Which GPIO reaches which scope input is in the host's testbench/pinmap.json
# (map_pins.py); the generators take their pins as arguments, the defaults are
# the 2026-11-21 wiring.  DAC1 = GPIO25, DAC2 = GPIO26 (wave/xy: x -> DAC1,
# y -> DAC2); the XY Z axis is GPIO4 (EXT).
# Never drive GPIO6-11 (flash).  Generators run in a background thread so the
# REPL stays usable; siggen.stop() ends them, siggen.quiet() also drives the
# test pins low (DACs off, GPIO25/26 low).

import _thread
import array
import math
import time

import esp32
import machine
import micropython
from machine import Pin

OUT_PINS = (4, 5, 13, 15, 16, 17, 18, 19, 21, 22, 23)   # 4 = EXT
DAC_PINS = (25, 26)
GPIO_OUT = 0x3FF44004       # one write switches all pins < 32 at once

_run = False
_busy = False
_res = []          # peripherals to deinit on stop()
info = {}          # last generator's parameters (read back from the host)


def stop():
    global _run
    _run = False
    info.clear()
    for _ in range(400):
        if not _busy:
            break
        time.sleep_ms(5)
    while _res:
        try:
            _res.pop().deinit()
        except Exception:
            pass


def quiet():
    stop()
    for ch in (1, 2):
        dac_off(ch)
    for g in OUT_PINS + DAC_PINS:
        Pin(g, Pin.OUT, value=0)


def _loop(fn, period_ms, count):
    global _busy
    _busy = True
    try:
        n = 0
        while _run and (count == 0 or n < count):
            fn()
            n += 1
            time.sleep_ms(period_ms)
    finally:
        _busy = False


def start(fn, period_ms=10, count=0):
    global _run
    _run = True
    _thread.start_new_thread(_loop, (fn, period_ms, count))


# -- UART / LIN ---------------------------------------------------------------

def uart(tx=17, baud=115200, text=b"Scope OK\r\n", period_ms=5, bits=8, parity=None,
         stop_bits=1):
    quiet()
    u = machine.UART(2, baudrate=baud, tx=tx, rx=16, bits=bits, parity=parity,
                     stop=stop_bits)
    _res.append(u)
    info.update(kind="uart", baud=baud, text=text)

    def f():
        u.write(text)
        u.flush()
    start(f, period_ms)


def lin_pid(frame_id):
    i = frame_id & 0x3F
    p0 = (i ^ (i >> 1) ^ (i >> 2) ^ (i >> 4)) & 1
    p1 = ~((i >> 1) ^ (i >> 3) ^ (i >> 4) ^ (i >> 5)) & 1
    return i | (p0 << 6) | (p1 << 7)


def lin_checksum(pid, data, enhanced=True):
    s = pid if enhanced else 0
    for b in data:
        s += b
        if s > 255:
            s -= 255
    return (~s) & 0xFF


def lin(tx=17, baud=19200, frame_id=0x10, data=b"\x01\x02\x03\x04", period_ms=20,
        enhanced=True):
    quiet()
    u = machine.UART(2, baudrate=baud, tx=tx, rx=16)
    _res.append(u)
    pid = lin_pid(frame_id)
    frame = bytes([0x55, pid]) + data + bytes([lin_checksum(pid, data, enhanced)])
    info.update(kind="lin", baud=baud, pid=pid, frame=frame)

    def f():
        u.sendbreak()
        u.write(frame)
        u.flush()
    start(f, period_ms)


# -- SPI ----------------------------------------------------------------------

def spi(sck=18, mosi=23, miso=19, cs=5, baud=1_000_000, mode=0,
        data=b"\xA5\x3C\x5A\xC3", period_ms=2):
    quiet()
    s = machine.SPI(2, baudrate=baud, polarity=mode >> 1, phase=mode & 1,
                    sck=Pin(sck), mosi=Pin(mosi), miso=Pin(miso))
    _res.append(s)
    c = Pin(cs, Pin.OUT, value=1)
    info.update(kind="spi", baud=baud, mode=mode, data=data)

    def f():
        c(0)
        s.write(data)
        c(1)
    start(f, period_ms)


def spi_bitbang(sck=18, mosi=23, miso=19, cs=5, mode=0, mosi_data=b"\xA5\x3C",
                miso_data=b"\x5A\xC3", period_ms=5):
    """Full duplex (both data lines driven) at a few kHz - decoder MISO test."""
    quiet()
    cpol, cpha = mode >> 1, mode & 1
    k, o, i, c = (Pin(p, Pin.OUT) for p in (sck, mosi, miso, cs))
    k(cpol)
    c(1)
    info.update(kind="spi_bb", mode=mode, mosi=mosi_data, miso=miso_data)

    def f():
        c(0)
        for mb, sb in zip(mosi_data, miso_data):
            for bit in range(7, -1, -1):
                if not cpha:
                    o((mb >> bit) & 1)
                    i((sb >> bit) & 1)
                k(1 - cpol)
                if cpha:
                    o((mb >> bit) & 1)
                    i((sb >> bit) & 1)
                k(cpol)
        c(1)
    start(f, period_ms)


# -- I2C ----------------------------------------------------------------------

def i2c(scl=22, sda=21, freq=100_000, addr=0x50, data=b"\x12\x34", period_ms=5):
    """Hardware master; with no target on the bus every address is NACKed."""
    quiet()
    b = machine.I2C(0, scl=Pin(scl), sda=Pin(sda), freq=freq)
    info.update(kind="i2c", freq=freq, addr=addr, data=data)

    def f():
        try:
            b.writeto(addr, data)
        except OSError:
            pass
    start(f, period_ms)


def i2c_bitbang(scl=22, sda=21, addr=0x50, data=b"\x12\x34", read=False, period_ms=5):
    """Push-pull I2C frames with the target's ACK emulated (ACK bit driven low)."""
    quiet()
    c, d = Pin(scl, Pin.OUT, value=1), Pin(sda, Pin.OUT, value=1)
    info.update(kind="i2c_bb", addr=addr, data=data, read=read)

    def byte(v, ack):
        for bit in range(7, -1, -1):
            d((v >> bit) & 1)
            c(1)
            c(0)
        d(0 if ack else 1)
        c(1)
        c(0)

    def f():
        d(0)            # START: SDA falls while SCL high
        c(0)
        byte((addr << 1) | (1 if read else 0), True)
        for n, v in enumerate(data):
            byte(v, n < len(data) - 1 or not read)  # master NACKs the last read byte
        d(0)
        c(1)
        d(1)            # STOP: SDA rises while SCL high
    start(f, period_ms)


def i2c_frames(ops, scl=22, sda=21, period_ms=5):
    """Push-pull I2C from a list of ops: "S" start/restart, "P" stop,
    (value, ack) byte with the ACK bit (True = 0 driven) - e.g. EEPROM reads
    with a repeated start or 10-bit addressing."""
    quiet()
    c, d = Pin(scl, Pin.OUT, value=1), Pin(sda, Pin.OUT, value=1)
    info.update(kind="i2c_frames", ops=ops)

    def byte(v, ack):
        for bit in range(7, -1, -1):
            d((v >> bit) & 1)
            c(1)
            c(0)
        d(0 if ack else 1)
        c(1)
        c(0)

    def f():
        for op in ops:
            if op == "S":          # (re)start: SDA high, SCL high, SDA falls
                d(1)
                c(1)
                d(0)
                c(0)
            elif op == "P":
                d(0)
                c(1)
                d(1)
            else:
                byte(op[0], op[1])
    start(f, period_ms)


# -- RMT: glitches and CAN -----------------------------------------------------

def pulses(pin=13, widths_ns=(25, 50, 100, 200, 1000), gap_ns=2000, period_ms=1):
    """Positive pulses of the given widths (12.5 ns resolution)."""
    quiet()
    r = esp32.RMT(0, pin=Pin(pin), clock_div=1, idle_level=False)
    _res.append(r)
    seq = []
    for w in widths_ns:
        seq += [max(1, round(w / 12.5)), max(1, round(gap_ns / 12.5))]
    info.update(kind="pulses", widths_ns=widths_ns, ticks=seq[0::2])

    def f():
        r.write_pulses(tuple(seq), 1)
        r.wait_done(timeout=50)
    start(f, period_ms)


def _crc15(bits):
    crc = 0
    for b in bits:
        nxt = b ^ ((crc >> 14) & 1)
        crc = (crc << 1) & 0x7FFF
        if nxt:
            crc ^= 0x4599
    return crc


def can_bits(ident=0x123, data=b"\x11\x22\x33\x44", ack=True):
    """Levels of a CAN 2.0A data frame: 0 = dominant, 1 = recessive."""
    raw = [0]                                            # SOF
    raw += [(ident >> i) & 1 for i in range(10, -1, -1)]  # 11-bit ID
    raw += [0, 0, 0]                                     # RTR, IDE, r0
    raw += [(len(data) >> i) & 1 for i in range(3, -1, -1)]
    for v in data:
        raw += [(v >> i) & 1 for i in range(7, -1, -1)]
    crc = _crc15(raw)
    raw += [(crc >> i) & 1 for i in range(14, -1, -1)]
    stuffed, run, last = [], 0, None
    for b in raw:                                        # bit stuffing SOF..CRC
        stuffed.append(b)
        run = run + 1 if b == last else 1
        last = b
        if run == 5:
            stuffed.append(1 - b)
            last, run = 1 - b, 1
    tail = [1, 0 if ack else 1, 1] + [1] * 7             # CRC del, ACK, ACK del, EOF
    return stuffed + tail, crc


def can(pin=13, bitrate=125000, ident=0x123, data=b"\x11\x22\x33\x44", ack=True,
        period_ms=5):
    """CAN frame at logic level (TX side: idle/recessive high) via RMT."""
    quiet()
    levels, crc = can_bits(ident, data, ack)
    tick_ns = 100                                        # clock_div=8 -> 100 ns
    bit_ticks = round(1e9 / bitrate / tick_ns)
    runs, cur, n = [], levels[0], 0
    for b in levels:
        if b == cur:
            n += 1
        else:
            runs.append(n * bit_ticks)
            cur, n = b, 1
    runs.append(n * bit_ticks)
    r = esp32.RMT(0, pin=Pin(pin), clock_div=8, idle_level=True)
    _res.append(r)
    info.update(kind="can", bitrate=bitrate, ident=ident, data=data, crc=crc,
                nbits=len(levels))

    def f():
        r.write_pulses(tuple(runs), 0)                   # starts dominant (SOF)
        r.wait_done(timeout=50)
    start(f, period_ms)


# -- parallel patterns -----------------------------------------------------------

def pattern(values=(0x0, 0x1, 0x2, 0x3), pins=(22, 21, 17, 16), step_us=100,
            period_ms=2, durations_us=None):
    """Step through ``values`` (bit k -> pins[k]); all pins switch at once.
    ``durations_us`` (one per value) overrides the fixed ``step_us``."""
    quiet()  # also makes the pins outputs
    words = []
    allmask = 0
    for g in pins:
        allmask |= 1 << g
    for v in values:
        on = 0
        for k, g in enumerate(pins):
            if (v >> k) & 1:
                on |= 1 << g
        words.append((on, allmask & ~on))
    steps = tuple(durations_us) if durations_us else (step_us,) * len(values)
    info.update(kind="pattern", values=values, pins=pins, steps=steps)

    def f():
        keep = machine.mem32[GPIO_OUT] & ~allmask
        for (on, _), us in zip(words, steps):
            machine.mem32[GPIO_OUT] = keep | on
            time.sleep_us(us)
        machine.mem32[GPIO_OUT] = keep
    start(f, period_ms)


# -- analog outputs: DAC1 = GPIO25 (X), DAC2 = GPIO26 (Y); channels: pinmap.json
# machine.DAC cannot be created again after a soft reset (ESP_ERR_INVALID_STATE)
# and has no deinit(), so the DACs are driven through their registers.

_PAD_DAC = {1: 0x3FF48484, 2: 0x3FF48488}  # RTC_IO_PAD_DACn: value 26:19
_DAC_PWR = (1 << 18) | (1 << 10)           # XPD_DAC, DAC_XPD_FORCE
_DAC_PIN = {1: 25, 2: 26}
_CW_CTRL1 = 0x3FF48898   # SENS_SAR_DAC_CTRL1: SW_TONE_EN bit 16, SW_FSTEP 15:0
# SENS_SAR_DAC_CTRL2 bit fields: CW_EN2 25, CW_EN1 24, INV2 23-22, INV1 21-20,
# SCALE2 19-18, SCALE1 17-16, DC2 15-8, DC1 7-0
_CW_CTRL2 = 0x3FF4889C
CW_STEP_HZ = 137.97      # RTC 8 MHz clock / 65536 - measured on this board (9.04 MHz)


def _u32(v):
    return v & 0xFFFFFFFF


def _cw_off(ch):
    machine.mem32[_CW_CTRL2] = _u32(machine.mem32[_CW_CTRL2] & ~(1 << (23 + ch)))


def dac_on(ch, value=None):
    """Power DAC ``ch`` up (1 = GPIO25/CH1, 2 = GPIO26/CH2); optional 0..255 level."""
    Pin(_DAC_PIN[ch], Pin.IN)              # no digital driver on the pad
    v = machine.mem32[_PAD_DAC[ch]] | _DAC_PWR
    if value is not None:
        v = (v & ~(0xFF << 19)) | ((int(value) & 0xFF) << 19)
    machine.mem32[_PAD_DAC[ch]] = _u32(v)


def dac_off(ch):
    _cw_off(ch)
    machine.mem32[_PAD_DAC[ch]] = _u32(machine.mem32[_PAD_DAC[ch]] & ~_DAC_PWR)


def dac(ch, value):
    """Constant level: 0..255 = ~0.08..3.32 V (this board, measured)."""
    stop()
    _cw_off(ch)
    dac_on(ch, value)
    info.update(kind="dac", ch=ch, value=value)


def cw(freq=1000, chans=(1, 2), scale=0, half=-1, invert=()):
    """Hardware cosine generator, no CPU load.  f = n x CW_STEP_HZ (138 Hz
    steps), shared by both channels.  scale 0..3 = full / 1/2 / 1/4 / 1/8
    amplitude.  A scaled wave wraps at the mid code, so it is placed entirely
    below (half=-1) or above (half=+1) mid range: scale 1 -> ~0.08-1.65 V,
    2 -> 0.83-1.65 V.  The full-scale wave (scale 0) spikes to 3.3 V for
    ~300 ns at every rising mid crossing (to 0 V falling) - a real glitch to
    trigger on; scaled waves are clean.  ``invert`` = channels shifted by
    180 deg.  Channels not listed keep their DAC state but lose the CW.
    Returns the frequency."""
    stop()
    step = max(1, min(0xFFFF, round(freq / CW_STEP_HZ)))
    dc = 0 if scale == 0 else half * (128 >> scale)
    ctrl2 = 0
    for ch in chans:
        dac_on(ch)
        k = ch - 1
        ctrl2 |= (1 << (24 + k)) | ((3 if ch in invert else 2) << (20 + 2 * k))
        ctrl2 |= ((scale & 3) << (16 + 2 * k)) | ((dc & 0xFF) << (8 * k))
    machine.mem32[_CW_CTRL2] = ctrl2
    machine.mem32[_CW_CTRL1] = (1 << 16) | step
    f = step * CW_STEP_HZ
    info.update(kind="cw", freq=f, step=step, chans=chans, scale=scale, dc=dc, invert=invert)
    return f


def bench(square_hz=1200, sine_hz=140, sine_dac=1, square_pin=26):
    """scope_test default signals: a clean sine 0.08-1.65 V on DAC
    ``sine_dac`` (cosine generator at 1/2 scale, lower half: no mid-code
    spikes) and a 0/3.3 V square with fast GPIO edges on ``square_pin``
    (LEDC).  None leaves one out - a rig with one analog channel alternates
    them.  Returns the sine frequency (0 without a sine)."""
    quiet()
    f = cw(sine_hz, (sine_dac,), scale=1, half=-1) if sine_dac else 0
    if square_pin is not None:
        for ch, pin in _DAC_PIN.items():
            if pin == square_pin:
                dac_off(ch)
        p = machine.PWM(Pin(square_pin), freq=square_hz, duty_u16=32768)
        _res.append(p)
    info.update(kind="bench", square_hz=square_hz if square_pin is not None else 0,
                sine_hz=f, sine_dac=sine_dac, square_pin=square_pin)
    return f


@micropython.viper
def _burst(a1: int, a2: int, t1: ptr32, t2: ptr32, n: int, reps: int, delay: int):
    r1 = ptr32(a1)
    r2 = ptr32(a2)
    for _ in range(reps):
        for i in range(n):
            r1[0] = t1[i]
            r2[0] = t2[i]
            d = delay
            while d > 0:
                d -= 1


@micropython.viper
def _burst_z(a1: int, a2: int, t1: ptr32, t2: ptr32, z: ptr8, n: int, reps: int, delay: int):
    r1 = ptr32(a1)
    r2 = ptr32(a2)
    hi = ptr32(0x60004008)   # GPIO_OUT_W1TS (AHB alias, like the DAC pads)
    lo = ptr32(0x6000400C)   # GPIO_OUT_W1TC
    for _ in range(reps):
        for i in range(n):
            if z[i] != 0:
                hi[0] = 1 << 4
            else:
                lo[0] = 1 << 4
            r1[0] = t1[i]
            r2[0] = t2[i]
            d = delay
            while d > 0:
                d -= 1


def wave(x=None, y=None, delay=0, burst_ms=40, gap_ms=1, z=None):
    """Arbitrary periodic waveform written by the CPU: ``x`` -> DAC1 (CH1/X),
    ``y`` -> DAC2 (CH2/Y), lists of 0..255 of equal length.  ~0.96 us per
    sample (+93 ns per ``delay`` unit, 160 MHz).  ``z`` (0/1 per sample)
    drives GPIO4 = EXT = the scope's Z axis in XY mode (1 = trace blanked)
    in step with the samples.  Runs in bursts of ``burst_ms``; during the
    ``gap_ms`` pause (the REPL needs it) the last sample is held.
    info["freq"] = measured repetition rate."""
    stop()
    if z is not None:
        Pin(4, Pin.OUT, value=0)
        z = bytearray(1 if v else 0 for v in z)
    tabs = []
    for ch, t in ((1, x), (2, y)):
        if t is None:
            continue
        _cw_off(ch)
        dac_on(ch)
        base = machine.mem32[_PAD_DAC[ch]] & ~(0xFF << 19)
        tabs.append((_PAD_DAC[ch], array.array(
            "I", [_u32(base | ((max(0, min(255, int(v + 0.5))) & 0xFF) << 19)) for v in t])))
    if len(tabs) == 1:
        tabs.append(tabs[0])
    (a1, t1), (a2, t2) = tabs
    n = len(t1)

    def run(reps):
        if z is None:
            _burst(a1, a2, t1, t2, n, reps, delay)
        else:
            _burst_z(a1, a2, t1, t2, z, n, reps, delay)
    t0 = time.ticks_us()
    run(20)
    per = time.ticks_diff(time.ticks_us(), t0) / (20 * n)
    reps = max(1, int(burst_ms * 1000 / (per * n)))
    info.update(kind="wave", n=n, sample_us=per, freq=1e6 / (per * n))

    def f():
        run(reps)
    start(f, gap_ms)
    return info["freq"]


def xy(a=1, b=1, phase_deg=90.0, n=128, amp=124, center=128, delay=0, blank=None):
    """Lissajous figure for XY mode: X = cos(a t) on CH1, Y = cos(b t - phase)
    on CH2.  a = b = 1 and 90 deg = circle; 0 deg = diagonal line.
    ``blank`` = (from_deg, to_deg) of t during which GPIO4 (EXT = Z axis) is
    high: the scope hides that part (circle: (0, 180) = upper half)."""
    ph = math.radians(phase_deg)
    xs = [center + amp * math.cos(2 * math.pi * a * i / n) for i in range(n)]
    ys = [center + amp * math.cos(2 * math.pi * b * i / n - ph) for i in range(n)]
    z = None
    if blank is not None:
        z = [1 if blank[0] <= 360 * i / n < blank[1] else 0 for i in range(n)]
    f = wave(xs, ys, delay, z=z)
    info.update(kind="xy", a=a, b=b, phase_deg=phase_deg, blank=blank)
    return f


# -- composite-video sync (TV trigger) ------------------------------------------

_TV = {  # line us, hsync us, equalising us, broad-pulse low us, lines
    "PAL": (64.0, 4.7, 2.35, 27.3, 625),
    "NTSC": (63.5556, 4.7, 2.3, 27.1, 525),
}


def tv_slots(standard="PAL"):
    """One interlaced frame as half-line slots: 'B' broad, 'E' equalising,
    'H' line start (hsync + rest of the half line), '-' half line with no
    pulse (second half of a normal line or the blank half line)."""
    if standard == "PAL":    # line 1 = start of the field-1 broad pulses
        f1 = "B" * 5 + "E" * 5 + "H-" * 305 + "E" * 5
        f2 = "B" * 5 + "E" * 5 + "-" + "H-" * 304 + "H" + "E" * 5
    else:                    # NTSC: line 1 = first pre-equalising pulse
        f1 = "E" * 6 + "B" * 6 + "E" * 6 + "H-" * 253 + "H"
        f2 = "E" * 6 + "B" * 6 + "E" * 6 + "-" + "H-" * 253
    return f1 + f2


def tv(pin=25, standard="PAL", start_line=100):
    """Sync-only composite video at logic level (blanking 3.3 V, sync tip 0 V
    = negative sync) via RMT, 50 ns resolution.  The frame is re-sent in a
    loop starting at ``start_line`` so the restart gap lands inside normal
    lines, not in the vertical interval.  ``pin`` = a GPIO wired to an
    analog channel (pinmap.json)."""
    quiet()
    line, hs, eq, broad, nlines = _TV[standard]
    half = line / 2
    slots = tv_slots(standard)
    k = 2 * (start_line - 1)
    slots = slots[k:] + slots[:k]
    lows = {"B": broad, "E": eq, "H": hs}
    tick = 0.05  # us, clock_div=4
    dur = []
    for s in slots:
        if s == "-":
            dur[-1] += round(half / tick)        # extend the previous high
        else:
            lo = round(lows[s] / tick)
            dur += [lo, round(half / tick) - lo]
    r = esp32.RMT(0, pin=Pin(pin), clock_div=4, idle_level=True)
    _res.append(r)
    dur = tuple(dur)
    info.update(kind="tv", standard=standard, pin=pin, items=len(dur), lines=nlines)

    def f():
        r.write_pulses(dur, 0)
        r.wait_done(timeout=100)
    start(f, 0)
