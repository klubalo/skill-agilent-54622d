# xyplay.py - MicroPython (ESP32): play a stream of 8-bit X/Y pairs from the PC on
# DAC1 (GPIO25 -> scope CH1 = X) and DAC2 (GPIO26 -> CH2 = Y) for the scope's XY
# mode ("oscilloscope music", vector animations).  Host side: xy_stream.py.
#
# UART0 belongs to the REPL (machine.UART(0) -> ESP_ERR_INVALID_STATE), so the
# players take it over through its registers: raise the baud rate, disable the
# REPL's RX interrupt and drain the RX FIFO inside the viper output loop.  They
# end with machine.reset().
#
# Framing: sample values are 0..254, 255 is a marker.  A byte lost or added on
# the link would otherwise swap X and Y for the rest of the stream (the picture
# turns by 90 degrees); the markers re-align it.  Two markers in a row = end.

import array
import machine
import micropython
import time

import siggen

_FIFO = 0x3FF40000       # UART0 FIFO: write = TX, read = RX (via DPORT, see below)
_INT_ENA = 0x3FF4000C
_CLKDIV = 0x3FF40014     # baud = clock / divider (19:0 integer, 23:20 sixteenths)
_STATUS = 0x3FF4001C     # rxfifo_cnt 7:0, txfifo_cnt 23:16
_CONF0 = 0x3FF40020      # bit 27 TICK_REF_ALWAYS_ON: 1 = 80 MHz APB, 0 = 1 MHz REF_TICK

# Bus choice in the viper loops, all measured on this board (ESP32 rev. with
# MicroPython 1.29):
# - RX FIFO read via DPORT 0x3FF40000: through the AHB alias 0x60000000 the reads
#   at some point fall one byte behind for good (stream shifted, X and Y swap).
# - DAC pads via AHB 0x60008484/88: DPORT accesses between the DAC writes mixed
#   X into Y.
# - Fill level = advances of the FIFO write pointer (MEM_RX_STATUS, mod 128)
#   minus our own reads: with DPORT reads rxfifo_cnt misses the last byte and the
#   read pointer lags behind the reads.
# Verified byte by byte with 960 kB patterns at 2 Mbaud: 0 errors.


@micropython.viper
def _stream(ring: ptr8, size: int, delay: int, credit: int, stat: ptr32) -> int:
    """Pace X/Y pairs out at ``delay`` busy counts per point.  Blocks of data
    start with a marker; an odd byte count at a marker drops one byte so X/Y
    stay paired.  Returns the number of loops without data (link starved)."""
    mem = ptr32(0x3FF40060)  # MEM_RX_STATUS: write pointer in bits 23:13
    rx = ptr32(0x3FF40000)   # FIFO via DPORT: AHB reads fell one byte behind
    tx = ptr32(0x3FF40000)
    r1 = ptr32(0x60008484)
    r2 = ptr32(0x60008488)
    keep = ~(0xFF << 19)
    b1 = r1[0] & keep
    b2 = r2[0] & keep
    mask = size - 1
    wr = 0
    rd = 0
    since = 0
    starved = 0
    seg = 0          # data bytes since the last marker
    prev = 0         # the last byte was a marker
    fixes = 0
    end = 0
    lastwr = (mem[0] >> 13) & 0x7F
    got = 0
    pops = 0
    while True:
        hwp = (mem[0] >> 13) & 0x7F
        got += (hwp - lastwr) & 0x7F     # bytes the UART wrote into the FIFO
        lastwr = hwp
        n = got - pops
        pops += n
        while n > 0:
            b = rx[0] & 0xFF
            n -= 1
            if b == 255:
                if prev != 0:
                    end = 1
                if (seg & 1) != 0:  # a byte went missing (or came extra): re-pair
                    wr -= 1
                    fixes += 1
                seg = 0
                prev = 1
            else:
                ring[wr & mask] = b
                wr += 1
                seg += 1
                prev = 0
        if wr - rd >= 2:
            r1[0] = b1 | (ring[rd & mask] << 19)
            r2[0] = b2 | (ring[(rd + 1) & mask] << 19)
            rd += 2
            since += 2
            if since >= credit:
                tx[0] = 67  # "C"
                since -= credit
            d = delay
            while d > 0:
                d -= 1
        elif end != 0:
            break
        else:
            starved += 1
    stat[0] = fixes
    return starved


