#!/usr/bin/env python3
"""NI-488.2 style API over the NI GPIB-USB-HS adapter - no NI software.

The NI-488.2 calls (``ibdev``, ``ibwrt``, ``ibrd``, ``ibwait``, ``ibconfig``
...) and the IEEE 488.2 routines (``Send``, ``Receive``, ``FindLstn``,
``AllSpoll`` ...) with NI's names, constants and status model, on top of
``gpib_usb.py`` (pyusb, Windows and Linux).  Each call updates the module
variables ``ibsta``, ``iberr``, ``ibcnt`` - read them as ``gpib488.ibsta``
(``from gpib488 import ibsta`` copies the value once); ``ThreadIbsta()``,
``ThreadIberr()``, ``ThreadIbcnt()`` give the calling thread's values.

Kept Pythonic:
* calls that produce data return it: ``ibrd`` -> bytes, ``ibrsp`` -> status
  byte, ``ibask`` -> value, ``ibln`` -> bool, ``iblines`` -> line word,
  ``Receive`` -> bytes, ``ReadStatusByte`` -> int, ``FindLstn`` -> list,
  ``AllSpoll`` -> list, ``FindRQS`` -> status byte (``ibcnt`` = list index);
  ``ibdev``/``ibfind`` return the descriptor or -1.  All other calls return
  ``ibsta``.  ``ibconfig`` and the aliases (``ibtmo`` ...) leave the previous
  value in ``iberr``, as NI does.
* errors set ERR in ``ibsta`` and the code in ``iberr``; nothing raises
  (``compat/gpib.py`` is the linux-gpib style layer that raises GpibError).
* 488.2 address lists are lists of ints (``pad``, ``MakeAddr(pad, sad)``);
  a trailing ``NOADDR`` is accepted.

Boards: board n = the n-th attached adapter by serial number
(``GPIB488_BOARDS=SN0,SN1`` fixes the order).  Board descriptors are the
board numbers 0..15, as in linux-gpib.  An adapter opens on first use - IFC
and REN, it becomes system controller and CIC at address 0 - and closes
(REN off) at exit or ``ibonl(board, 0)``.  One process owns an adapter.

Not supported (``iberr`` = ECAP): parallel poll (``ibppc``, ``ibrpp``,
``PPoll*``), secondary addresses, the adapter as a device of another
controller (``ibrsv``, ``ibist``, ``ibpct``, ``PassControl``), shadow
handshake, DMA, event notification.  ``ibrda``/``ibwrta``/``ibcmda`` run
synchronously.  SRQ is watched by polling the SRQ line (2 ms).
"""
from __future__ import annotations

import atexit
import functools
import os
import sys
import threading
import time
from collections import deque

_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import gpib_usb as _usb  # noqa: E402

__version__ = "1.0"

# --------------------------------------------------------------- constants
# ibsta bits
DCAS, DTAS, LACS, TACS, ATN, CIC, REM, LOK = 0x1, 0x2, 0x4, 0x8, 0x10, 0x20, 0x40, 0x80
CMPL, EVENT, SPOLL, RQS, SRQI, END, TIMO, ERR = (
    0x100, 0x200, 0x400, 0x800, 0x1000, 0x2000, 0x4000, 0x8000)
# iberr codes
EDVR, ECIC, ENOL, EADR, EARG, ESAC, EABO, ENEB, EDMA = 0, 1, 2, 3, 4, 5, 6, 7, 8
EOIP, ECAP, EFSO, EBUS, ESTB, ESRQ, ETAB = 10, 11, 12, 14, 15, 16, 20
ELCK, EARM, EHDL, EWIP, ERST, EPWR = 21, 22, 23, 26, 27, 28
ERRORS = {EDVR: "system error", ECIC: "not CIC", ENOL: "no listener",
          EADR: "CIC and not addressed before I/O", EARG: "bad argument",
          ESAC: "not system controller", EABO: "I/O aborted (timeout)",
          ENEB: "GPIB board not present / offline", EDMA: "DMA error",
          EOIP: "I/O in progress", ECAP: "not capable", EFSO: "file system error",
          EBUS: "bus error", ESTB: "serial poll bytes lost", ESRQ: "SRQ stuck on",
          ETAB: "table problem", ELCK: "interface locked", EARM: "failed to rearm",
          EHDL: "invalid handle", EWIP: "wait in progress", ERST: "reset",
          EPWR: "interface lost power"}
# timeouts
(TNONE, T10us, T30us, T100us, T300us, T1ms, T3ms, T10ms, T30ms, T100ms, T300ms,
 T1s, T3s, T10s, T30s, T100s, T300s, T1000s) = range(18)
TIMEOUT_SECONDS = (0.0, 10e-6, 30e-6, 100e-6, 300e-6, 1e-3, 3e-3, 10e-3, 30e-3, 0.1,
                   0.3, 1.0, 3.0, 10.0, 30.0, 100.0, 300.0, 1000.0)
# EOS modes (or-ed with the EOS byte), Send/Receive end modes
REOS, XEOS, BIN = 0x400, 0x800, 0x1000
NULLend, NLend, DABend, STOPend = 0, 1, 2, 0x100
NOADDR = 0xFFFF
NO_SAD, ALL_SAD = 0, -1
# iblines bits
(ValidDAV, ValidNDAC, ValidNRFD, ValidIFC, ValidREN, ValidSRQ, ValidATN, ValidEOI) = (
    0x1, 0x2, 0x4, 0x8, 0x10, 0x20, 0x40, 0x80)
(BusDAV, BusNDAC, BusNRFD, BusIFC, BusREN, BusSRQ, BusATN, BusEOI) = (
    0x100, 0x200, 0x400, 0x800, 0x1000, 0x2000, 0x4000, 0x8000)
