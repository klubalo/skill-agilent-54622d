#!/usr/bin/env python3
"""GPIB checks against the scope (N2757A, Utility -> I/O -> Controller = GPIB).

    python gpib_test.py [--pad N] [--pyvisa VENV_PYTHON]

Covers gpib488.py (NI-488.2 style API), gpib_usb.py underneath, scope.py's
GPIB transport and - with --pyvisa pointing at a Python that has pyvisa +
pyvisa-py - pyvisa through compat/.  No ESP needed; ``GET`` is checked with
whatever signal is on CH1 (reported, not failed, when nothing triggers).
Leaves *ESE/*SRE and the run state as found.
"""
from __future__ import annotations

import argparse
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
SKILL = os.path.dirname(HERE)
sys.path.insert(0, SKILL)

import gpib488 as ni  # noqa: E402

RESULTS = []


def report(name, ok, detail=""):
    RESULTS.append(bool(ok))
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""), flush=True)


def note(name, detail=""):
    print(f"INFO  {name}" + (f"  ({detail})" if detail else ""), flush=True)


def q(ud, text, n=4096):
    ni.ibwrt(ud, text.encode() + b"\n")
    return ni.ibrd(ud, n).decode("ascii", "replace").strip()


def errors(ud):
    out = []
    for _ in range(20):
        r = q(ud, ":SYSTem:ERRor?")
        if not r or r.startswith(("+0", "0")):
            break
        out.append(r)
    return out


def find_pad(args) -> int:
    if args.pad:
        return args.pad
    found = ni.FindLstn(0, range(1, 31))
    report("FindLstn finds the scope", len(found) >= 1, f"listeners {found}, ibsta {ni.ibsta:#06x}")
    for pad in found:
        ud = ni.ibdev(0, pad, 0, ni.T1s, 1, 0)
        if q(ud, "*IDN?").upper().startswith(("AGILENT", "HEWLETT", "KEYSIGHT")):
            ni.ibonl(ud, 0)
            return pad
        ni.ibonl(ud, 0)
    raise SystemExit("no scope found on the bus")


def t_basic(ud, pad):
    idn = q(ud, "*IDN?")
    report("*IDN? via ibwrt/ibrd, END + ibcnt", idn.startswith("AGILENT") and ni.ibsta & ni.END
           and ni.ibcnt == len(idn) + 1, idn)
    ni.ibwrt(ud, b"*IDN?\n")
    ni.ibconfig(ud, ni.IbcEOSchar, ord(","))
    ni.ibconfig(ud, ni.IbcEOSrd, 1)
    first = ni.ibrd(ud, 100)
    first_end = bool(ni.ibsta & ni.END)
    ni.ibconfig(ud, ni.IbcEOSrd, 0)
    rest = ni.ibrd(ud, 100)
    report("EOS: read stops at ',' with END, the rest follows",
           first.endswith(b",") and first_end and (first + rest).decode().strip() == idn,
           f"{first!r} + {rest[:20]!r}...")
    ni.ibeos(ud, ni.XEOS | ni.BIN | 0x0A)
    ni.ibwrt(ud, b"*CLS\n:SYSTem:ERRor?\n")  # two messages, EOI on each NL
    ni.ibeos(ud, 0)
    r = ni.ibrd(ud, 100).decode().strip()
    report("XEOS: EOI with every NL - two messages in one write", r.startswith(("+0", "0")), r)
    t0 = time.monotonic()
    ni.ibwrt(ud, b":SYSTem:ERRor\n")  # no '?': nothing to read
    data = ni.ibrd(ud, 10)
    dt = time.monotonic() - t0
    report("read with nothing to send: TIMO + EABO after ~T1s x1.45",
           not data and ni.ibsta & ni.TIMO and ni.iberr == ni.EABO and dt < 3.0, f"{dt:.2f} s")
    errs = errors(ud)
    report("... and the scope logged the unterminated query", any("-420" in e for e in errs)
           or not errs, str(errs))


def t_status(ud, pad):
    ese, sre = q(ud, "*ESE?"), q(ud, "*SRE?")
    try:
        ni.ibwrt(ud, b"*CLS\n")
        ni.ibwrt(ud, b"*IDN?\n")  # leave the reply unread: MAV
        time.sleep(0.1)
        stb = ni.ibrsp(ud)
        report("serial poll: MAV (bit 4) with a reply pending", stb >= 0 and stb & 0x10, f"stb {stb:#04x}")
        ni.ibrd(ud, 200)
        # bit 0 = TRG: a running scope sets it between the two polls (seen 0x10 -> 0x11)
        a, b = ni.AllSpoll(0, [pad]), ni.ReadStatusByte(0, pad)
        report("AllSpoll / ReadStatusByte agree", len(a) == 1 and a[0] & ~1 == b & ~1,
               f"{[hex(x) for x in a]} / {b:#04x}")
        ni.ibwrt(ud, b"*CLS;*ESE 1;*SRE 32\n")
        before = ni.TestSRQ(0)
        ni.ibwrt(ud, b"*OPC\n")
        ni.ibtmo(ud, ni.T3s)
        t0 = time.monotonic()
        sta = ni.ibwait(ud, ni.RQS | ni.TIMO)
        dt = time.monotonic() - t0
        stb = ni.ibrsp(ud)
        report("SRQ: *OPC -> ESB -> RQS; ibwait(RQS) and ibrsp bit 6",
               not before and sta & ni.RQS and stb & 0x40, f"{dt * 1000:.0f} ms, stb {stb:#04x}")
        ni.ibwrt(ud, b"*CLS\n")
        report("SRQ released after *CLS", not ni.TestSRQ(0))
        ni.ibwrt(ud, b"*OPC\n")
        report("WaitSRQ on the board", ni.WaitSRQ(0) and ni.FindRQS(0, [pad]) & 0x40)
        ni.ibwrt(ud, b"*CLS\n")
    finally:
        ni.ibwrt(ud, f"*SRE {sre};*ESE {ese}\n".encode())
        ni.ibtmo(ud, ni.T1s)


