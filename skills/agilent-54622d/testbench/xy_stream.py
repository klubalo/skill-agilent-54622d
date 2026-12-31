#!/usr/bin/env python3
"""Play an XY audio file ("oscilloscope music": left = X, right = Y) on the
scope's XY display through the ESP32 rig's DACs (DAC1 -> CH1 = X, DAC2 ->
CH2 = Y).  ffmpeg decodes the file to 8-bit stereo; the bytes are streamed at
2 Mbaud to xyplay.py on the board.  Stream mode paces them out at the file's
sample rate (busy loop calibrated first); frame mode (--fps) redraws each
video frame at full DAC speed until the next one arrives.

    python xy_stream.py xy-data/your_file.flac --fps 30 --flip-y --scope [--start 30] [--seconds 20]

No audio file is included; see xy-data/README.md.

--scope saves the scope setup, switches to XY with matching scales for the
run and restores the setup afterwards.  The board resets itself at the end
(its REPL UART was taken over).  Needs ffmpeg/ffprobe on PATH.
"""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)
sys.path.insert(0, os.path.dirname(HERE))

from esp_repl import Repl, default_port  # noqa: E402

DELAY_STEP_S = 92.7e-9  # one busy-loop count in xyplay._stream at 160 MHz (measured)


def sample_rate(path: str) -> int:
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "a:0", "-show_entries",
                          "stream=sample_rate", "-of", "csv=p=0", path],
                         capture_output=True, text=True, check=True).stdout
    return int(out.strip())


MARK = b"\xff"                                 # frame/block marker; two in a row = end
TO_254 = bytes(range(255)) + b"\xfe"          # samples are 0..254
MIRROR = bytes(254 - v for v in range(255)) + b"\x00"


def flip(data: bytes, x: bool = False, y: bool = False) -> bytes:
    """Mirror X and/or Y (0..254 -> 254..0); image-style sources have Y pointing down."""
    if not (x or y):
        return data
    out = bytearray(data)
    if x:
        out[0::2] = out[0::2].translate(MIRROR)
    if y:
        out[1::2] = out[1::2].translate(MIRROR)
    return bytes(out)


def decode(path: str, start: float = 0.0, seconds: float | None = None) -> bytes:
    """X, Y, X, Y ... as unsigned 8-bit (128 = centre), 255 folded to 254 (marker)."""
    cmd = ["ffmpeg", "-v", "error", "-ss", str(start), "-i", path]
    if seconds:
        cmd += ["-t", str(seconds)]
    cmd += ["-ac", "2", "-f", "u8", "-acodec", "pcm_u8", "-"]
    return subprocess.run(cmd, capture_output=True, check=True).stdout.translate(TO_254)