_LINE_BITS = {"DAV": BusDAV, "NDAC": BusNDAC, "NRFD": BusNRFD, "IFC": BusIFC,
              "REN": BusREN, "SRQ": BusSRQ, "ATN": BusATN, "EOI": BusEOI}
# ibconfig / ibask options (Iba* = same numbers)
IbcPAD, IbcSAD, IbcTMO, IbcEOT, IbcPPC, IbcREADDR, IbcAUTOPOLL = 1, 2, 3, 4, 5, 6, 7
IbcCICPROT, IbcIRQ, IbcSC, IbcSRE, IbcEOSrd, IbcEOSwrt, IbcEOScmp = 8, 9, 0xA, 0xB, 0xC, 0xD, 0xE
IbcEOSchar, IbcPP2, IbcTIMING, IbcDMA, IbcReadAdjust, IbcWriteAdjust = 0xF, 0x10, 0x11, 0x12, 0x13, 0x14
IbcEventQueue, IbcSPollBit, IbcSendLLO, IbcSPollTime, IbcPPollTime = 0x15, 0x16, 0x17, 0x18, 0x19
IbcEndBitIsNormal, IbcUnAddr, IbcHSCableLength, IbcIst, IbcRsv, IbcBNA = (
    0x1A, 0x1B, 0x1F, 0x20, 0x21, 0x200)
for _n, _v in list(globals().items()):
    if _n.startswith("Ibc"):
        globals()["Iba" + _n[3:]] = _v
IbcSpollBit = IbaSpollBit = IbcSPollBit  # noqa: F821 - NI spells it both ways
# GPIB command bytes
GTL, SDC, PPC, GET, TCT, LLO, DCL, PPU, SPE, SPD, UNL, UNT = (
    0x01, 0x04, 0x05, 0x08, 0x09, 0x11, 0x14, 0x15, 0x18, 0x19, 0x3F, 0x5F)


def MLA(pad: int) -> int:
    return 0x20 | pad


def MTA(pad: int) -> int:
    return 0x40 | pad


def MSA(sad: int) -> int:
    return 0x60 | sad


def MakeAddr(pad: int, sad: int = 0) -> int:
    return (pad & 0xFF) | ((sad & 0xFF) << 8)


def GetPAD(addr: int) -> int:
    return addr & 0xFF


def GetSAD(addr: int) -> int:
    return (addr >> 8) & 0xFF


# ------------------------------------------------------------ status model
ibsta = 0
iberr = 0
ibcnt = 0
ibcntl = 0
_tls = threading.local()


def ThreadIbsta() -> int:
    return getattr(_tls, "ibsta", 0)


def ThreadIberr() -> int:
    return getattr(_tls, "iberr", 0)


def ThreadIbcnt() -> int:
    return getattr(_tls, "ibcnt", 0)


ThreadIbcntl = ThreadIbcnt


def _set(sta: int, err: int | None = None, cnt: int | None = None) -> int:
    global ibsta, iberr, ibcnt, ibcntl
    if err is not None:
        iberr = _tls.iberr = err
    if cnt is not None:
        ibcnt = ibcntl = _tls.ibcnt = cnt
    ibsta = _tls.ibsta = sta
    return sta


class _Fail(Exception):
    """Ends an API call with ERR (or, ``err=None``, with a plain status)."""

    def __init__(self, err: int | None, sta: int = 0, cnt: int | None = None, ret=None) -> None:
        super().__init__(err)
        self.err, self.sta, self.cnt, self.ret = err, sta, cnt, ret


_USB_ERR = {10: (TIMO, EABO), 1: (0, EABO), 5: (0, ENOL), 8: (0, ENOL),
            3: (0, EADR), 2: (0, EADR), 4: (0, EARG)}


def _usb_fail(exc: Exception, sta: int = 0, cnt: int | None = None, ret=None) -> _Fail:
    bits, err = _USB_ERR.get(getattr(exc, "code", None), (0, EDVR))
    return _Fail(err, sta | bits | CMPL, cnt, ret)