@micropython.viper
def _frames(ring: ptr8, nslot: int, frame: int, hold: int, delay: int, stat: ptr32) -> int:
    """Redraw the newest complete frame (``frame`` bytes between two markers)
    as fast as possible while the next one arrives; the host paces the frames.
    A frame with a byte too few or too many is dropped (the previous one stays
    on screen).  Returns the number of redraw passes."""
    mem = ptr32(0x3FF40060)  # MEM_RX_STATUS: write pointer in bits 23:13
    rx = ptr32(0x3FF40000)   # FIFO via DPORT: AHB reads fell one byte behind
    r1 = ptr32(0x60008484)
    r2 = ptr32(0x60008488)
    keep = ~(0xFF << 19)
    b1 = r1[0] & keep
    b2 = r2[0] & keep
    size = nslot * frame
    wbase = 0        # slot being filled
    fill = 0
    over = 0
    synced = 0       # a marker has been seen
    prev = 0
    end = 0
    show = -1        # slot on screen
    done = 0
    bad = 0
    base = -1
    i = 0
    passes = 0
    after = 0
    lastwr = (mem[0] >> 13) & 0x7F
    got = 0
    pops = 0
    while after < hold:
        hwp = (mem[0] >> 13) & 0x7F
        got += (hwp - lastwr) & 0x7F     # bytes the UART wrote into the FIFO
        lastwr = hwp
        n = got - pops
        pops += n
        while n > 0:
            b = rx[0] & 0xFF
            n -= 1
            if b == 255:
                if prev != 0:
                    end = 1
                elif synced != 0:
                    if fill == frame and over == 0:
                        show = wbase
                        done += 1
                        wbase += frame
                        if wbase >= size:
                            wbase = 0
                    else:
                        bad += 1
                synced = 1
                fill = 0
                over = 0
                prev = 1
            else:
                prev = 0
                if synced != 0:
                    if fill < frame:
                        ring[wbase + fill] = b
                        fill += 1
                    else:
                        over = 1
        if base < 0:
            base = show
            continue
        r1[0] = b1 | (ring[base + i] << 19)
        r2[0] = b2 | (ring[base + i + 1] << 19)
        i += 2
        d = delay
        while d > 0:
            d -= 1
        if i >= frame:
            i = 0
            base = show
            passes += 1
            if end != 0:
                after += 1
    stat[0] = done
    stat[1] = bad
    return passes


def _tx(data):
    for b in data:
        while (machine.mem32[_STATUS] >> 16) & 0xFF > 120:  # TX FIFO nearly full
            time.sleep_us(10)
        machine.mem32[_FIFO] = b


def _take_uart(baud):
    """DACs on, UART0 away from the REPL at ``baud``; sends b"R" when ready."""
    siggen.stop()
    for ch in (1, 2):
        siggen._cw_off(ch)
        siggen.dac_on(ch, 128)
    micropython.kbd_intr(-1)
    time.sleep_ms(50)
    machine.mem32[_INT_ENA] = 0              # the REPL no longer drains the RX FIFO
    # the REPL runs UART0 from the 1 MHz REF_TICK (divider 8.625 = 115200 Bd),
    # which cannot reach Mbaud rates: switch to the 80 MHz APB clock
    machine.mem32[_CLKDIV] = 80_000_000 // baud
    machine.mem32[_CONF0] = (machine.mem32[_CONF0] | (1 << 27)) & 0xFFFFFFFF
    time.sleep_ms(300)                       # the host switches its baud meanwhile
    while machine.mem32[_STATUS] & 0xFF:     # leftovers from before the switch
        machine.mem32[_FIFO]
    _tx(b"R")


def _done(t0, *values):
    us = time.ticks_diff(time.ticks_us(), t0)
    _tx(b"E" + b"".join(b" %d" % v for v in (us,) + values) + b"\n")
    time.sleep_ms(50)
    machine.reset()


def play(baud=2000000, delay=200, size=32768, credit=1024):
    """Stream mode: pairs paced at ``delay`` busy counts per point (~130 ns
    each, the host calibrates it); one b"C" per ``credit`` bytes played.
    Reports "E <us> <starved loops> <re-pairings>" and resets."""
    ring = bytearray(size)
    stat = array.array("I", [0])
    _take_uart(baud)
    t0 = time.ticks_us()
    starved = _stream(ring, size, delay, credit, stat)
    _done(t0, starved, stat[0])


def play_frames(frame, baud=2000000, nslot=4, hold=50, delay=0):
    """Frame mode: the host sends frames of ``frame`` bytes (each after a
    marker) at the video rate; the newest complete one is redrawn at full DAC
    speed - every scope refresh sees a whole picture.  Reports
    "E <us> <passes> <frames shown> <frames dropped>" and resets."""
    ring = bytearray(nslot * frame)
    stat = array.array("I", [0, 0])
    _take_uart(baud)
    t0 = time.ticks_us()
    passes = _frames(ring, nslot, frame, hold, delay, stat)
    _done(t0, passes, stat[0], stat[1])