def stream(e: Repl, data: bytes, delay: int, baud: int = 2_000_000, size: int = 32768,
           credit: int = 1024, progress_s: float = 0.0):
    """Stream ``data`` to xyplay.play() in blocks of ``credit`` bytes, each
    after a marker; returns (seconds on the board, starved loops, re-pairings)."""
    total = len(data) & ~1
    e.exec(f"import xyplay; xyplay.play(baud={baud}, delay={delay}, size={size}, "
           f"credit={credit})", wait=False)
    _wait_ready(e, baud)
    sent = 0

    def send(nblocks):
        nonlocal sent
        for _ in range(nblocks):
            if sent >= total:
                return
            e.s.write(MARK + data[sent:sent + credit])
            sent += credit
            if sent >= total:
                e.s.write(MARK + MARK)

    send((size - 2 * credit) // credit)
    t0 = last = time.monotonic()
    while True:
        chunk = e.s.read(e.s.in_waiting or 1)
        if not chunk:
            if time.monotonic() - last > 5:
                e.hard_reset()
                raise RuntimeError(f"board went silent at {sent} of {total} bytes")
            continue
        last = time.monotonic()
        head, sep, tail = chunk.partition(b"E")
        send(head.count(b"C"))
        if progress_s and last - t0 > progress_s:
            print(f"  {min(sent, total) * 100 // total:3d} % sent", flush=True)
            t0 = last
        if sep:
            return _finish(e, sep + tail)


def _wait_ready(e: Repl, baud: int):
    e.s.baudrate = baud
    buf = bytearray()
    end = time.monotonic() + 3
    while b"R" not in buf:
        if time.monotonic() > end:
            e.hard_reset()
            raise RuntimeError(f"board not ready (got {bytes(buf[-40:])!r})")
        buf += e.s.read(e.s.in_waiting or 1)


def _finish(e: Repl, pending: bytes = b""):
    """Read the board's "E <us> <n>" line; it then resets to its REPL at 115200."""
    buf = bytearray(pending)
    end = time.monotonic() + 10
    while b"E" not in buf or not buf.endswith(b"\n"):
        if time.monotonic() > end:
            e.hard_reset()
            raise RuntimeError(f"no end report (got {bytes(buf[-40:])!r})")
        buf += e.s.read(e.s.in_waiting or 1)
    fields = [int(x) for x in buf[buf.index(b"E"):].split()[1:]]
    time.sleep(2.5)
    e.s.baudrate = 115200
    e.s.reset_input_buffer()
    e._buf.clear()
    e.interrupt()
    return (fields[0] / 1e6, *fields[1:])


def stream_frames(e: Repl, data: bytes, frame: int, fps: float, baud: int = 2_000_000,
                  progress_s: float = 15.0, delay: int = 0):
    """Frame mode: send one frame (after a marker) every 1/fps s; the board
    redraws the newest complete frame at full DAC speed.  Returns (seconds,
    redraw passes, frames shown, frames dropped as damaged)."""
    nframes = len(data) // frame
    e.exec(f"import xyplay; xyplay.play_frames({frame}, baud={baud}, delay={delay})", wait=False)
    _wait_ready(e, baud)
    t0 = last = time.perf_counter()
    for k in range(nframes):
        target = t0 + k / fps
        while True:
            left = target - time.perf_counter()
            if left <= 0:
                break
            time.sleep(min(left, 0.002))
        e.s.write(MARK + data[k * frame:(k + 1) * frame])
        if progress_s and time.perf_counter() - last > progress_s:
            last = time.perf_counter()
            print(f"  frame {k}/{nframes} ({k * 100 // nframes} %)", flush=True)
    e.s.write(MARK + MARK)  # completes the last frame, then ends
    return _finish(e)


def calibrate(e: Repl, data: bytes, period_s: float, delay: int = 150, rounds: int = 3) -> int:
    """Busy-loop count so that one point takes ``period_s`` on the board
    (secant method: the cost of one count is measured, not assumed)."""
    step = DELAY_STEP_S
    prev = None
    for _ in range(rounds):
        secs = stream(e, data, delay)[0]
        per = secs / (len(data) // 2)
        if prev and prev[0] != delay and prev[1] != per:
            step = max(20e-9, (per - prev[1]) / (delay - prev[0]))
        prev = (delay, per)
        new = max(0, round(delay + (period_s - per) / step))
        print(f"  calibration: delay {delay} -> {per * 1e6:.2f} us/point "
              f"(target {period_s * 1e6:.2f}, {step * 1e9:.0f} ns/count) -> {new}", flush=True)
        if abs(per - period_s) < 0.005 * period_s:
            return delay
        delay = new
    return delay


def snapshots(scope, times, folder, area="GRATicule"):
    """Background thread: pictures of the XY display at ``times`` [s] - GRATicule
    = 1-bit trace area (2 s each), SCReen = 8-bit grey full screen (14 s)."""
    import threading

    sys.path.insert(0, os.path.dirname(HERE))
    from bmp2png import to_png

    def run():
        t0 = time.monotonic()
        for i, t in enumerate(times):
            time.sleep(max(0.0, t - (time.monotonic() - t0)))
            img = scope.screen_image(area=area)
            path = os.path.join(folder, f"xy_{i:02d}_{t:05.1f}s.png")
            with open(path, "wb") as f:
                f.write(to_png(img))  # SCReen comes as BMP over GPIB
    th = threading.Thread(target=run, daemon=True)
    th.start()
    return th


def _parser():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("file")
    p.add_argument("--esp", default=default_port())
    p.add_argument("--start", type=float, default=0.0, help="start at [s]")
    p.add_argument("--seconds", type=float, help="play only this long")
    p.add_argument("--delay", type=int, help="skip the calibration, use this busy-loop count")
    p.add_argument("--fps", type=float,
                   help="frame mode: the file is a sequence of fixed-length paths at this video rate "
                        "(Bad Apple: 30); each frame is redrawn at full DAC speed - whole pictures on "
                        "a digital scope, no calibration")
    p.add_argument("--flip-y", action="store_true",
                   help="mirror Y (sources made from images, e.g. the Bad Apple file, are upside down)")
    p.add_argument("--flip-x", action="store_true", help="mirror X")
    p.add_argument("--scope", action="store_true", help="set the scope to XY for the run, restore after")
    p.add_argument("--upload", action="store_true", help="copy siggen.py and xyplay.py to the board first")
    p.add_argument("--snap", type=float, nargs="+", default=[],
                   help="with --scope: save GRATicule PNGs at these times [s] into --snap-dir")
    p.add_argument("--snap-dir", default=".")
    p.add_argument("--snap-area", default="GRATicule", choices=["GRATicule", "SCReen"])
    return p


def _scope_xy():
    """Connect, save the setup and switch to XY with scales for 0..3.2 V on both axes."""
    from scope import Scope
    scope = Scope.connect()
    orig = scope.state()
    # (the timebase is off in XY mode: :TIMebase:SCALe there gives -222)
    for c in (":CHANnel1:SCALe 0.4", ":CHANnel1:OFFSet 1.65", ":CHANnel2:SCALe 0.3",
              ":CHANnel2:OFFSet 1.65", ":CHANnel1:DISPlay 1", ":CHANnel2:DISPlay 1",
              ":POD1:DISPlay 0", ":POD2:DISPlay 0", ":FUNCtion:DISPlay 0",
              ":DISPlay:PERSistence MINimum", ":TIMebase:MODE XY", ":RUN"):
        scope.command(c)
    return scope, orig


def _play(e: Repl, data: bytes, rate: int, args):
    if args.fps:
        frame = 2 * round(rate / args.fps)
        secs, passes, shown, dropped = stream_frames(e, data, frame, args.fps)
        print(f"done: {shown} of {len(data) // frame} frames shown, {dropped} dropped as damaged, "
              f"{secs:.1f} s, each redrawn {passes / max(1, shown):.1f}x "
              f"({secs / max(1, passes) * 1e3:.2f} ms per pass)")
        return
    delay = args.delay if args.delay is not None else calibrate(e, data[:2 * rate], 1.0 / rate)
    secs, starved, fixes = stream(e, data, delay, progress_s=15)
    print(f"done: {secs:.1f} s on the board for {len(data) / 2 / rate:.1f} s of audio, "
          f"X/Y re-paired {fixes}x{', link starved ' + str(starved) + ' loops' if starved else ''}")


def main(argv=None) -> int:
    p = _parser()
    args = p.parse_args(argv)
    if not args.esp:
        p.error("--esp or $ESP_TESTBENCH_PORT required (no ESP32 board found)")
    rate = sample_rate(args.file)
    print(f"decoding {args.file} ({rate} Hz) ...", flush=True)
    data = flip(decode(args.file, args.start, args.seconds), args.flip_x, args.flip_y)
    print(f"  {len(data) // 2} points, {len(data) / 2 / rate:.1f} s, {len(data) / 1024:.0f} kB "
          f"-> {2 * rate / 1024:.0f} kB/s at 2 Mbaud", flush=True)
    e = Repl(args.esp)
    e.soft_reset()
    if args.upload:
        for f in ("siggen.py", "xyplay.py"):
            e.put(os.path.join(HERE, f))
    scope = orig = snap = None
    try:
        if args.scope:
            scope, orig = _scope_xy()
            if args.snap:
                snap = snapshots(scope, args.snap, args.snap_dir, args.snap_area)
        print(f"playing ({len(data) / 2 / rate:.0f} s) ...", flush=True)
        _play(e, data, rate, args)
        if snap:
            snap.join(timeout=30)
    finally:
        if scope:
            scope.command(":TIMebase:MODE MAIN")
            errs = scope.restore_state(orig)
            scope.close()
            print(f"scope restored{' with errors ' + str(errs) if errs else ''}")
        e.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