def _api(default=None):
    """Turn _Fail / adapter errors into ibsta/iberr; ``default(fail)`` makes
    the return value of a failed data call (ibsta otherwise)."""
    def deco(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except _Fail as exc:
                fail = exc
            except _usb.GpibError as exc:
                fail = _usb_fail(exc)
            sta = _set(fail.sta | (ERR if fail.err is not None else 0), fail.err, fail.cnt)
            if default is None:
                return sta
            return default(fail) if callable(default) else default
        return wrapper
    return deco


# ------------------------------------------------------- boards and devices
_adapter_factory = None  # tests: callable(board_index, pad, timeout) -> adapter


def _board_serials() -> list:
    env = os.environ.get("GPIB488_BOARDS")
    if env:
        return [s.strip() for s in env.split(",") if s.strip()]
    try:
        return sorted(a["serial"] or "" for a in _usb.list_adapters())
    except Exception:  # noqa: BLE001 - no pyusb / libusb
        return []


class _Board:
    def __init__(self, index: int) -> None:
        self.index = index
        self.lock = threading.RLock()
        self.g = None
        self.cfg = {IbcPAD: 0, IbcSAD: 0, IbcTMO: T10s, IbcEOT: 1, IbcEOSrd: 0,
                    IbcEOSwrt: 0, IbcEOScmp: 0, IbcEOSchar: 0, IbcSC: 1, IbcSRE: 1,
                    IbcTIMING: 2, IbcAUTOPOLL: 0, IbcCICPROT: 0, IbcIRQ: 0, IbcPP2: 0,
                    IbcDMA: 0, IbcReadAdjust: 0, IbcWriteAdjust: 0, IbcEventQueue: 0,
                    IbcSPollBit: 0, IbcSendLLO: 0, IbcPPollTime: 0, IbcEndBitIsNormal: 1,
                    IbcHSCableLength: 0, IbcIst: 0, IbcRsv: 0}
        self.read_from: int | None = None  # device left talking by an unfinished read
        self.gts_pending = False  # ibgts deferred until the next operation

    def adapter(self):
        if self.g is None:
            if _adapter_factory is not None:
                self.g = _adapter_factory(self.index, self.cfg[IbcPAD], 10.0)
            else:
                serials = _board_serials()
                if self.index >= len(serials):
                    raise _Fail(ENEB)
                try:
                    self.g = _usb.NiUsbGpib(serials[self.index] or None, timeout=10.0,
                                            pad=self.cfg[IbcPAD])
                except _usb.GpibError as exc:
                    raise _Fail(ENEB) from exc
            self.read_from = None
            self.gts_pending = False
        return self.g

    def close(self) -> None:
        if self.g is not None:
            try:
                self.g.close()
            finally:
                self.g = None

    def sta(self) -> int:
        """Board status bits of the last adapter reply."""
        g = self.g
        return (g.ibsta & (CIC | ATN | REM | LOK | TACS | LACS | SRQI)) if g else 0


class _Device:
    def __init__(self, board: _Board, pad: int, tmo: int, eot: int, eos: int) -> None:
        self.board, self.pad = board, pad
        self.cfg = {IbcPAD: pad, IbcSAD: 0, IbcTMO: tmo, IbcEOT: 1 if eot else 0,
                    IbcEOSrd: 1 if eos & REOS else 0, IbcEOSwrt: 1 if eos & XEOS else 0,
                    IbcEOScmp: 1 if eos & BIN else 0, IbcEOSchar: eos & 0xFF,
                    IbcREADDR: 0, IbcUnAddr: 0, IbcSPollTime: T1s, IbcReadAdjust: 0,
                    IbcWriteAdjust: 0, IbcEndBitIsNormal: 1, IbcBNA: board.index}
        self.stb_queue: deque = deque()  # status bytes taken by ibwait(RQS)
        self.last_end = False


_boards: dict = {}
_devices: dict = {}
_table_lock = threading.Lock()
_next_ud = [32]  # 0..15 are boards


def _board(index: int) -> _Board:
    if not 0 <= index <= 15:
        raise _Fail(EARG)
    with _table_lock:
        if index not in _boards:
            _boards[index] = _Board(index)
        return _boards[index]


def _lookup(ud: int):
    """(board, device or None) of a descriptor; a board descriptor needs its
    adapter (ENEB otherwise - pyvisa-py finds boards by ibask)."""
    if 0 <= ud <= 15:
        b = _board(ud)
        with b.lock:
            b.adapter()
        return b, None
    dev = _devices.get(ud)
    if dev is None:
        raise _Fail(EHDL)
    return dev.board, dev


@atexit.register
def _close_all() -> None:
    for b in list(_boards.values()):
        try:
            b.close()
        except Exception:  # noqa: BLE001 - leaving anyway
            pass


def _tmo(seconds_code: int) -> float:
    return TIMEOUT_SECONDS[seconds_code]


def _eos_of(cfg: dict):
    """(eos byte or None for reads, 8-bit compare, eos byte or None for writes)."""
    char = cfg[IbcEOSchar] & 0xFF
    return (char if cfg[IbcEOSrd] else None, bool(cfg[IbcEOScmp]),
            char if cfg[IbcEOSwrt] else None)


def _addrs(lst) -> list:
    out = []
    for a in lst or ():
        if a == NOADDR:
            break
        if GetSAD(a):
            raise _Fail(ECAP)  # secondary addresses are not supported
        if not 0 <= GetPAD(a) <= 30:
            raise _Fail(EARG)
        out.append(GetPAD(a))
    return out


# ----------------------------------------------------- shared I/O helpers
def _cmd(b: _Board, data: bytes) -> None:
    g = b.adapter()
    g.take_control()
    b.read_from = None
    b.gts_pending = False
    g.command(bytes(data))


def _address(b: _Board, listeners, talker) -> None:
    """Address listeners (+ talker) and leave ATN asserted: GTS follows in
    ``_standby`` before a read; a write releases ATN itself (on this adapter
    GTS ends the board's talker state - write would fail with EADR)."""
    seq = [UNL] + [MLA(p) for p in listeners]
    if talker is not None:
        seq.append(MTA(talker))
    _cmd(b, bytes(seq))


def _standby(b: _Board) -> None:
    """Release ATN now (before a read, a listener check, a wait)."""
    b.adapter().standby()
    b.gts_pending = False


def _write_data(b: _Board, data: bytes, eot: bool, xeos, eos8: bool) -> int:
    """Board write honouring EOT and XEOS (EOI with every EOS byte)."""
    g = b.adapter()
    chunks = [data]
    if xeos is not None:
        mask = 0xFF if eos8 else 0x7F
        chunks, start = [], 0
        for i, byte in enumerate(data):
            if (byte & mask) == (xeos & mask):
                chunks.append(data[start:i + 1])
                start = i + 1
        if start < len(data) or not chunks:
            chunks.append(data[start:])
    sent = 0
    for n, chunk in enumerate(chunks):
        last = n == len(chunks) - 1
        eoi = eot if last else True
        if not chunk:
            continue
        try:
            g.write(chunk, eoi)
        except _usb.GpibError as exc:
            raise _usb_fail(exc, cnt=sent + exc.count) from exc
        sent += len(chunk)
    return sent


def _read_data(b: _Board, count: int, eos, eos8: bool):
    """Board read: up to ``count`` bytes, END at EOI/EOS.  -> (data, end)."""
    g = b.adapter()
    out = bytearray()
    end = False
    while len(out) < count and not end:
        try:
            data, end = g.read(min(count - len(out), 0xFFFF), eos=eos, eos_8bit=eos8)
        except _usb.GpibError as exc:
            out += exc.data
            raise _usb_fail(exc, sta=b.sta(), cnt=len(out), ret=bytes(out)) from exc
        out += data
    return bytes(out), end


def _dev_write(dev: _Device, data: bytes) -> int:
    b, cfg = dev.board, dev.cfg
    g = b.adapter()
    g.timeout = _tmo(cfg[IbcTMO])
    _address(b, [dev.pad], g.pad)
    _, eos8, xeos = _eos_of(cfg)
    sent = _write_data(b, data, bool(cfg[IbcEOT]), xeos, eos8)
    if cfg[IbcUnAddr]:
        _cmd(b, bytes((UNT, UNL)))
    return sent


def _dev_read(dev: _Device, count: int):
    b, cfg = dev.board, dev.cfg
    g = b.adapter()
    g.timeout = _tmo(cfg[IbcTMO])
    if cfg[IbcREADDR] or b.read_from != dev.pad:
        _address(b, [g.pad], dev.pad)
        _standby(b)
    b.read_from = dev.pad
    eos, eos8, _ = _eos_of(cfg)
    try:
        data, end = _read_data(b, count, eos, eos8)
    except _Fail:
        b.read_from = None
        raise
    if end:
        b.read_from = None
        if cfg[IbcUnAddr]:
            _cmd(b, bytes((UNT, UNL)))
    dev.last_end = end
    return data, end


def _spoll(b: _Board, pad: int, tmo_code: int) -> int:
    g = b.adapter()
    g.timeout = _tmo(tmo_code)
    b.read_from = None
    b.gts_pending = False  # serial_poll() asserts ATN itself
    stb = g.serial_poll(pad)
    if stb < 0:
        raise _Fail(EABO, TIMO | CMPL)
    return stb


def _status(b: _Board) -> int:
    return b.adapter().status() & (CIC | ATN | REM | LOK | TACS | LACS | SRQI) | CMPL


# --------------------------------------------------------- NI-488 calls
@_api(default=-1)
def ibdev(board: int, pad: int, sad: int = NO_SAD, tmo: int = T10s, eot: int = 1,
          eos: int = 0) -> int:
    """Open a device descriptor (talks to the adapter: ENEB if none)."""
    if not (0 <= pad <= 30 and 0 <= tmo <= T1000s):
        raise _Fail(EARG)
    if sad not in (NO_SAD, 0):
        raise _Fail(ECAP)
    b = _board(board)
    with b.lock:
        b.adapter()
        with _table_lock:
            ud = _next_ud[0]
            _next_ud[0] += 1
            _devices[ud] = _Device(b, pad, tmo, eot, eos)
        _set(b.sta() | CMPL)
        return ud


@_api(default=-1)
def ibfind(name: str) -> int:
    """``gpib0`` .. ``gpib15`` -> board descriptor; ``devN`` -> device at
    address N on board 0 (convention of this module, not NI's MAX names)."""
    low = name.strip().lower()
    if low.startswith("gpib") and low[4:].isdigit():
        b = _board(int(low[4:]))
        with b.lock:
            b.adapter()
            _set(b.sta() | CMPL)
        return b.index
    if low.startswith("dev") and low[3:].isdigit():
        ud = ibdev(0, int(low[3:]), NO_SAD, T10s, 1, 0)
        if ud < 0:
            raise _Fail(iberr, ibsta & ~ERR)
        return ud
    raise _Fail(EARG)


ibfindA = ibfindW = ibfind


@_api()
def ibonl(ud: int, v: int) -> int:
    """v=0: close the descriptor (a board: close the adapter); v=1: reset it."""
    b, dev = _lookup(ud)
    with b.lock:
        if dev is not None:
            if v:
                dev.stb_queue.clear()
                return _set(b.sta() | CMPL)
            with _table_lock:
                _devices.pop(ud, None)
            return _set(b.sta() | CMPL)
        b.close()
        if v:
            b.adapter()
        return _set(b.sta() | CMPL)


@_api()
def ibclr(ud: int) -> int:
    """Selected Device Clear."""
    b, dev = _lookup(ud)
    if dev is None:
        raise _Fail(EARG)
    with b.lock:
        b.adapter().timeout = _tmo(dev.cfg[IbcTMO])
        _cmd(b, bytes((UNL, MLA(dev.pad), SDC)))
        dev.stb_queue.clear()
        return _set(b.sta() | CMPL)


@_api()
def ibtrg(ud: int) -> int:
    """Group Execute Trigger to the device."""
    b, dev = _lookup(ud)
    if dev is None:
        raise _Fail(EARG)
    with b.lock:
        b.adapter().timeout = _tmo(dev.cfg[IbcTMO])
        _cmd(b, bytes((UNL, MLA(dev.pad), GET)))
        return _set(b.sta() | CMPL)


@_api()
def ibloc(ud: int) -> int:
    """Device: Go To Local.  Board: nothing to do as system controller."""
    b, dev = _lookup(ud)
    with b.lock:
        b.adapter()
        if dev is not None:
            _cmd(b, bytes((UNL, MLA(dev.pad), GTL)))
        return _set(b.sta() | CMPL)


@_api()
def ibwrt(ud: int, data) -> int:
    """Write ``data`` (bytes or str) - device: addressed, board: as is."""
    if isinstance(data, str):
        data = data.encode("latin-1")
    b, dev = _lookup(ud)
    with b.lock:
        if dev is not None:
            sent = _dev_write(dev, bytes(data))
        else:
            g = b.adapter()
            g.timeout = _tmo(b.cfg[IbcTMO])
            _, eos8, xeos = _eos_of(b.cfg)
            sent = _write_data(b, bytes(data), bool(b.cfg[IbcEOT]), xeos, eos8)
        return _set(b.sta() | CMPL, cnt=sent)


ibwrta = ibwrt  # synchronous


@_api(default=lambda f: f.ret if f.ret is not None else b"")
def ibrd(ud: int, count: int = 512) -> bytes:
    """Read up to ``count`` bytes; END in ibsta when EOI/EOS ended it."""
    if count < 0:
        raise _Fail(EARG)
    b, dev = _lookup(ud)
    with b.lock:
        if dev is not None:
            data, end = _dev_read(dev, count)
        else:
            g = b.adapter()
            g.timeout = _tmo(b.cfg[IbcTMO])
            if b.gts_pending:
                _standby(b)
            eos, eos8, _ = _eos_of(b.cfg)
            data, end = _read_data(b, count, eos, eos8)
        _set(b.sta() | CMPL | (END if end else 0), cnt=len(data))
        return data


ibrda = ibrd  # synchronous


@_api()
def ibwrtf(ud: int, filename: str) -> int:
    try:
        with open(filename, "rb") as f:
            data = f.read()
    except OSError as exc:
        raise _Fail(EFSO, cnt=exc.errno or 0) from exc
    return ibwrt(ud, data)


@_api()
def ibrdf(ud: int, filename: str) -> int:
    """Read until END into ``filename``."""
    out = bytearray()
    while True:
        out += ibrd(ud, 0xFFFF)
        sta = ibsta
        if sta & (ERR | END):
            break
    try:
        with open(filename, "wb") as f:
            f.write(out)
    except OSError as exc:
        raise _Fail(EFSO, cnt=exc.errno or 0) from exc
    return _set(sta, cnt=len(out))


@_api(default=-1)
def ibrsp(ud: int) -> int:
    """Serial poll the device; a byte ibwait(RQS) already took comes first."""
    b, dev = _lookup(ud)
    if dev is None:
        raise _Fail(EARG)
    with b.lock:
        if dev.stb_queue:
            stb = dev.stb_queue.popleft()
        else:
            stb = _spoll(b, dev.pad, dev.cfg[IbcSPollTime])
        _set(b.sta() | CMPL | (RQS if dev.stb_queue else 0), cnt=1)
        return stb


@_api()
def ibwait(ud: int, mask: int) -> int:
    """Wait for any ibsta bit in ``mask`` (TIMO in the mask = give up after
    the descriptor's timeout).  Devices: RQS (serial polls the device when
    SRQ is asserted), END, CMPL.  Boards: SRQI, CIC, ATN, TACS, LACS, REM,
    LOK, CMPL.  mask 0 = just report the status."""
    b, dev = _lookup(ud)
    allowed = (TIMO | END | RQS | CMPL) if dev else (
        TIMO | END | SRQI | CIC | ATN | TACS | LACS | REM | LOK | CMPL | DTAS | DCAS)
    if mask & ~allowed:
        raise _Fail(EARG)
    cfg = dev.cfg if dev else b.cfg
    limit = _tmo(cfg[IbcTMO]) if mask & TIMO and cfg[IbcTMO] else None
    deadline = None if limit is None else time.monotonic() + limit
    if dev is None and b.gts_pending:
        with b.lock:
            _standby(b)
    while True:
        with b.lock:
            sta = _status(b)
            if dev is not None:
                sta &= ~SRQI
                if mask & RQS and not dev.stb_queue and b.adapter().lines()["SRQ"]:
                    stb = _spoll(b, dev.pad, dev.cfg[IbcSPollTime])
                    if stb & 0x40:
                        dev.stb_queue.append(stb)
                sta |= (RQS if dev.stb_queue else 0) | (END if dev.last_end else 0)
        if not mask or sta & mask & ~TIMO:
            return _set(sta)
        if deadline is not None and time.monotonic() >= deadline:
            return _set(sta | TIMO)
        time.sleep(0.002)


@_api(default=False)
def ibln(ud: int, pad: int, sad: int = NO_SAD) -> bool:
    """Is a listener at ``pad``?  (``sad`` other than NO_SAD/ALL_SAD: ECAP)"""
    if not 0 <= pad <= 30:
        raise _Fail(EARG)
    if sad not in (NO_SAD, ALL_SAD):
        raise _Fail(ECAP)
    b, _ = _lookup(ud)
    with b.lock:
        g = b.adapter()
        b.read_from = None
        b.gts_pending = False  # listener() asserts ATN itself
        present = pad != g.pad and g.listener(pad)
        _set(b.sta() | CMPL)
        return bool(present)


@_api(default=0)
def iblines(ud: int) -> int:
    """ValidXXX | BusXXX word of the control lines."""
    b, _ = _lookup(ud)
    with b.lock:
        if b.gts_pending:
            _standby(b)
        lines = b.adapter().lines()
        word = 0xFF
        for name, bit in _LINE_BITS.items():
            if lines.get(name):
                word |= bit
        _set(b.sta() | CMPL)
        return word


@_api()
def ibcmd(ud: int, cmd) -> int:
    """Send command bytes with ATN (board descriptor)."""
    if isinstance(cmd, int):
        cmd = bytes((cmd,))
    elif isinstance(cmd, str):
        cmd = cmd.encode("latin-1")
    b, dev = _lookup(ud)
    if dev is not None:
        raise _Fail(EARG)
    with b.lock:
        b.adapter().timeout = _tmo(b.cfg[IbcTMO])
        try:
            _cmd(b, bytes(cmd))
        except _usb.GpibError as exc:
            raise _usb_fail(exc, cnt=exc.count) from exc
        return _set(b.sta() | CMPL, cnt=len(cmd))


ibcmda = ibcmd  # synchronous


@_api()
def ibcac(ud: int, synchronous: int = 1) -> int:
    """Take control (assert ATN)."""
    b, dev = _lookup(ud)
    if dev is not None:
        raise _Fail(EARG)
    with b.lock:
        b.adapter().take_control()
        b.read_from = None
        b.gts_pending = False
        return _set(b.sta() | CMPL)


@_api()
def ibgts(ud: int, shadow: int = 0) -> int:
    """Go to standby (release ATN).  Shadow handshake: ECAP."""
    b, dev = _lookup(ud)
    if dev is not None:
        raise _Fail(EARG)
    if shadow:
        raise _Fail(ECAP)
    with b.lock:
        # Deferred: a following ibwrt releases ATN itself (a real GTS would end
        # the adapter's talker state); anything else runs the GTS first.
        b.gts_pending = True
        return _set((b.sta() & ~ATN) | CMPL)


@_api()
def ibsic(ud: int) -> int:
    """Interface Clear (pulse IFC)."""
    b, dev = _lookup(ud)
    if dev is not None:
        raise _Fail(EARG)
    with b.lock:
        b.adapter().interface_clear()
        b.read_from = None
        return _set(b.sta() | CMPL)


@_api()
def ibstop(ud: int) -> int:
    """Nothing runs asynchronously here: always complete."""
    b, _ = _lookup(ud)
    return _set(b.sta() | CMPL)


@_api()
def iblck(ud: int, v: int = 1, timeout_ms: int = 0, *args) -> int:
    b, _ = _lookup(ud)
    return _set(b.sta() | CMPL)


@_api()
def ibbna(ud: int, name: str) -> int:
    """Move a device descriptor to board ``gpibN``."""
    b, dev = _lookup(ud)
    low = name.strip().lower()
    if dev is None or not (low.startswith("gpib") and low[4:].isdigit()):
        raise _Fail(EARG)
    nb = _board(int(low[4:]))
    with nb.lock:
        nb.adapter()
    old = dev.board.index
    dev.board = nb
    dev.cfg[IbcBNA] = nb.index
    return _set(nb.sta() | CMPL, err=old)


def _not_capable(*_args, **_kwargs) -> int:
    return _set(ERR, ECAP)


ibppc = ibrpp = ibist = ibrsv = ibpct = ibdma = ibnotify = ibexpert = _not_capable


def ibvers() -> str:
    return f"gpib488 {__version__} (NI GPIB-USB-HS via pyusb)"


# -------------------------------------------------------- configuration
_BOARD_ONLY = {IbcPPC, IbcAUTOPOLL, IbcCICPROT, IbcIRQ, IbcSC, IbcSRE, IbcPP2, IbcTIMING,
               IbcDMA, IbcEventQueue, IbcSPollBit, IbcSendLLO, IbcPPollTime,
               IbcHSCableLength, IbcIst, IbcRsv}
_DEVICE_ONLY = {IbcREADDR, IbcSPollTime, IbcUnAddr, IbcBNA}
_TIMING_NS = {1: 2000, 2: 500, 3: 350}


@_api()
def ibconfig(ud: int, option: int, value: int) -> int:
    """Set an option; the previous value ends up in iberr (NI behaviour)."""
    b, dev = _lookup(ud)
    cfg = dev.cfg if dev else b.cfg
    if option not in cfg or (dev and option in _BOARD_ONLY) or (not dev and option in _DEVICE_ONLY):
        raise _Fail(ECAP if option in cfg or option in _BOARD_ONLY | _DEVICE_ONLY else EARG)
    old = cfg[option]
    with b.lock:
        if option == IbcPAD:
            if not 0 <= value <= 30:
                raise _Fail(EARG)
            if dev:
                dev.pad = value
            else:
                b.adapter().set_pad(value)
        elif option == IbcSAD and value not in (0, NO_SAD):
            raise _Fail(ECAP)
        elif option in (IbcTMO, IbcSPollTime) and not 0 <= value <= T1000s:
            raise _Fail(EARG)
        elif option == IbcEOSchar and not 0 <= value <= 0xFF:
            raise _Fail(EARG)
        elif option == IbcSC and not value:
            raise _Fail(ECAP)  # the adapter always stays system controller
        elif option == IbcSRE:
            b.adapter().remote_enable(bool(value))
        elif option == IbcTIMING:
            if value not in _TIMING_NS:
                raise _Fail(EARG)
            b.adapter().set_t1(_TIMING_NS[value])
        elif option in (IbcPPC, IbcIst, IbcRsv, IbcPP2, IbcDMA, IbcEventQueue) and value:
            raise _Fail(ECAP)
        elif option == IbcBNA:
            raise _Fail(ECAP)  # use ibbna
        cfg[option] = value
        return _set(b.sta() | CMPL, err=old)


@_api(default=-1)
def ibask(ud: int, option: int) -> int:
    b, dev = _lookup(ud)
    cfg = dev.cfg if dev else b.cfg
    if option not in cfg:
        raise _Fail(ECAP if option in _BOARD_ONLY | _DEVICE_ONLY else EARG)
    _set(b.sta() | CMPL)
    return cfg[option]


def ibpad(ud: int, v: int) -> int:
    return ibconfig(ud, IbcPAD, v)


def ibsad(ud: int, v: int) -> int:
    return ibconfig(ud, IbcSAD, v)


def ibtmo(ud: int, v: int) -> int:
    return ibconfig(ud, IbcTMO, v)


def ibeot(ud: int, v: int) -> int:
    return ibconfig(ud, IbcEOT, v)


def ibsre(ud: int, v: int) -> int:
    return ibconfig(ud, IbcSRE, v)


def ibrsc(ud: int, v: int) -> int:
    return ibconfig(ud, IbcSC, v)


@_api()
def ibeos(ud: int, v: int) -> int:
    """EOS byte | REOS | XEOS | BIN in one value; previous value in iberr."""
    b, dev = _lookup(ud)
    cfg = dev.cfg if dev else b.cfg
    old = (cfg[IbcEOSchar] | (REOS if cfg[IbcEOSrd] else 0) | (XEOS if cfg[IbcEOSwrt] else 0)
           | (BIN if cfg[IbcEOScmp] else 0))
    cfg[IbcEOSchar] = v & 0xFF
    cfg[IbcEOSrd] = 1 if v & REOS else 0
    cfg[IbcEOSwrt] = 1 if v & XEOS else 0
    cfg[IbcEOScmp] = 1 if v & BIN else 0
    return _set(b.sta() | CMPL, err=old)


# ------------------------------------------------- IEEE 488.2 routines
def _b488(board: int) -> _Board:
    b = _board(board)
    b.adapter()
    return b


@_api()
def SendIFC(board: int) -> int:
    return ibsic(board)


@_api()
def SendCmds(board: int, cmds) -> int:
    return ibcmd(board, cmds)


@_api()
def SendSetup(board: int, addrlist) -> int:
    """Address the listeners in ``addrlist``, the adapter as talker."""
    b = _b488(board)
    with b.lock:
        _address(b, _addrs(addrlist), b.adapter().pad)
        return _set(b.sta() | CMPL)


def _end_data(data, eotmode: int):
    if isinstance(data, str):
        data = data.encode("latin-1")
    data = bytes(data)
    if eotmode == NLend:
        return data + b"\n", True
    if eotmode == DABend:
        return data, True
    if eotmode == NULLend:
        return data, False
    raise _Fail(EARG)


@_api()
def SendDataBytes(board: int, data, eotmode: int = NLend) -> int:
    """Send data to the listeners SendSetup addressed."""
    b = _b488(board)
    data, eoi = _end_data(data, eotmode)
    with b.lock:
        b.adapter().timeout = _tmo(b.cfg[IbcTMO])
        sent = _write_data(b, data, eoi, None, True)
        return _set(b.sta() | CMPL, cnt=sent)


@_api()
def SendList(board: int, addrlist, data, eotmode: int = NLend) -> int:
    b = _b488(board)
    data, eoi = _end_data(data, eotmode)
    with b.lock:
        g = b.adapter()
        g.timeout = _tmo(b.cfg[IbcTMO])
        _address(b, _addrs(addrlist), g.pad)
        sent = _write_data(b, data, eoi, None, True)
        return _set(b.sta() | CMPL, cnt=sent)


def Send(board: int, addr: int, data, eotmode: int = NLend) -> int:
    return SendList(board, [addr], data, eotmode)


@_api()
def ReceiveSetup(board: int, addr: int) -> int:
    """Address ``addr`` to talk, the adapter to listen."""
    b = _b488(board)
    with b.lock:
        g = b.adapter()
        pads = _addrs([addr])
        _address(b, [g.pad], pads[0] if pads else None)
        _standby(b)
        return _set(b.sta() | CMPL)


@_api(default=lambda f: f.ret if f.ret is not None else b"")
def RcvRespMsg(board: int, count: int = 512, termination: int = STOPend) -> bytes:
    """Read from the talker ReceiveSetup addressed; ``termination`` = STOPend
    (EOI only) or an EOS byte."""
    b = _b488(board)
    if termination != STOPend and not 0 <= termination <= 0xFF:
        raise _Fail(EARG)
    with b.lock:
        b.adapter().timeout = _tmo(b.cfg[IbcTMO])
        if b.gts_pending:
            _standby(b)
        eos = None if termination == STOPend else termination
        data, end = _read_data(b, count, eos, True)
        _set(b.sta() | CMPL | (END if end else 0), cnt=len(data))
        return data


@_api(default=lambda f: f.ret if f.ret is not None else b"")
def Receive(board: int, addr: int, count: int = 512, termination: int = STOPend) -> bytes:
    sta = ReceiveSetup(board, addr)
    if sta & ERR:
        raise _Fail(iberr, sta & ~ERR)
    return RcvRespMsg(board, count, termination)


@_api()
def DevClearList(board: int, addrlist=None) -> int:
    """Selected Device Clear to the list; empty list = DCL to everyone."""
    b = _b488(board)
    pads = _addrs(addrlist)
    with b.lock:
        b.adapter().timeout = _tmo(b.cfg[IbcTMO])
        _cmd(b, bytes([UNL] + [MLA(p) for p in pads] + [SDC]) if pads else bytes((DCL,)))
        return _set(b.sta() | CMPL)


def DevClear(board: int, addr: int = NOADDR) -> int:
    return DevClearList(board, [] if addr == NOADDR else [addr])


@_api()
def EnableLocal(board: int, addrlist=None) -> int:
    """Go To Local to the list; empty list = release REN (all local)."""
    b = _b488(board)
    pads = _addrs(addrlist)
    with b.lock:
        if pads:
            _cmd(b, bytes([UNL] + [MLA(p) for p in pads] + [GTL]))
        else:
            b.adapter().remote_enable(False)
            b.cfg[IbcSRE] = 0
        return _set(b.sta() | CMPL)


@_api()
def EnableRemote(board: int, addrlist=None) -> int:
    """Assert REN and address the list as listeners (they go remote)."""
    b = _b488(board)
    pads = _addrs(addrlist)
    with b.lock:
        b.adapter().remote_enable(True)
        b.cfg[IbcSRE] = 1
        if pads:
            _cmd(b, bytes([UNL] + [MLA(p) for p in pads]))
        return _set(b.sta() | CMPL)


@_api()
def SendLLO(board: int) -> int:
    b = _b488(board)
    with b.lock:
        _cmd(b, bytes((LLO,)))
        return _set(b.sta() | CMPL)


@_api()
def SetRWLS(board: int, addrlist) -> int:
    """Remote with lockout: REN, address the list, LLO."""
    b = _b488(board)
    pads = _addrs(addrlist)
    with b.lock:
        b.adapter().remote_enable(True)
        b.cfg[IbcSRE] = 1
        _cmd(b, bytes([UNL] + [MLA(p) for p in pads] + [LLO]))
        return _set(b.sta() | CMPL)


@_api()
def TriggerList(board: int, addrlist=None) -> int:
    """GET to the list; empty list = to the listeners addressed now."""
    b = _b488(board)
    pads = _addrs(addrlist)
    with b.lock:
        _cmd(b, bytes([UNL] + [MLA(p) for p in pads] + [GET]) if pads else bytes((GET,)))
        return _set(b.sta() | CMPL)


def Trigger(board: int, addr: int = NOADDR) -> int:
    return TriggerList(board, [] if addr == NOADDR else [addr])


@_api(default=-1)
def ReadStatusByte(board: int, addr: int) -> int:
    b = _b488(board)
    pads = _addrs([addr])
    if not pads:
        raise _Fail(EARG)
    with b.lock:
        stb = _spoll(b, pads[0], b.cfg[IbcTMO])
        _set(b.sta() | CMPL, cnt=1)
        return stb


@_api(default=lambda f: f.ret if f.ret is not None else [])
def FindLstn(board: int, padlist=range(1, 31), limit: int = 31) -> list:
    """Addresses from ``padlist`` that have a listener (at most ``limit``);
    ibcnt = number found.  Nothing but addressing goes to the devices."""
    b = _b488(board)
    found = []
    with b.lock:
        g = b.adapter()
        for pad in _addrs(padlist):
            if pad != g.pad and g.listener(pad):
                if len(found) >= limit:  # more listeners than the caller has room for
                    raise _Fail(ETAB, b.sta() | CMPL, cnt=len(found), ret=found)
                found.append(pad)
        b.read_from = None
        _set(b.sta() | CMPL, cnt=len(found))
        return found


@_api(default=lambda f: f.ret if f.ret is not None else [])
def AllSpoll(board: int, addrlist) -> list:
    """Serial poll every device in the list; ibcnt = number polled."""
    b = _b488(board)
    out = []
    with b.lock:
        for pad in _addrs(addrlist):
            try:
                out.append(_spoll(b, pad, b.cfg[IbcTMO]))
            except _Fail as f:
                f.cnt, f.ret = len(out), out
                raise
        _set(b.sta() | CMPL, cnt=len(out))
        return out


@_api(default=-1)
def FindRQS(board: int, addrlist) -> int:
    """Serial poll the list until a device requests service (bit 6); returns
    its status byte, ibcnt = its index in the list (ETAB if none)."""
    b = _b488(board)
    with b.lock:
        for i, pad in enumerate(_addrs(addrlist)):
            stb = _spoll(b, pad, b.cfg[IbcTMO])
            if stb & 0x40:
                _set(b.sta() | CMPL, cnt=i)
                return stb
        raise _Fail(ETAB, b.sta() | CMPL, cnt=len(_addrs(addrlist)))


@_api(default=False)
def TestSRQ(board: int) -> bool:
    b = _b488(board)
    with b.lock:
        srq = b.adapter().lines()["SRQ"]
        _set(b.sta() | CMPL)
        return bool(srq)


@_api(default=False)
def WaitSRQ(board: int) -> bool:
    """Wait (board timeout) for SRQ; True when it came."""
    sta = ibwait(board, SRQI | TIMO)
    return bool(sta & SRQI)


@_api()
def ResetSys(board: int, addrlist) -> int:
    """IFC, REN, DCL, then ``*RST`` to the list."""
    b = _b488(board)
    with b.lock:
        b.adapter().interface_clear()
        b.adapter().remote_enable(True)
        b.cfg[IbcSRE] = 1
        _cmd(b, bytes((DCL,)))
        pads = _addrs(addrlist)
        if pads:
            sta = SendList(board, pads, b"*RST", NLend)
            if sta & ERR:
                raise _Fail(iberr, sta & ~ERR)
        return _set(b.sta() | CMPL)


@_api(default=lambda f: f.ret if f.ret is not None else [])
def TestSys(board: int, addrlist) -> list:
    """``*TST?`` to the list; returns the results, ibcnt = failures (!= 0)."""
    pads = _addrs(addrlist)
    sta = SendList(board, pads, b"*TST?", NLend)
    if sta & ERR:
        raise _Fail(iberr, sta & ~ERR, ret=[])
    results = []
    for pad in pads:
        reply = Receive(board, pad, 64, STOPend)
        if ibsta & ERR:
            raise _Fail(iberr, ibsta & ~ERR, ret=results)
        results.append(int(reply.strip() or b"-1"))
    _set(ibsta & ~ERR, cnt=sum(1 for r in results if r != 0))
    return results


PPoll = PPollConfig = PPollUnconfig = PassControl = _not_capable
