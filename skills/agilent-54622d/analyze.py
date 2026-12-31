#!/usr/bin/env python3
"""Offline analysis of waveforms captured by ``scope.py capture`` (pure Python).

    analyze.py capture.csv                 # every channel column in the CSV
    analyze.py capture.csv -c CHAN1 --harmonics 40 --spectrum 8
    analyze.py capture.csv --json report.json

Per channel it reports:
  * DC / RMS / AC-RMS / min / max / peak-to-peak
  * fundamental frequency from interpolated mean-level crossings (much finer
    than one sample), number of whole periods in the record
  * harmonic amplitudes + phases over an integer number of periods, THD,
    residual (non-harmonic) RMS = noise + anything not locked to f0
  * for two-level (pulse/square) signals: top/base levels from a histogram,
    duty cycle, 10-90 % rise/fall time (only meaningful when the edge spans
    several samples - zoom the timebase for that)
  * strongest spectral peaks (Blackman-Harris FFT) - finds crosstalk / hum
  * ``--tone F`` amplitude of any frequency F (e.g. 50 Hz hum on a signal
    channel, or the other channel's frequency = crosstalk)

Limitations: the record is what the scope decimated for display (no
anti-alias filter), so content above fs/2 folds back.  Frequency resolution
of the FFT is ~1/record length; the crossing-based f0 is far better.
"""

from __future__ import annotations

import cmath
import csv
import json
import math
import sys


# ---------------------------------------------------------------------------
# I/O
# ---------------------------------------------------------------------------

def load_csv(path: str):
    with open(path, newline="", encoding="ascii") as f:
        rows = list(csv.reader(f))
    head, body = rows[0], rows[1:]
    cols = {h: [] for h in head}
    for r in body:
        for h, v in zip(head, r):
            cols[h].append(float(v) if v not in ("", "None") else None)
    return cols


# ---------------------------------------------------------------------------
# Basic helpers
# ---------------------------------------------------------------------------

def _clean(t, x):
    """Drop holes; return parallel lists."""
    pairs = [(ti, xi) for ti, xi in zip(t, x) if xi is not None and ti is not None]
    return [p[0] for p in pairs], [p[1] for p in pairs]


def stats(x):
    n = len(x)
    mean = sum(x) / n
    rms = math.sqrt(sum(v * v for v in x) / n)
    ac = math.sqrt(max(rms * rms - mean * mean, 0.0))
    return {"n": n, "mean": mean, "rms": rms, "ac_rms": ac,
            "min": min(x), "max": max(x), "vpp": max(x) - min(x)}


def crossings(t, x, level, hysteresis):
    """Interpolated rising and falling crossings of ``level`` with hysteresis."""
    rising, falling = [], []
    state = None  # 'lo' / 'hi'
    lo, hi = level - hysteresis, level + hysteresis
    for i in range(1, len(x)):
        if state is None:
            state = "hi" if x[i - 1] > level else "lo"
        if state == "lo" and x[i] >= hi:
            j = i  # walk back to the actual level crossing
            while j > 0 and x[j - 1] >= level:
                j -= 1
            if j > 0:
                a, b = x[j - 1], x[j]
                rising.append(t[j - 1] + (level - a) / (b - a) * (t[j] - t[j - 1]))
            state = "hi"
        elif state == "hi" and x[i] <= lo:
            j = i
            while j > 0 and x[j - 1] <= level:
                j -= 1
            if j > 0:
                a, b = x[j - 1], x[j]
                falling.append(t[j - 1] + (level - a) / (b - a) * (t[j] - t[j - 1]))
            state = "lo"
    return rising, falling


def _linfit(xs, ys):
    n = len(xs)
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((a - mx) ** 2 for a in xs)
    sxy = sum((a - mx) * (b - my) for a, b in zip(xs, ys))
    slope = sxy / sxx
    resid = [b - (my + slope * (a - mx)) for a, b in zip(xs, ys)]
    jitter = math.sqrt(sum(r * r for r in resid) / n)
    return slope, my - slope * mx, jitter