def t_control(ud, pad):
    running = int(q(ud, ":OPER?")) & 8
    try:
        ni.ibwrt(ud, b":STOP\n")
        time.sleep(0.3)
        q(ud, ":TER?")
        ni.ibtrg(ud)
        time.sleep(1.0)
        ter = q(ud, ":TER?")
        errs = errors(ud)
        if ter.strip("+") == "1":
            report("GET (ibtrg) makes one acquisition (DT1)", not errs, f":TER? {ter}")
        else:
            note("GET sent without error, no trigger seen (no signal on the trigger source?)",
                 f":TER? {ter}, errors {errs}")
    finally:
        ni.ibwrt(ud, b":RUN\n" if running else b":STOP\n")
    ni.ibeot(ud, 0)
    ni.ibwrt(ud, b":SYSTem:SETup #800001000" + bytes(10))  # no EOI: parser stays in the block
    ni.ibeot(ud, 1)
    ni.ibclr(ud)
    time.sleep(0.2)
    idn = q(ud, "*IDN?")
    report("device clear ends an unfinished binary block (RS-232 needs a power cycle)",
           idn.startswith("AGILENT"), idn)
    errors(ud)
    ni.SetRWLS(0, [pad])
    sta_rwls = ni.ibsta
    ni.EnableLocal(0, [pad])
    ni.EnableRemote(0)
    report("SetRWLS / EnableLocal / EnableRemote", not (sta_rwls | ni.ibsta) & ni.ERR)
    report("ibln: scope present, an empty address not", ni.ibln(0, pad) and not ni.ibln(0, 30 if pad != 30 else 29))


def t_speed(ud, pad):
    ni.ibwrt(ud, b":WAVeform:SOURce CHANnel1;:WAVeform:FORMat BYTE;:WAVeform:POINts 2000\n")
    ni.ibwrt(ud, b":WAVeform:DATA?\n")
    t0 = time.monotonic()
    data = bytearray()
    while True:
        data += ni.ibrd(ud, 0x10000)
        if ni.ibsta & (ni.END | ni.ERR):
            break
    dt = time.monotonic() - t0
    n = int(data[2:2 + int(data[1:2])]) if data[:1] == b"#" else -1
    report(":WAVeform:DATA? block complete", n > 0 and len(data) == 2 + int(data[1:2]) + n + 1,
           f"{len(data)} bytes in {dt:.2f} s = {len(data) / dt / 1000:.0f} kB/s")


def t_scope_py(pad):
    from scope import Scope
    with Scope.connect(f"gpib:{pad}") as s:
        idn = s.idn()
        blk = s.learn()
        errs = s.errors()
    report("scope.py over GPIB: idn, *LRN? block", idn.startswith("AGILENT") and len(blk) > 1000
           and not errs, f"{len(blk)} B, errors {errs}")


def t_pyvisa(pad, python):
    code = ("import pyvisa; rm = pyvisa.ResourceManager('@py'); "
            f"r = [x for x in rm.list_resources() if x.startswith('GPIB')]; print(r); "
            f"i = rm.open_resource('GPIB0::{pad}::INSTR'); i.timeout = 3000; "
            "print(i.query('*IDN?').strip()); print(i.read_stb()); i.clear(); i.close()")
    env = dict(os.environ, PYTHONPATH=os.path.join(SKILL, "compat"))
    p = subprocess.run([python, "-W", "ignore", "-c", code], capture_output=True, text=True,
                       env=env, timeout=120)
    out = p.stdout.strip().splitlines()
    ok = p.returncode == 0 and len(out) >= 2 and f"GPIB0::{pad}::INSTR" in out[0] \
        and out[1].startswith("AGILENT")
    report("pyvisa-py through compat/ (list_resources, query, read_stb, clear)", ok,
           " | ".join(out[:3]) or p.stderr.strip()[-200:])


def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--pad", type=int, help="scope GPIB address (default: search)")
    p.add_argument("--pyvisa", help="Python with pyvisa + pyvisa-py installed")
    args = p.parse_args()
    t0 = time.monotonic()
    pad = find_pad(args)
    ud = ni.ibdev(0, pad, 0, ni.T1s, 1, 0)
    for test in (t_basic, t_status, t_control, t_speed):
        try:
            test(ud, pad)
        except Exception as exc:  # keep going
            report(f"{test.__name__} (crashed)", False, repr(exc))
            ni.ibclr(ud)
    ni.ibonl(ud, 0)
    ni.ibonl(0, 0)  # free the adapter for scope.py / pyvisa
    try:
        t_scope_py(pad)
    except Exception as exc:  # noqa: BLE001
        report("scope.py over GPIB (crashed)", False, repr(exc))
    if args.pyvisa:
        t_pyvisa(pad, args.pyvisa)
    print(f"{sum(RESULTS)}/{len(RESULTS)} passed in {time.monotonic() - t0:.0f} s")
    return 0 if all(RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