def fundamental(t, x, level=None, hyst_frac=0.1):
    """Period from a linear fit of rising-crossing times; None if < 2 edges."""
    s = stats(x)
    level = s["mean"] if level is None else level
    rising, falling = crossings(t, x, level, hyst_frac * s["vpp"] / 2)
    if len(rising) < 2:
        return None
    idx = list(range(len(rising)))
    period, t0, jitter = _linfit(idx, rising)
    return {"freq": 1.0 / period, "period": period, "t0": t0,
            "edges": len(rising), "edge_jitter_rms": jitter,
            "rising": rising, "falling": falling, "level": level}


# ---------------------------------------------------------------------------
# Spectral helpers
# ---------------------------------------------------------------------------

def harmonics(t, x, f0, kmax=30, t_ref=0.0):
    """Amplitude/phase of k*f0 over the largest whole number of periods.

    Phase is in degrees of a cosine referenced to ``t_ref`` (the trigger point
    when t_ref=0), per harmonic.
    """
    dt = (t[-1] - t[0]) / (len(t) - 1)
    span = t[-1] - t[0] + dt
    m = int(span * f0 + 1e-9)
    if m < 1:
        return None
    n = int(round(m / f0 / dt))
    n = min(n, len(x))
    tt, xx = t[:n], x[:n]
    fs = 1.0 / dt
    kmax = max(1, min(kmax, int((fs / 2) / f0 - 1e-9)))
    out = []
    for k in range(0, kmax + 1):
        w = 2 * math.pi * k * f0
        acc = sum(v * cmath.exp(-1j * w * (ti - t_ref)) for ti, v in zip(tt, xx))
        if k == 0:
            out.append({"k": 0, "freq": 0.0, "amp": (acc / n).real, "phase_deg": 0.0})
        else:
            c = 2 * acc / n
            out.append({"k": k, "freq": k * f0, "amp": abs(c),
                        "phase_deg": math.degrees(cmath.phase(c))})
    # residual after removing all fitted harmonics
    recon_sq = 0.0
    for i, (ti, v) in enumerate(zip(tt, xx)):
        r = out[0]["amp"]
        for h in out[1:]:
            r += h["amp"] * math.cos(2 * math.pi * h["freq"] * (ti - t_ref)
                                     + math.radians(h["phase_deg"]))
        recon_sq += (v - r) ** 2
    a1 = out[1]["amp"] if len(out) > 1 else 0.0
    thd = (math.sqrt(sum(h["amp"] ** 2 for h in out[2:])) / a1) if a1 > 0 else None
    return {"periods": m, "samples": n, "fs": fs, "list": out, "thd": thd,
            "residual_rms": math.sqrt(recon_sq / n)}


def _fft(a):
    """Recursive radix-2 FFT (len(a) must be a power of two)."""
    n = len(a)
    if n == 1:
        return list(a)
    even, odd = _fft(a[0::2]), _fft(a[1::2])
    out = [0j] * n
    for k in range(n // 2):
        tw = cmath.exp(-2j * math.pi * k / n) * odd[k]
        out[k] = even[k] + tw
        out[k + n // 2] = even[k] - tw
    return out


def spectrum_peaks(t, x, top=8, min_rel_db=-70.0):
    """Strongest local maxima of a Blackman-Harris windowed, zero-padded FFT.

    4-term Blackman-Harris: sidelobes < -92 dB (a Hann window's -31 dB
    sidelobes show up as fake "f0 +- 2.5 bins" lines), main lobe +-4 bins.
    Amplitudes are corrected for the window's coherent gain (sine peak volts).
    """
    n = len(x)
    dt = (t[-1] - t[0]) / (n - 1)
    mean = sum(x) / n
    a0, a1, a2, a3 = 0.35875, 0.48829, 0.14128, 0.01168
    win = [a0 - a1 * math.cos(2 * math.pi * i / (n - 1)) + a2 * math.cos(4 * math.pi * i / (n - 1))
           - a3 * math.cos(6 * math.pi * i / (n - 1)) for i in range(n)]
    cg = sum(win) / n
    nfft = 1
    while nfft < (4 if n <= 16384 else 2) * n:
        nfft *= 2
    buf = [(x[i] - mean) * win[i] for i in range(n)] + [0.0] * (nfft - n)
    spec = _fft(buf)
    half = nfft // 2
    mag = [2 * abs(spec[k]) / (n * cg) for k in range(half)]
    peaks = []
    for k in range(2, half - 1):
        if mag[k] > mag[k - 1] and mag[k] >= mag[k + 1]:
            # parabolic interpolation on dB for a finer frequency
            a, b, c = (20 * math.log10(max(m, 1e-15)) for m in (mag[k - 1], mag[k], mag[k + 1]))
            p = 0.5 * (a - c) / (a - 2 * b + c) if (a - 2 * b + c) != 0 else 0.0
            peaks.append(((k + p) / (nfft * dt), mag[k]))
    if not peaks:
        return []
    peaks.sort(key=lambda q: -q[1])
    ref = peaks[0][1]
    keep = []
    res = 1.0 / (n * dt)  # record resolution - merge peaks inside one main lobe
    for f, m in peaks:
        if 20 * math.log10(m / ref) < min_rel_db:
            break
        if all(abs(f - g) > 4.5 * res for g, _ in keep):
            keep.append((f, m))
        if len(keep) >= top:
            break
    return [{"freq": f, "amp": m, "rel_db": 20 * math.log10(m / ref)} for f, m in keep]


# ---------------------------------------------------------------------------
# Pulse / square helpers
# ---------------------------------------------------------------------------

def two_levels(x, bins=100):
    """Base/top from the two histogram modes of the lower/upper halves."""
    lo, hi = min(x), max(x)
    if hi <= lo:
        return None
    w = (hi - lo) / bins
    h = [0] * bins
    for v in x:
        h[min(int((v - lo) / w), bins - 1)] += 1
    mid = bins // 2
    kb = max(range(0, mid), key=lambda i: h[i])
    kt = max(range(mid, bins), key=lambda i: h[i])
    # bimodality: both modes should hold a decent share of samples
    share = (h[kb] + h[kt]) / len(x)
    base = sum(v for v in x if abs(v - (lo + (kb + 0.5) * w)) <= 2 * w)
    nb = sum(1 for v in x if abs(v - (lo + (kb + 0.5) * w)) <= 2 * w)
    top = sum(v for v in x if abs(v - (lo + (kt + 0.5) * w)) <= 2 * w)
    nt = sum(1 for v in x if abs(v - (lo + (kt + 0.5) * w)) <= 2 * w)
    return {"base": base / nb, "top": top / nt, "mode_share": share}


def _transitions(starts, ends, limit):
    """For each start, the first end after it (and before the next start)."""
    import bisect
    out = []
    for i, a in enumerate(starts):
        j = bisect.bisect_right(ends, a)
        if j < len(ends):
            b = ends[j]
            nxt = starts[i + 1] if i + 1 < len(starts) else float("inf")
            if b - a < limit and b < nxt:
                out.append(b - a)
    return out


def edge_times(t, x, base, top):
    """Mean 10-90 % rise and 90-10 % fall time over all complete edges."""
    amp = top - base
    l10, l90 = base + 0.1 * amp, base + 0.9 * amp
    r10, f10 = crossings(t, x, l10, 0.02 * amp)
    r90, f90 = crossings(t, x, l90, 0.02 * amp)
    limit = (t[-1] - t[0]) / 4
    rises = _transitions(r10, r90, limit)
    falls = _transitions(f90, f10, limit)
    avg = (lambda v: sum(v) / len(v) if v else None)
    return {"rise": avg(rises), "fall": avg(falls),
            "n_rise": len(rises), "n_fall": len(falls)}


def decimate(t, x, max_points):
    """Block-average down to <= max_points (crude anti-alias); returns (t, x, factor)."""
    k = -(-len(x) // max_points)
    if k <= 1:
        return t, x, 1
    n = len(x) // k
    return ([t[i * k + k // 2] for i in range(n)],
            [sum(x[i * k:(i + 1) * k]) / k for i in range(n)], k)


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

def _si(v, unit):
    if v is None:
        return "n/a"
    a = abs(v)
    for scale, pre in ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1, ""), (1e-3, "m"),
                       (1e-6, "u"), (1e-9, "n")):
        if a >= scale:
            return f"{v / scale:.4g} {pre}{unit}"
    return f"{v:.3g} {unit}"


def tone(t, x, freq):
    """Amplitude (sine peak) and phase of one frequency over whole periods."""
    dt = (t[-1] - t[0]) / (len(t) - 1)
    m = int((t[-1] - t[0] + dt) * freq + 1e-9)
    if m < 1:
        return None
    n = min(int(round(m / freq / dt)), len(x))
    mean = sum(x[:n]) / n
    acc = sum((v - mean) * cmath.exp(-2j * math.pi * freq * ti) for ti, v in zip(t[:n], x[:n]))
    c = 2 * acc / n
    return {"freq": freq, "amp": abs(c), "phase_deg": math.degrees(cmath.phase(c)), "periods": m}


def duty_cycle(t, x, base, top, period):
    mid = (base + top) / 2
    rising, falling = crossings(t, x, mid, 0.1 * (top - base))
    widths = []
    for a in rising:
        nxt = [b for b in falling if b > a]
        if nxt:
            widths.append(nxt[0] - a)
    return 100 * (sum(widths) / len(widths)) / period if widths else None


def analyze_channel(t, x, kmax=30, top=8, tones=(), max_points=65536):
    t, x = _clean(t, x)
    rep = {"stats": stats(x)}
    dt = (t[-1] - t[0]) / (len(t) - 1)
    rep["dt"] = dt
    rep["record"] = t[-1] - t[0] + dt
    # spectral parts are O(N*K) / O(N log N) in pure Python - work on a decimated copy
    ts, xs, rep["decimation"] = decimate(t, x, max_points)
    rep["spectrum"] = spectrum_peaks(ts, xs, top=top)
    f = fundamental(t, x, hyst_frac=0.2)
    if rep["spectrum"]:
        # Noise / coarse quantisation can split crossings; trust the FFT then.
        f_fft = rep["spectrum"][0]["freq"]
        if f is None or abs(f["freq"] - f_fft) > 2.0 / rep["record"]:
            f = {"freq": f_fft, "period": 1.0 / f_fft, "t0": None, "edges": 0,
                 "edge_jitter_rms": None, "level": None, "method": "fft"}
    if f:
        f.setdefault("method", "crossings")
        rep["fundamental"] = {k: v for k, v in f.items() if k not in ("rising", "falling")}
        h = harmonics(ts, xs, f["freq"], kmax=kmax)
        if h:
            rep["harmonics"] = h
        lv = two_levels(x)
        if lv and lv["mode_share"] > 0.5:
            lv["duty_pct"] = duty_cycle(t, x, lv["base"], lv["top"], f["period"])
            rep["levels"] = lv
            rep["edges"] = edge_times(t, x, lv["base"], lv["top"])
    rep["tones"] = [r for r in (tone(ts, xs, fr) for fr in tones) if r]
    return rep


def print_report(name, r, kshow=15):
    s = r["stats"]
    print(f"=== {name}  ({s['n']} pts, dt={_si(r['dt'], 's')}, record={_si(r['record'], 's')})")
    if r.get("decimation", 1) > 1:
        print(f"  (spectrum/harmonics on a {r['decimation']}x block-averaged copy)")
    print(f"  DC {_si(s['mean'], 'V')}   RMS {_si(s['rms'], 'V')}   AC-RMS {_si(s['ac_rms'], 'V')}")
    print(f"  min {_si(s['min'], 'V')}   max {_si(s['max'], 'V')}   Vpp {_si(s['vpp'], 'V')}")
    f = r.get("fundamental")
    if f and f["method"] == "fft":
        print(f"  f0 {f['freq']:.3f} Hz  (FFT peak - level crossings unreliable; "
              f"resolution ~{1 / r['record']:.3g} Hz, use :MEASure:COUNter? for precision)")
    elif f:
        print(f"  f0 {f['freq']:.5f} Hz  (T {_si(f['period'], 's')}, {f['edges']} rising edges, "
              f"edge jitter {_si(f['edge_jitter_rms'], 's')} rms)")
    if f and r["record"] * f["freq"] < 3:
        print(f"  !! only {r['record'] * f['freq']:.1f} periods in the record - slow the timebase")
    lv = r.get("levels")
    if lv:
        print(f"  two-level: base {_si(lv['base'], 'V')}  top {_si(lv['top'], 'V')}  "
              f"amplitude {_si(lv['top'] - lv['base'], 'V')}  duty {lv.get('duty_pct', float('nan')):.2f} %")
        e = r["edges"]
        print(f"  10-90 % rise {_si(e['rise'], 's')} (n={e['n_rise']})  fall {_si(e['fall'], 's')} "
              f"(n={e['n_fall']})" + ("   <-- edge < 3 samples: timebase too slow"
                                       if e['rise'] and e['rise'] < 3 * r['dt'] else ""))
    h = r.get("harmonics")
    if h:
        a1 = h["list"][1]["amp"] if len(h["list"]) > 1 else 0
        thd = f"{100 * h['thd']:.2f} %" if h["thd"] is not None else "n/a"
        print(f"  harmonics over {h['periods']} whole periods (fs {_si(h['fs'], 'Hz')}): "
              f"THD {thd}, residual {_si(h['residual_rms'], 'V')} rms")
        for e in h["list"][1:kshow + 1]:
            rel = 20 * math.log10(e["amp"] / a1) if a1 and e["amp"] > 0 else float("-inf")
            print(f"    H{e['k']:<3d} {e['freq']:10.3f} Hz  {_si(e['amp'], 'V'):>10s} pk  "
                  f"{rel:7.1f} dBc  {e['phase_deg']:7.1f} deg")
    if r.get("spectrum"):
        print("  strongest spectral peaks (Blackman-Harris FFT, sine-peak volts):")
        for p in r["spectrum"]:
            print(f"    {p['freq']:10.2f} Hz  {_si(p['amp'], 'V'):>10s}  {p['rel_db']:6.1f} dB")
    for tn in r.get("tones", []):
        print(f"  tone {tn['freq']:.4g} Hz: {_si(tn['amp'], 'V')} pk "
              f"({_si(tn['amp'] / math.sqrt(2), 'V')} rms) over {tn['periods']} periods")


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("csv")
    p.add_argument("-c", "--channel", action="append", help="column(s) to analyze")
    p.add_argument("--harmonics", type=int, default=30, help="highest harmonic to fit")
    p.add_argument("--show", type=int, default=15, help="harmonics to print")
    p.add_argument("--spectrum", type=int, default=8, help="spectral peaks to print")
    p.add_argument("--tone", type=float, action="append", default=[],
                   help="also report the amplitude at this frequency [Hz] (repeatable)")
    p.add_argument("--json", help="also write the full report as JSON")
    args = p.parse_args(argv)

    cols = load_csv(args.csv)
    t = cols.pop("time_s")
    names = args.channel or list(cols)
    out = {}
    for name in names:
        out[name] = analyze_channel(t, cols[name], kmax=args.harmonics, top=args.spectrum,
                                    tones=args.tone)
        print_report(name, out[name], kshow=args.show)
    if args.json:
        with open(args.json, "w", encoding="utf-8") as f:
            json.dump(out, f, indent=2)
    return 0


if __name__ == "__main__":
    sys.exit(main())
