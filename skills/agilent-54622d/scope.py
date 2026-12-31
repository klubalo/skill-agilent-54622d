#!/usr/bin/env python3
"""Agilent 54620/40-series (54622D) oscilloscope control over RS-232 or GPIB.

Works the same on Windows (``COM3``) and Linux (``/dev/ttyUSB0`` or, better,
``/dev/serial/by-id/...``).  Only dependency: pyserial.  GPIB (``gpib:7``)
goes through an NI GPIB-USB-HS adapter driven by ``gpib_usb.py`` (pyusb +
libusb, no NI-488.2); the scope then needs the N2757A module.

Link facts (verified on a 54622D, firmware A.02.31):

* Scope menu: Utility -> I/O -> Controller -> RS-232, Baud, XON/DTR.
  8 data bits, 1 stop bit, no parity are fixed.
* ``DTR`` handshake = hardware RTS/CTS flow control (PC side: ``rtscts``).
  Works at every baud rate (9600 .. 57600); required for binary blocks.
* ``XON`` handshake = software XON/XOFF.  The scope only accepts it at 9600 Bd.
  The serial driver strips 0x11/0x13 from the incoming stream, so any BINARY
  block (``:WAVeform:DATA?`` in BYTE/WORD, ``*LRN?``, ``:DISPlay:DATA?``)
  arrives corrupted/short.  In XON mode waveforms are read as ASCii instead.
* Commands are terminated with CRLF; responses end with a bare NL.
* Never change the pyserial ``timeout`` while a command is still being shifted
  out: on Windows that re-applies the DCB (SetCommState) and the scope logs
  ``-363 Framing error`` (the command may be lost).  This module keeps one
  fixed short port timeout and implements its own idle-timeout loops.

Connection settings, first match wins (so scripts need no editing):
    1. --port / --baud / --handshake  (CLI) or Scope.connect() arguments
    2. AGILENT_SCOPE_PORT / AGILENT_SCOPE_BAUD / AGILENT_SCOPE_HANDSHAKE
    3. ~/.config/agilent-54622d.json  {"port": "COM3", "baud": 57600,
       "handshake": "DTR"}  - written by `scope.py find --save`
    4. built-in: baud 57600, handshake DTR (no default port)
"""

from __future__ import annotations

import math
import os
import struct
import sys
import time

__version__ = "0.1.0"

ENV_PORT = "AGILENT_SCOPE_PORT"
ENV_BAUD = "AGILENT_SCOPE_BAUD"
ENV_HANDSHAKE = "AGILENT_SCOPE_HANDSHAKE"
DEFAULT_BAUD = 57600
DEFAULT_HANDSHAKE = "DTR"
BAUD_RATES = (9600, 19200, 38400, 57600)
HANDSHAKES = ("DTR", "XON", "NONE")

HOLE = 9.9e37  # value the scope uses for "no data" / invalid measurement
OPER_RUN = 8  # :OPER? bit 3 - acquisition running
# :OPER? bit 5 (32, "wait trig") is set for only ~0.1 s when the scope arms
# (and reads 1 while stopped) - the latched :AER? is the reliable "armed"

# Subsystem queries whose replies are replayable commands (Scope.state()).
STATE_QUERIES = (
    ":CHANnel1?", ":CHANnel2?", ":TIMebase?", ":TRIGger?", ":ACQuire?", ":WAVeform?",
    ":FUNCtion?", ":DISPlay?", ":MARKer?", ":EXTernal?", ":MEASure?", ":POD1?", ":POD2?",
) + tuple(f":DIGital{i}?" for i in range(16))
# (query, command prefix): replayed as "<prefix> <reply>"
VALUE_STATE = (
    ("*ESE?", "*ESE"), ("*SRE?", "*SRE"), (":OPEE?", ":OPEE"),
    (":SYSTem:LOCK?", ":SYSTem:LOCK"),
    (":MEASure:DEFine? THResholds", ":MEASure:DEFine"),
    (":MEASure:DEFine? DELay", ":MEASure:DEFine DELay,"),
    (":HARDcopy:DESTination?", ":HARDcopy:DESTination"),
    (":HARDcopy:FORMat?", ":HARDcopy:FORMat"), (":HARDcopy:FACTors?", ":HARDcopy:FACTors"),
    (":HARDcopy:FFEed?", ":HARDcopy:FFEed"), (":HARDcopy:GRAYscale?", ":HARDcopy:GRAYscale"),
)
BYTES_PER_POINT = {"BYTE": 1, "WORD": 2, "ASCII": 13}


def _replayable(reply: str) -> str:
    """Fix subsystem-query replies the scope itself would reject on replay:
    ``POIN ;`` (empty value, e.g. :WAV? with an undisplayed pod as source) ->
    dropped; ``:MEAS:SOUR CHAN2,NONE`` -> ``CHAN2`` (NONE = -241)."""
    import re
    fixed = re.sub(r"(?<=[;:])[A-Z]+ (?=;|$)", "", reply)  # header with no value
    fixed = re.sub(r";{2,}", ";", fixed).rstrip(";").replace(":;", ":")
    return re.sub(r",NONE\b", "", fixed)


class ScopeError(Exception):
    """Raised when the scope reports an error, or the link is unusable."""


# ---------------------------------------------------------------------------
# Transports
# ---------------------------------------------------------------------------

class _Transport:
    """Minimal interface every transport implements.

    ``timeout`` arguments are IDLE timeouts: the read gives up when no byte
    arrived for that long.  A slow but steady transfer never times out.
    """

    handshake = "NONE"

    def write(self, data: bytes) -> int:  # pragma: no cover - interface
        raise NotImplementedError

    def read_until(self, terminator: bytes = b"\n", timeout: float | None = None) -> bytes:
        raise NotImplementedError  # pragma: no cover

    def read_bytes(self, n: int, timeout: float | None = None) -> bytes:
        raise NotImplementedError  # pragma: no cover

    def reset_input(self) -> None:
        """Discard unread input (no-op for transports without a buffer)."""

    def close(self) -> None:  # pragma: no cover - interface
        """Release the port (no-op by default)."""


class SerialTransport(_Transport):
    """pyserial transport for the scope's rear-panel RS-232 port.

    Parameters
    ----------
    port:
        ``COM3`` on Windows, ``/dev/serial/by-id/...`` (stable) or
        ``/dev/ttyUSB0`` on Linux.
    baudrate:
        9600, 19200, 38400 or 57600 - must match the scope.
    handshake:
        ``"DTR"`` (hardware RTS/CTS, any baud, binary-safe),
        ``"XON"`` (software, 9600 only, NOT binary-safe) or ``"none"``.
    timeout:
        Default idle timeout in seconds for reads.
    modem_wait:
        Longest wait for the scope's CTS+DSR after opening.  A healthy scope
        has them up at once; only a dead link or a non-scope adapter waits
        the full time (``find`` uses a short wait for that reason).
    """

    POLL = 0.05  # fixed pyserial timeout; never changed after open

    def __init__(
        self,
        port: str,
        baudrate: int = DEFAULT_BAUD,
        handshake: str = DEFAULT_HANDSHAKE,
        timeout: float = 5.0,
        modem_wait: float = 5.0,
    ) -> None:
        try:
            import serial  # pyserial
        except ImportError as exc:  # pragma: no cover
            raise ScopeError(
                "pyserial is required (pip install pyserial)"
            ) from exc

        hs = handshake.upper()
        if hs not in HANDSHAKES:
            raise ScopeError(f"handshake must be one of {HANDSHAKES}, got {handshake!r}")
        self.port = port
        self.baudrate = baudrate
        self.handshake = hs
        self.timeout = timeout
        # Open WITHOUT hardware flow control, wait for the scope's CTS, and only
        # then enable rtscts.  With rtscts on and CTS low (scope stuck or off,
        # cable dead) every write blocks: write_timeout on Windows, forever in
        # flush() (TCSADRAIN) on Linux.  This way a dead link ends in a
        # response timeout instead of a hang.
        #
        # ``open()`` itself can block on a failing USB-serial chip (ftdi_sio
        # retrying control transfers, "-110" in dmesg), so it runs in a helper
        # thread with a timeout.  A thread that stays blocked is a daemon and
        # cannot keep the process alive.
        import threading

        holder = {}

        def _open():
            try:
                holder["ser"] = serial.Serial(
                    port=port,
                    baudrate=baudrate,
                    bytesize=serial.EIGHTBITS,
                    parity=serial.PARITY_NONE,
                    stopbits=serial.STOPBITS_ONE,
                    xonxoff=(hs == "XON"),
                    rtscts=False,
                    dsrdtr=False,
                    timeout=self.POLL,
                    write_timeout=30.0,
                )
            except Exception as exc:  # noqa: BLE001 - reported below
                holder["error"] = exc

        opener = threading.Thread(target=_open, daemon=True)
        opener.start()
        # A flaky USB-serial chip (the ASIX/FT232R cable on a bad contact)
        # makes open() itself take >5 s while the ftdi_sio driver retries its
        # control transfers; give it room before declaring a timeout.
        opener.join(max(5.0, self.timeout * 3))
        if "ser" not in holder:
            raise ScopeError(f"cannot open {port}: {'timeout' if not holder.get('error') else holder['error']}")
        self._ser = holder["ser"]
        if "error" in holder:  # pragma: no cover - defensive
            raise ScopeError(f"cannot open {port}: {holder['error']}")
        # The scope's DSR/DCD (and, without RTS/CTS flow control, CTS) inputs
        # must stay high or it stops transmitting.
        self._ser.dtr = True
        if hs != "DTR":
            self._ser.rts = True
        # Wait for the scope's modem lines (its RTS/DTR = our CTS/DSR).  A
        # healthy scope has them up within the open call; a scope that is
        # still booting needs a moment, and a command sent before that is lost.
        deadline = time.monotonic() + modem_wait
        while time.monotonic() < deadline:
            if self._ser.cts and self._ser.dsr:
                break
            time.sleep(0.05)
        # Enable rtscts only when CTS really came up (see above).  Without it
        # the link still works, just not flow-controlled.
        if hs == "DTR" and self._ser.cts:
            self._ser.rtscts = True
        self.fast_lf = self._reply_on_lf()  # after the last pyserial setting change
        # Terminate any half-received line (garbage from a probe at a wrong baud
        # rate, an aborted command) so the first real command is parsed cleanly.
        # An empty program message is harmless.
        self._ser.write(b"\r\n")
        self._flush()

    def _reply_on_lf(self) -> bool:
        """Windows: let the USB-serial chip pass a reply on at its LF.

        An FTDI chip holds received bytes until 62 have come or its latency
        timer (16 ms, changing it needs elevated access) runs out, so every
        reply waited ~16 ms.  With the event character = LF (``DCB.EvtChar``
        plus ``EV_RXFLAG`` in the comm mask - both needed) it sends at once:
        a short query 16 -> 5.8 ms at 57600 Bd.  Any later pyserial setting
        change drops it again.  Best effort: False when not applied."""
        if os.name != "nt":
            return False
        try:
            import ctypes

            from serial import win32

            h = self._ser._port_handle
            dcb = win32.DCB()
            if not win32.GetCommState(h, ctypes.byref(dcb)):
                return False
            dcb.EvtChar = b"\n"
            return bool(win32.SetCommState(h, ctypes.byref(dcb))
                        and win32.SetCommMask(h, win32.EV_ERR | win32.EV_RXFLAG))
        except Exception:  # noqa: BLE001 - an optimisation only
            return False

    def _flush(self, timeout: float = 1.0) -> None:
        """flush() with a timeout.

        ``Serial.flush()`` waits until the bytes have left (TCSADRAIN on
        Linux).  When they cannot leave - flow control on and the peer holding
        CTS low, a dead adapter - that wait never ends, so the call is done
        in a helper thread and abandoned after ``timeout``.
        """
        import threading

        flusher = threading.Thread(target=self._ser.flush, daemon=True)
        flusher.start()
        flusher.join(timeout)

    #: A binary block must not hold this many bytes in a row without a 0xFF:
    #: the scope then inserts a 0x00 into what it receives (measured
    #: 2026-12-06: 1999 B intact, 2000 B corrupt; re-measured 2026-12-07 on
    #: Linux: 1995 B intact, 2097 B broken - the scope, not the driver, see
    #: ``pmem.RS232_MAX_RUN``).
    #: :meth:`write` refuses such a block rather than have it stored corrupt.
    BLOCK_RUN_LIMIT = 2000

    def write(self, data: bytes) -> int:
        run = block_run(data)
        if run >= self.BLOCK_RUN_LIMIT:
            raise ScopeError(
                f"RS-232: the binary block holds {run} B in a row without a "
                f"0xFF byte; the scope inserts a 0x00 after "
                f"{self.BLOCK_RUN_LIMIT} such bytes and would store it "
                f"corrupt - nothing sent")
        # The scope's parser wants CRLF; a bare LF is not reliable at all rates.
        # ``data`` is sent verbatim (it may end in a binary block) + CRLF.
        n = self._ser.write(data + b"\r\n")
        self._flush()
        return n

    def read_until(self, terminator: bytes = b"\n", timeout: float | None = None) -> bytes:
        idle = self.timeout if timeout is None else timeout
        buf = bytearray()
        last = time.monotonic()
        while True:
            chunk = self._ser.read_until(terminator)  # returns after <= POLL idle
            if chunk:
                buf += chunk
                last = time.monotonic()
                if buf.endswith(terminator):
                    return bytes(buf)
            elif time.monotonic() - last >= idle:
                return bytes(buf)

    def read_bytes(self, n: int, timeout: float | None = None) -> bytes:
        idle = self.timeout if timeout is None else timeout
        buf = bytearray()
        last = time.monotonic()
        while len(buf) < n:
            chunk = self._ser.read(n - len(buf))
            if chunk:
                buf += chunk
                last = time.monotonic()
            elif time.monotonic() - last >= idle:
                break
        return bytes(buf)

    def reset_input(self) -> None:
        self._ser.reset_input_buffer()

    def modem_lines(self) -> dict:
        """State of the PC's modem-status inputs (what the scope drives)."""
        s = self._ser
        return {"CTS": s.cts, "DSR": s.dsr, "CD": s.cd, "RI": s.ri}

    def close(self) -> None:
        try:
            self._ser.close()
        except Exception:
            pass

    def __enter__(self) -> "SerialTransport":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


class MockTransport(_Transport):
    """Scriptable transport for tests and demos (no hardware).

    Responses are matched against an ordered list of (predicate, reply)
    pairs.  ``predicate`` may be a bytes prefix (``b"^..."``), a substring, or
    a callable taking the request bytes and returning bool.  ``reply`` may be
    bytes or a callable(request)->bytes.
    """

    def __init__(self, script, handshake: str = "DTR") -> None:
        self.script = list(script)
        self.handshake = handshake.upper()
        self._pending: bytes = b""
        self.written: list[bytes] = []

    def _match(self, request: bytes):
        for pred, reply in self.script:
            if callable(pred):
                if pred(request):
                    return reply
            elif pred.startswith(b"^"):
                if request.startswith(pred[1:]):
                    return reply
            elif pred in request:
                return reply
        return None

    def write(self, data: bytes) -> int:
        self.written.append(data)
        # A compound message (":OPER?;:TER?") is answered like the scope does:
        # each unit on its own, the replies joined with ";" in one line.
        plain = b"#" not in data and b'"' not in data  # no block / string to split inside
        units = data.split(b";:") if plain and b";:" in data else [data]
        if len(units) > 1:
            units = [units[0]] + [b":" + u for u in units[1:]]
        replies = []
        for unit in units:
            reply = self._match(unit)
            if callable(reply):
                reply = reply(unit)
            if reply:
                replies.append(bytes(reply))
        if len(replies) > 1:
            replies = [b";".join(r.rstrip(b"\n") for r in replies) + b"\n"]
        self._pending += b"".join(replies)
        return len(data)

    def read_until(self, terminator: bytes = b"\n", timeout: float | None = None) -> bytes:
        if terminator in self._pending:
            head, _, rest = self._pending.partition(terminator)
            self._pending = rest
            return head + terminator
        out, self._pending = self._pending, b""
        return out

    def read_bytes(self, n: int, timeout: float | None = None) -> bytes:
        out, self._pending = self._pending[:n], self._pending[n:]
        return out

    def reset_input(self) -> None:
        self._pending = b""


def parse_gpib_port(port: str | None):
    """``gpib:7``, ``gpib:7@0123ABCD`` (adapter serial) or ``GPIB0::7::INSTR``
    -> ``(address, adapter serial or None)``; ``None`` for a serial port."""
    import re
    if not port:
        return None
    m = re.fullmatch(r"gpib:(\d{1,2})(?:@(\w+))?", port.strip(), re.I)
    visa = re.fullmatch(r"gpib\d*::(\d{1,2})(?:::instr)?", port.strip(), re.I)
    if not (m or visa):
        return None
    pad = int((m or visa).group(1))
    if not 1 <= pad <= 30:
        raise ScopeError(f"GPIB address must be 1..30, got {pad}")
    return pad, (m.group(2) if m else None)


def _gpib_module():
    """``gpib_usb`` from this directory (also under ``python -I``)."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        import gpib_usb
    except ImportError as exc:  # pragma: no cover
        raise ScopeError(f"GPIB support needs gpib_usb.py next to scope.py ({exc})") from exc
    return gpib_usb


class GpibTransport(_Transport):
    """GPIB through an NI GPIB-USB-HS adapter (``gpib_usb.py``: pyusb, no NI-488.2).

    The scope needs the N2757A GPIB module and Utility -> I/O -> Controller =
    GPIB.  Messages end with EOI, so binary blocks are safe.  Opening sends a
    Selected Device Clear (empties the scope's buffers, resets its parser) and
    waits until ``*IDN?`` is answered; :meth:`clear` repeats the clear - the
    recovery RS-232 lacks.

    Timeouts are idle timeouts like on RS-232: while no byte arrives the
    adapter is polled with short bus timeouts until ``timeout`` has passed
    (its own timeout steps are coarse: 3 s / 10 s, and run ~1.45x long).
    Addressing the scope to talk when it has nothing to send makes it log
    ``-420 Query UNTERMINATED`` (IEEE 488.2), e.g. after a query it rejected.
    """

    handshake = "GPIB"
    POLL_TMO = 0.3     # bus timeout while waiting for the first byte (~0.44 s real)
    STREAM_TMO = 3.0   # bus timeout once the scope is sending
    WRITE_TMO = 10.0   # bus timeout for writes (the scope may be busy, e.g. *RST)
    MAX_WRITE = 2048   # scope input buffer: message bytes per EOI'd transfer
    SYNC_TMO = 60.0    # how long opening waits for a busy scope (see _sync)
    SYNC_PAUSE = 1.0

    def __init__(self, pad: int, adapter_serial: str | None = None, timeout: float = 5.0) -> None:
        g = _gpib_module()
        self._GpibError = g.GpibError
        self.pad = pad
        self.port = f"gpib:{pad}"
        self.timeout = timeout
        self._buf = bytearray()
        self._mid = False  # inside a message: bytes came, EOI not yet
        try:
            self._g = g.NiUsbGpib(adapter_serial, timeout=self.POLL_TMO)
        except g.GpibError as exc:
            raise ScopeError(f"GPIB adapter: {exc}") from exc
        self.adapter = f"{self._g.name} {self._g.serial}"
        try:
            self._sync()
        except ScopeError:
            self._g.close()
            raise

    def _sync(self) -> None:
        """Device clear, then ``*IDN?`` until the scope answers.

        A big transfer cut off midway (Ctrl+C, adapter replug) leaves the scope
        producing the rest of the block for its GPIB module to drop; until it
        is done (~40 kB/s, ~30 s for a MAXimum record) it takes nothing, not
        even addressing (adapter errors 14 / "ATN state").  No listener at
        the address fails at once."""
        deadline = time.monotonic() + self.SYNC_TMO
        while True:
            try:
                self.clear()
                self.write(b"*IDN?")
                if self.read_until(b"\n", timeout=self.timeout).endswith(b"\n"):
                    return
                why = "no answer to *IDN?"
            except ScopeError as exc:
                if getattr(exc.__cause__, "code", None) in (5, 8):
                    raise
                why = str(exc)
            if time.monotonic() >= deadline:
                raise ScopeError(f"scope at {self.port} not ready after "
                                 f"{self.SYNC_TMO:.0f} s: {why}")
            time.sleep(self.SYNC_PAUSE)

    def _io(self, fn, *args):
        try:
            return fn(*args)
        except self._GpibError as exc:
            if exc.code is None and self._g.recover():
                # USB-level failure (no adapter code): port reset (Linux) or
                # pipe reset (Windows) + re-init.  Retry the operation once -
                # but not after a USB timeout: then the adapter waited out its
                # whole bus timeout because the scope held the handshake (a
                # stalled block write, a scope booting after a power cycle),
                # and a retry would only wait that long again (49 s measured
                # for a stalled write).  The next call finds the adapter fresh.
                if not getattr(exc, "usb_timeout", False):
                    try:
                        return fn(*args)
                    except self._GpibError as exc2:
                        exc = exc2
            hint = ""
            if exc.code in (5, 8):
                hint = (f" - is the scope on, cabled, at address {self.pad} and "
                        "Utility -> I/O -> Controller = GPIB?")
            raise ScopeError(f"GPIB: {exc}{hint}") from exc

    def clear(self) -> None:
        """Selected Device Clear: the scope drops pending input/output and
        resets its parser (ends a binary block an aborted transfer left open)."""
        self._buf.clear()
        self._mid = False
        self._g.timeout = self.WRITE_TMO
        self._io(self._g.clear, self.pad)

    def write(self, data: bytes) -> int:
        # ``data`` verbatim (may end in a binary block) + NL, EOI on the NL
        msg = bytes(data) + b"\n"
        if len(msg) > self.MAX_WRITE:
            raise ScopeError(
                f"GPIB: {len(msg)} B exceeds the scope's {self.MAX_WRITE} B input "
                "buffer - one EOI-terminated transfer, the scope does not drain "
                "it before EOI and intermediate chunks without EOI never "
                "complete (measured 2026-12-04); write data this big over RS-232")
        self._g.timeout = self.WRITE_TMO
        self._io(self._g.dev_write, self.pad, msg, True)
        return len(msg)

    def _fill(self, want: int, idle: float) -> bool:
        """Read up to ``want`` more bytes; False when none came within ``idle``."""
        deadline = time.monotonic() + idle
        while True:
            left = deadline - time.monotonic()
            if self._mid:  # the scope is sending: long reads, fewer requests
                self._g.timeout = max(self.POLL_TMO, min(self.STREAM_TMO, left))
            else:
                self._g.timeout = max(0.01, min(self.POLL_TMO, left))
            try:
                data, end = self._g.dev_read(self.pad, max(1, min(want, 0xFFFF)))
            except self._GpibError as exc:
                if not exc.timeout:
                    raise ScopeError(f"GPIB: {exc}") from exc
                data, end = exc.data, False
            if data:
                self._buf += data
                self._mid = not end
                return True
            if time.monotonic() >= deadline:
                return False

    def read_until(self, terminator: bytes = b"\n", timeout: float | None = None) -> bytes:
        idle = self.timeout if timeout is None else timeout
        while True:
            i = self._buf.find(terminator)
            if i >= 0:
                n = i + len(terminator)
            elif self._buf and not self._mid:
                n = len(self._buf)  # message ended without the terminator
            elif self._fill(0xFFFF, idle):
                continue
            else:
                n = len(self._buf)  # idle timeout: what arrived so far
            out = bytes(self._buf[:n])
            del self._buf[:n]
            return out

    def read_bytes(self, n: int, timeout: float | None = None) -> bytes:
        idle = self.timeout if timeout is None else timeout
        more = True
        while len(self._buf) < n and more:
            more = self._fill(n - len(self._buf), idle)
        out = bytes(self._buf[:n])
        del self._buf[:n]
        return out

    def reset_input(self) -> None:
        """Drop buffered input and anything the scope still wants to send."""
        self.clear()

    def close(self) -> None:
        self._g.close()  # REN off: the scope's front panel is local again

    def __enter__(self) -> "GpibTransport":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


# ---------------------------------------------------------------------------
# Port discovery
# ---------------------------------------------------------------------------

def list_ports():
    """Return [(device, description, hwid)] for all serial ports."""
    try:
        from serial.tools import list_ports as lp
    except ImportError as exc:  # pragma: no cover
        raise ScopeError("pyserial is required (pip install pyserial)") from exc
    out = []
    for p in sorted(lp.comports(), key=lambda p: p.device):
        out.append((p.device, p.description, p.hwid))
    if sys.platform.startswith("linux"):
        by_id = "/dev/serial/by-id"
        if os.path.isdir(by_id):
            for name in sorted(os.listdir(by_id)):
                full = os.path.join(by_id, name)
                out.append((full, "-> " + os.path.realpath(full), "by-id"))
    return out


def _usb_candidates():
    from serial.tools import list_ports as lp
    for p in sorted(lp.comports(), key=lambda p: p.device):
        if p.vid is None:  # Bluetooth, com0com, on-board UARTs without USB ids
            continue
        yield p.device


# Probing other adapters must not wait the full modem-line time on each
# (their CTS/DSR may never come up); the scope has them up at once.
PROBE_MODEM_WAIT = 0.5


def find_scope(baudrate: int, handshake: str, timeout: float = 1.5):
    """Probe USB serial ports with ``*IDN?``; return [(port, idn)].

    Only USB adapters are probed.  The probe writes ``*IDN?`` to every one of
    them, so close programs that own other adapters (e.g. a controller's
    serial console) or pass the port explicitly instead.
    """
    found = []
    for dev in _usb_candidates():
        try:
            t = SerialTransport(dev, baudrate=baudrate, handshake=handshake, timeout=timeout,
                                modem_wait=PROBE_MODEM_WAIT)
        except ScopeError:
            continue
        try:
            t.reset_input()
            t.write(b"*IDN?")
            resp = t.read_until(b"\n", timeout=timeout).decode("ascii", "replace").strip()
            if resp.upper().startswith(("AGILENT", "HEWLETT", "KEYSIGHT")):
                found.append((dev, resp))
        finally:
            t.close()
    return found


def gpib_adapters() -> list[dict]:
    """Attached NI GPIB-USB adapters ([] without pyusb/libusb or adapter)."""
    try:
        return _gpib_module().list_adapters()
    except Exception:  # noqa: BLE001 - no pyusb, no libusb, no permission
        return []


def find_gpib(timeout: float = 1.0):
    """Instruments on the GPIB bus of every attached NI adapter: [(port, idn)].

    Finds listeners by addressing only (nothing is sent to other devices),
    then asks each one ``*IDN?``.  Notes about empty buses go to stderr.
    """
    adapters = gpib_adapters()
    if not adapters:
        return []
    g = _gpib_module()
    found = []
    for a in adapters:
        suffix = f"@{a['serial']}" if len(adapters) > 1 and a["serial"] else ""
        try:
            with g.NiUsbGpib(a["serial"], timeout=timeout) as bus:
                for pad in bus.listeners():
                    try:
                        idn = bus.query(pad, "*IDN?")
                    except g.GpibError:
                        continue
                    if idn.upper().startswith(("AGILENT", "HEWLETT", "KEYSIGHT")):
                        found.append((f"gpib:{pad}{suffix}", idn))
        except g.GpibError as exc:
            if exc.code == 5:
                print(f"note: {a['name']} {a['serial']}: no device on the GPIB bus (scope off, "
                      "cable, or Utility -> I/O -> Controller is not GPIB)", file=sys.stderr)
            else:
                print(f"note: {a['name']} {a['serial']}: {exc}", file=sys.stderr)
    return found


def scan_port(port: str, timeout: float = 1.0):
    """Try every baud rate on ``port``; return [(baud, idn)] that answered.

    For a scope that stopped answering after someone touched Utility -> I/O.
    Probing at wrong rates leaves "-363 Framing error" entries in the scope's
    error queue (harmless; drained here at the rate that answers).
    """
    hits = []
    for baud in sorted(BAUD_RATES, reverse=True):
        hs = "XON" if baud == 9600 else "DTR"
        try:
            t = SerialTransport(port, baudrate=baud, handshake=hs, timeout=timeout,
                                modem_wait=PROBE_MODEM_WAIT)
        except ScopeError:
            continue
        try:
            t.reset_input()
            t.write(b"*IDN?")
            resp = t.read_until(b"\n", timeout=timeout).decode("ascii", "replace").strip()
            if resp.upper().startswith(("AGILENT", "HEWLETT", "KEYSIGHT")):
                hits.append((baud, resp))
                Scope(t).errors()  # drop the framing errors our probing caused
                break  # probing further rates would add new framing errors
        finally:
            t.close()
    return hits


CONFIG_PATH = os.path.join(os.path.expanduser("~"), ".config", "agilent-54622d.json")


def load_config() -> dict:
    """Saved connection settings ({} when there is no config file)."""
    import json
    try:
        with open(CONFIG_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_config(port: str, baud: int, handshake: str) -> str:
    import json
    os.makedirs(os.path.dirname(CONFIG_PATH), exist_ok=True)
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump({"port": port, "baud": baud, "handshake": handshake}, f, indent=2)
    return CONFIG_PATH


def link_settings(port=None, baudrate=None, handshake=None):
    """Resolve (port, baud, handshake): args > env > config file > defaults."""
    cfg = load_config()
    port = port or os.environ.get(ENV_PORT) or cfg.get("port")
    baud = int(baudrate or os.environ.get(ENV_BAUD) or cfg.get("baud") or DEFAULT_BAUD)
    hs = (handshake or os.environ.get(ENV_HANDSHAKE) or cfg.get("handshake")
          or DEFAULT_HANDSHAKE).upper()
    return port, baud, hs


def resolve_port(port: str | None) -> str:
    """Explicit port > $AGILENT_SCOPE_PORT > config file > error with a hint."""
    port = link_settings(port)[0]
    if not port:
        raise ScopeError(
            f"no port given: pass --port, set {ENV_PORT}, or run `scope.py find --save` "
            "(list candidates with `scope.py ports`)"
        )
    return port


# ---------------------------------------------------------------------------
# Block data helpers
# ---------------------------------------------------------------------------

def encode_block(data: bytes) -> bytes:
    """Wrap ``data`` in the IEEE 488.2 definite-length ``#`` format."""
    length = str(len(data)).encode()
    return b"#" + str(len(length)).encode() + length + data


def block_run(msg: bytes) -> int:
    """Longest stretch without a 0xFF byte in the ``#`` block that ``msg``
    ends with; 0 when it has none (see :attr:`SerialTransport.BLOCK_RUN_LIMIT`)."""
    i = msg.find(b"#")
    if i < 0 or i + 1 >= len(msg) or not 0x31 <= msg[i + 1] <= 0x39:
        return 0
    start = i + 2 + msg[i + 1] - 0x30
    return max(len(part) for part in msg[start:].split(b"\xff"))


SCP_FIELDS = ("model", "manufacturer", "serial", "firmware", "comment", "file_comment")
SCP_FILE_COMMENT = "Instrument Standard Setup File, Version: 1"  # what IntuiLink writes


def scp_wrap(setup: bytes, idn: str, comment: str = "",
             file_comment: str = SCP_FILE_COMMENT) -> bytes:
    """``*LRN?`` payload -> ``.SCP`` file (IntuiLink / scope floppy format):
    ``<offset>|scp|1|<model>|<mfr>|<serial>|<fw>|<comment>|<file comment>|||``
    ``|<length>|<#8 block>`` - offset = where the block starts, length = block
    size incl. its ``#8`` header; both right-aligned to 8 characters and the
    block header zero-padded, exactly as the scope writes SCOPEn.SCP."""
    mfr, model, serial, fw = ([p.strip() for p in idn.split(",")] + [""] * 4)[:4]
    if any("|" in f for f in (model, mfr, serial, fw, comment, file_comment)):
        raise ScopeError("'|' is the .SCP field separator and cannot be used in a field")
    block = b"#8%08d" % len(setup) + setup
    body = "|".join(("scp", "1", model, mfr, serial, fw, comment, file_comment,
                     "", "", "", f"{len(block):8d}")) + "|"
    return f"{9 + len(body):8d}|{body}".encode("latin-1") + block


def scp_unwrap(data: bytes):
    """``.SCP`` file -> ``(info, setup payload)``; ``info`` = the header fields
    (``SCP_FIELDS``).  Accepts the scope's padded and IntuiLink's plain numbers."""
    parts = data.split(b"|", 13)
    if len(parts) < 14 or parts[1].strip().lower() != b"scp" or parts[2].strip() != b"1":
        raise ScopeError("not a version-1 .SCP setup file")
    offset, length = int(parts[0]), int(parts[12])
    if offset != sum(len(p) + 1 for p in parts[:13]):
        raise ScopeError(f".SCP header says the data starts at {offset}, it does not")
    blob = data[offset:offset + length]
    if len(blob) != length:
        raise ScopeError(f".SCP truncated: {len(blob)} of {length} bytes")
    if blob[:1] == b"#":
        n, blob = parse_block_header(blob)
        if n != len(blob):
            raise ScopeError(f".SCP block says {n} bytes, holds {len(blob)}")
    info = dict(zip(SCP_FIELDS, (p.decode("latin-1") for p in parts[3:9])))
    return info, blob


def parse_block_header(header: bytes):
    """Parse ``#<n><len>`` at the start of ``header``.

    Returns ``(length, rest)`` where ``rest`` is the bytes after the header.
    """
    if not header.startswith(b"#") or len(header) < 2:
        raise ScopeError(f"not a # block header: {header[:16]!r}")
    ndig = int(chr(header[1]))
    if ndig == 0:
        raise ScopeError("indefinite-length (#0) blocks are not supported")
    length = int(header[2 : 2 + ndig])
    return length, header[2 + ndig :]


def read_block(transport, timeout: float | None = None) -> bytes:
    """Read one ``#``-format block byte-exactly; return the data bytes.

    The header is read byte by byte (binary data may contain NL), then exactly
    ``length`` bytes, then the trailing NL is consumed.
    """
    first = transport.read_bytes(1, timeout=timeout)
    while first in (b"\r", b"\n", b" "):
        first = transport.read_bytes(1, timeout=timeout)
    if first != b"#":
        rest = transport.read_until(b"\n", timeout=timeout)
        raise ScopeError(f"expected a # block, got {(first + rest)[:80]!r}")
    nd = transport.read_bytes(1, timeout=timeout)
    if not nd.isdigit() or nd == b"0":
        raise ScopeError(f"bad block header digit {nd!r}")
    digits = transport.read_bytes(int(nd), timeout=timeout)
    if len(digits) != int(nd) or not digits.isdigit():
        raise ScopeError(f"bad block length field {digits!r}")
    length = int(digits)
    data = transport.read_bytes(length, timeout=timeout)
    if len(data) < length:
        hint = ""
        if getattr(transport, "handshake", "") == "XON":
            hint = " (XON handshake strips 0x11/0x13 from binary data - use DTR)"
        raise ScopeError(f"short block: wanted {length} bytes, got {len(data)}{hint}")
    transport.read_until(b"\n", timeout=0.5)  # trailing NL
    return data


# ---------------------------------------------------------------------------
# Waveform decoding
# ---------------------------------------------------------------------------

PREAMBLE_KEYS = (
    "format", "type", "points", "count",
    "xincrement", "xorigin", "xreference",
    "yincrement", "yorigin", "yreference",
)
FORMAT_CODES = {0: "BYTE", 1: "WORD", 2: "ASCII"}


def peak_envelope(times, volts):
    """Split a PEAK record (preamble type 1) into its (min, max) pairs.

    Returns ``(t, vmin, vmax)``, one entry per pair at the time of its first
    point; a pair with a hole gives ``None``.  The pairs cover the record's
    span (1000 points over a 10 ms screen = 500 pairs of 20 us, 2026-12-06)."""
    t, lo, hi = [], [], []
    for i in range(0, len(volts) - 1, 2):
        a, b = volts[i], volts[i + 1]
        t.append(times[i])
        if a is None or b is None:
            lo.append(None)
            hi.append(None)
        else:
            lo.append(min(a, b))
            hi.append(max(a, b))
    return t, lo, hi


def fft_peak(freqs, dbv, interpolate: bool = True):
    """Strongest point of an FFT trace -> (Hz, dBV), or None without data;
    ``interpolate`` refines it with a parabola through the point and its
    neighbours (in dB).  The trace has ~1000 points over the span, finer than
    the FFT resolution, so this only removes the point grid: within 2 Hz on
    a 10 Hz grid with HANNing (DAC sines 2207.5 / 3173.3 Hz -> 2209.0 /
    3175.0).  Not for FLATtop: its flat top put the vertex 8 Hz off.  A run
    of equal top points (8-bit trace, FLATtop) gives its middle."""
    idx = [i for i, v in enumerate(dbv) if v is not None]
    if not idx:
        return None
    i = max(idx, key=lambda k: dbv[k])
    j = i
    while j + 1 < len(dbv) and dbv[j + 1] == dbv[i]:
        j += 1
    if j > i:
        return (freqs[i] + freqs[j]) / 2, dbv[i]
    if interpolate and 0 < i < len(dbv) - 1 and dbv[i - 1] is not None and dbv[i + 1] is not None:
        a, b, c = dbv[i - 1], dbv[i], dbv[i + 1]
        den = a - 2 * b + c
        p = 0.5 * (a - c) / den if den else 0.0
        return freqs[i] + p * (freqs[i + 1] - freqs[i]), b - 0.25 * (a - c) * p
    return freqs[i], dbv[i]


def decode_waveform(preamble: dict, raw: bytes, fmt: str | None = None,
                    byteorder: str = "LSBFirst", unsigned: bool = True):
    """Convert a ``:WAVeform:DATA?`` payload to ``(times, volts)``.

    ``fmt`` (BYTE/WORD/ASCii) overrides the preamble's format code.
    Holes (no data) become ``None`` in ``volts``.
    """
    if fmt:
        fmt = "ASCII" if fmt.upper().startswith("ASC") else fmt.upper()
    else:
        fmt = FORMAT_CODES.get(int(preamble["format"]), "BYTE")
    xinc, xorg, xref = preamble["xincrement"], preamble["xorigin"], preamble["xreference"]
    yinc, yorg, yref = preamble["yincrement"], preamble["yorigin"], preamble["yreference"]
    if fmt == "ASCII":
        volts = []
        for tok in raw.decode("ascii", "replace").split(","):
            tok = tok.strip()
            if not tok:
                continue
            v = float(tok)
            volts.append(None if abs(v) >= HOLE / 10 else v)
    else:
        if fmt == "BYTE":
            codes = list(raw) if unsigned else [b - 256 if b > 127 else b for b in raw]
            hole = 0 if unsigned else -128
        else:
            order = "<" if byteorder.upper().startswith("LSB") else ">"
            kind = "H" if unsigned else "h"
            codes = list(struct.unpack(f"{order}{len(raw) // 2}{kind}", raw[: len(raw) // 2 * 2]))
            hole = 0
        volts = [None if c == hole else (c - yref) * yinc + yorg for c in codes]
    times = [(i - xref) * xinc + xorg for i in range(len(volts))]
    return times, volts


# ---------------------------------------------------------------------------
# Scope
# ---------------------------------------------------------------------------

class Scope:
    """High-level IEEE 488.2 command/response layer over a transport.

    Typical use::

        with Scope.connect("COM3") as scope:          # or from $AGILENT_SCOPE_PORT
            print(scope.idn())
            print(scope.measure("FREQuency", "CHAN1"))
            t, v, pre = scope.capture("CHAN1", points=1000)
    """

    def __init__(self, transport, timeout: float = 5.0, name: str = "scope") -> None:
        self.transport = transport
        self.timeout = timeout
        self.name = name
        self.note: str | None = None   # why the last measure() gave None (counter check)

    @classmethod
    def connect(cls, port: str | None = None, baudrate: int | None = None,
                handshake: str | None = None, timeout: float = 5.0) -> "Scope":
        """Open the link (args > env vars > config file > defaults).

        ``port`` = ``COMx`` / ``/dev/...`` (RS-232) or ``gpib:<address>``
        (NI GPIB-USB-HS; baud rate and handshake are then ignored).
        """
        port = resolve_port(port)
        gpib = parse_gpib_port(port)
        if gpib:
            return cls(GpibTransport(gpib[0], gpib[1], timeout=timeout), timeout=timeout)
        _, baud, hs = link_settings(port, baudrate, handshake)
        t = SerialTransport(port, baudrate=baud, handshake=hs, timeout=timeout)
        return cls(t, timeout=timeout)

    def device_clear(self) -> None:
        """Selected Device Clear (GPIB only): the scope drops pending input and
        output and resets its parser - frees a link an aborted transfer left
        hanging, which on RS-232 takes a power cycle."""
        clear = getattr(self.transport, "clear", None)
        if clear is None:
            raise ScopeError("device clear needs the GPIB link; on RS-232 power-cycle the scope")
        clear()

    # -- lifecycle ---------------------------------------------------------
    def close(self) -> None:
        self.transport.close()

    def __enter__(self) -> "Scope":
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def binary_safe(self) -> bool:
        return getattr(self.transport, "handshake", "DTR") != "XON"

    # -- raw I/O -----------------------------------------------------------
    def write(self, cmd: str) -> None:
        self.transport.write(cmd.rstrip("\r\n").encode("ascii"))

    def readline(self, timeout: float | None = None) -> str:
        raw = self.transport.read_until(b"\n", timeout=timeout or self.timeout)
        if not raw.endswith(b"\n"):
            raise ScopeError(f"timeout waiting for a response (got {raw[:60]!r})")
        return raw.decode("ascii", errors="replace").rstrip("\r\n")

    def readblock(self, timeout: float | None = None) -> bytes:
        return read_block(self.transport, timeout=timeout or self.timeout)

    def command(self, cmd: str) -> None:
        """Send a command (no response expected)."""
        self.write(cmd)

    def query(self, cmd: str, timeout: float | None = None) -> str:
        """Send a query and read one ASCII line response.

        Not retried on a timeout: many queries have side effects (``:TER?``,
        ``*ESR?``, ``:SYSTem:ERRor?`` clear what they report, ``*TST?`` runs
        the self-test) and an unanswered one is usually a wrong header.
        """
        self.write(cmd)
        try:
            return self.readline(timeout)
        except ScopeError:
            if getattr(self.transport, "handshake", "") == "GPIB":
                # The scope may still be working on it (e.g. :MEAS:COUNter? in
                # NORMAL sweep with no trigger) and then holds off all further
                # input - a device clear aborts the query.
                self.transport.clear()
            raise

    def query_float(self, cmd: str, timeout: float | None = None) -> float | None:
        """Query a number; ``None`` when the scope answers 9.9E+37 (invalid)."""
        v = float(self.query(cmd, timeout))
        return None if abs(v) >= HOLE / 10 else v

    def queryblock(self, cmd: str, timeout: float | None = None,
                   binary: bool = True) -> bytes:
        """Send a query whose response is a ``#``-format block."""
        if binary and not self.binary_safe:
            raise ScopeError(
                f"{cmd!r} returns binary data, which XON/XOFF corrupts; "
                "switch scope and PC to DTR handshake"
            )
        self.write(cmd)
        return self.readblock(timeout)

    def sync(self, timeout: float = 30.0) -> None:
        """Block until pending operations finish (``*OPC?``)."""
        self.query("*OPC?", timeout=timeout)

    # -- common commands ---------------------------------------------------
    def idn(self) -> str:
        return self.query("*IDN?")

    def reset(self) -> None:
        self.command("*RST")

    def cls(self) -> None:
        self.command("*CLS")

    def selftest(self, timeout: float = 120.0) -> int:
        """``*TST?`` takes about a minute; 0 = pass."""
        return int(self.query("*TST?", timeout=timeout))

    def opc(self) -> str:
        return self.query("*OPC?")

    def status_byte(self) -> int:
        return int(self.query("*STB?"))

    def standard_event(self) -> int:
        return int(self.query("*ESR?"))

    def errors(self):
        """Drain the error queue; return ``[(code, text)]`` (empty = no error)."""
        out = []
        for _ in range(40):  # queue depth is 30
            resp = self.query(":SYSTem:ERRor?")
            code_s, _, text = resp.partition(",")
            try:
                code = int(code_s.strip())
            except ValueError:
                raise ScopeError(f"unexpected :SYSTem:ERRor? reply {resp!r}")
            if code == 0:
                break
            out.append((code, text.strip().strip('"')))
        return out

    def lock(self, on: bool = True) -> None:
        """Front-panel lockout, every key and knob but power (both links).
        GPIB LLO does nothing on this scope (manual claims RL1), so use this."""
        self.command(f":SYSTem:LOCK {'ON' if on else 'OFF'}")

    # -- setup / acquisition ----------------------------------------------
    def autoscale(self) -> None:
        self.command(":AUToscale")

    def run(self) -> None:
        self.command(":RUN")

    def stop(self) -> None:
        self.command(":STOP")

    def single(self) -> None:
        self.command(":SINGle")

    def digitize(self, *sources: str, timeout: float = 30.0) -> None:
        """Blocking ``:DIGitize`` - prefer :meth:`acquire_single`.

        Without a trigger (NORMal sweep) the scope never finishes and stops
        reading the link; only a power cycle / I/O toggle recovers it.
        """
        cmd = ":DIGitize"
        if sources:
            cmd += " " + ",".join(sources)
        self.command(cmd)
        self.sync(timeout)

    def is_running(self) -> bool:
        return bool(int(self.query(":OPER?")) & OPER_RUN)

    def acquire_single(self, timeout: float = 10.0, poll: float = 0.02,
                       on_armed=None) -> float:
        """One acquisition of all displayed channels via ``:SINGle``.

        Polls ``:OPER?`` (bit 3 = running) and ``:TER?`` in one message so the
        link stays usable while the scope waits for its trigger (20 ms steps
        cut ~50 ms per acquisition against 100 ms; 10 ms gains nothing more).
        Ends STOPPED.  On timeout the scope is stopped and ``ScopeError``
        raised.  Returns seconds waited.

        The scope ignores triggers until its pre-trigger memory is full:
        armed 0.14 s after :SINGle at 1 ms/div, 0.9 s at 100 ms/div, 2.9 s at
        500 ms/div (5.6 s with ``:TIM:REF RIGHT``); a pulse sent 0.2 s after
        :SINGle at 500 ms/div was missed without any error (2026-12-06).
        ``on_armed(seconds)`` is called once it is armed (the latched
        ``:AER?``; :OPER? bit 5 is set for only ~0.1 s) while the acquisition
        still runs - start the stimulus there.  If it has already ended, a
        note says the trigger condition was already there.  A trigger at the
        very instant of arming cannot be told apart: :TER? read then
        sometimes says +1 with nothing triggered.  With ``on_armed`` a
        running scope is stopped first: it re-arms itself all the time, and a
        latched :AER? from before :SINGle made the first poll see "armed"
        before this acquisition had started (2026-12-06).
        """
        if on_armed is not None:
            self.command(":STOP")
            self.query(":AER?")  # clear the latched "armed" (read after the stop)
        self.query(":TER?")  # clear the trigger event register
        t0 = time.monotonic()
        self.command(":SINGle")
        seen_running = triggered = False
        armed = on_armed is None
        while True:
            time.sleep(poll)
            waited = time.monotonic() - t0
            if not armed:
                # no trigger counts before armed
                oper, aer = (int(v) for v in self.query(":OPER?;:AER?").split(";"))
                running = bool(oper & OPER_RUN)
                seen_running = seen_running or running
                if aer:
                    armed = True
                    # :TER? at this instant is no help: it sometimes reads +1 with
                    # nothing triggered (alone too, 2026-12-06), so only "the
                    # acquisition already ended" counts as triggered
                    triggered = not running
                    if triggered:
                        print("note: the acquisition ended as soon as the scope was armed (the "
                              "trigger condition was already there) - on_armed not called", file=sys.stderr)
                    else:
                        on_armed(waited)
            else:
                oper, ter = (int(v) for v in self.query(":OPER?;:TER?").split(";"))
                running = bool(oper & OPER_RUN)
                triggered = triggered or bool(ter)
                seen_running = seen_running or running
            # AUTO sweep may finish without a trigger event; give :SINGle 1 s to start
            if not running and (triggered or seen_running or waited > 1.0):
                if not armed:
                    print("note: the acquisition ended before the scope reported armed "
                          "- on_armed not called", file=sys.stderr)
                return waited
            if waited > timeout:
                self.command(":STOP")
                raise ScopeError(f"no trigger within {timeout:g} s (scope stopped)")

    def check_data_ready(self, source: str | None = None) -> None:
        """Refuse a data query the scope cannot answer (it would hang the link).

        Running in NORMal sweep with no trigger events = no record to deliver
        (waveform data and every :MEASure query wait for one - VMIN and
        COUNter verified over GPIB 2026-12-06); a channel/function that is
        not displayed has no record either.  A trigger latched in :TER?
        before this call (e.g. before a level change) does not count.
        """
        src = (source or "").upper()
        name = None
        if src.startswith(("CHAN", "FUNC", "MATH")):
            name = "FUNCtion" if src.startswith(("FUNC", "MATH")) else self._src(src)
        # one message for the three answers (each separate query costs a round trip)
        qs = ([f":STATus? {name}"] if name else []) + [":OPER?", ":TRIGger:SWEep?"]
        answers = self.query(";".join(qs)).split(";")
        if name and answers.pop(0).strip() not in ("1", "+1"):
            raise ScopeError(f"{source} is not displayed - no record to read "
                             f"(`send ':VIEW {name}'` and acquire again)")
        oper, sweep = answers
        if not int(oper) & OPER_RUN:
            return
        if not sweep.strip().upper().startswith("NORM"):
            return
        self.query(":TER?")  # drop a stale latch: only a trigger from now on counts
        for wait in (0.02, 0.2, 0.4):
            time.sleep(wait)
            if int(self.query(":TER?")):
                return
        raise ScopeError(
            "scope runs in NORMal sweep without triggers - a data or measurement query "
            "would hang the link; take one record first (capture --single --wait / "
            "acquire_single()), fix the trigger or :TRIG:SWE AUTO"
        )

    def trigger_event(self) -> int:
        return int(self.query(":TER?"))

    # -- whole-setup save / restore as text (works under XON) ---------------
    def state(self) -> dict:
        """Readable snapshot of the setup: each subsystem query returns the
        scope's reply (``:CHAN1?`` -> ``:CHAN1:RANG ...;OFFS ...``).

        The replies are recorded verbatim (the ":MEASure:SOURce?" reply can be
        ``CHAN2,NONE``); :meth:`restore_state` drops the bits the scope would
        reject on replay (empty header values, ``,NONE``).

        ``:TRIGger?`` only covers the active trigger mode.
        """
        settings = {}
        for q in STATE_QUERIES:
            try:
                settings[q] = self.query(q, timeout=2.0)
            except ScopeError:  # e.g. POD/DIG on a non-MSO model
                self.transport.reset_input()
        # A transport error (serial.SerialException: dead cable, write timeout)
        # is not caught: a snapshot with silently missing settings would later
        # restore only part of the setup.
        for q, prefix in VALUE_STATE:  # settings the subsystem queries do not report
            try:
                settings[q] = f"{prefix} {self.query(q, timeout=2.0)}"
            except ScopeError:
                self.transport.reset_input()
        self.errors()
        return {"idn": self.idn(), "saved": time.strftime("%Y-%m-%d %H:%M:%S"),
                "running": self.is_running(), "settings": settings}

    def _replay(self, cmd: str) -> None:
        """Send one command of a burst (state restore, chunk route), with a
        pause on the serial link.

        See :attr:`RESTORE_PACE` for what the pause is for; on GPIB it is
        skipped, because EOI tells the scope where each message ends.
        """
        self.command(cmd)
        if self.RESTORE_PACE and isinstance(self.transport, SerialTransport):
            time.sleep(self.RESTORE_PACE)

    def restore_state(self, state: dict):
        """Replay a :meth:`state` snapshot; returns the scope's error list.

        Labels cannot be changed while a serial trigger (SPI/IIC/LIN/CAN) owns
        the channels (-221), so the trigger goes to EDGE first and the saved
        trigger setup is replayed last.
        """
        self._replay(":TRIGger:MODE EDGE")
        trig = state["settings"].get(":TRIGger?")
        for query, cmd in state["settings"].items():
            if query == ":TRIGger?":
                continue
            if query == ":WAVeform?":
                # The reply is compound and its shape varies: "+1000;SOUR
                # CHAN2" while running (bare first value = POINTS), but after
                # *RST ":WAV:UNS 1;VIEW MAIN;...;POIN +2000;SOUR CHAN1"
                # (every segment carries its mnemonic).  Replayed as one line
                # the scope logs -103 Invalid separator, so each segment goes
                # as its own full command.
                for seg in _replayable(cmd).split(";"):
                    seg = seg.strip()
                    if not seg:
                        continue
                    if seg[0] in "+-." or seg[0].isdigit():  # bare value = POINTS
                        self._replay(f":WAVeform:POINTS {seg}")
                    elif seg[0] == ":":
                        self._replay(seg)
                    else:
                        self._replay(f":WAVeform:{seg}")
                continue
            # Subsystem replies are raw scope output; drop the parts the
            # scope would reject on replay (empty header values, ",NONE" -
            # NONE is return-only, setting it gives -241).  VALUE_STATE
            # entries are already "<prefix> <value>" and replay as-is.
            self._replay(_replayable(cmd) if query in STATE_QUERIES else cmd)
        if trig:
            self._replay(_replayable(trig))
        self._replay(":RUN" if state.get("running", True) else ":STOP")
        self.sync()
        return self.errors()

    # -- digital channels (54621D/22D/41D/42D) -----------------------------
    def activity(self, window: float = 0.5) -> dict:
        """Which of D0..D15 toggled during ``window`` s, and their levels now."""
        # A lone ":ACTivity" does not reliably clear edges collected earlier
        # (the first reading in a session showed stale edges) - read once to flush.
        self.query(":ACTivity?")
        self.command(":ACTivity")
        time.sleep(window)
        edges, levels = (int(v) for v in self.query(":ACTivity?").split(","))
        return {f"D{i}": {"toggling": bool(edges >> i & 1), "level": levels >> i & 1}
                for i in range(16)}

    def capture_pod(self, pod: str, points: int | str = 1000, fmt: str | None = None,
                    timeout: float = 30.0):
        """Read POD1 (D0-D7) or POD2 (D8-D15); returns (times, {"Dn": [0/1]}, preamble).

        The pod must be displayed during the acquisition, otherwise its bits
        are undefined (``:PODn:DISPlay 1``, then acquire).
        """
        n = int(pod.upper().replace("POD", ""))
        if self.query(f":POD{n}:DISPlay?").strip() not in ("1", "+1"):
            raise ScopeError(f"POD{n} is not displayed - its bits are undefined; "
                             f"`send ':POD{n}:DISP 1'` (or --enable-digital) and acquire again")
        fmt = (fmt or ("BYTE" if self.binary_safe else "ASCii")).upper()
        self.setup_waveform(f"POD{n}", fmt=fmt, points=points)
        pre = self.preamble()
        self._check_transfer(fmt, pre["points"])
        raw = self.waveform(timeout=timeout, fmt=fmt)
        if fmt.startswith("ASC"):
            codes = [int(round(float(v))) for v in raw.decode("ascii", "replace").split(",")
                     if v.strip()]
        else:
            codes = list(raw[::2] if fmt == "WORD" else raw)
        times = [(i - pre["xreference"]) * pre["xincrement"] + pre["xorigin"]
                 for i in range(len(codes))]
        base = (n - 1) * 8
        bits = {f"D{base + b}": [(c >> b) & 1 for c in codes] for b in range(8)}
        return times, bits, pre

    # -- scope-side FFT ------------------------------------------------------
    def fft(self, source: str = "CHAN1", span: float | None = None,
            center: float | None = None, window: str = "HANNing",
            timeout: float = 20.0, keep: bool = False,
            range_db: float = 160.0, offset_db: float = -40.0):
        """Run the scope's FFT on ``source``; returns (freqs_Hz, dBV_rms, info).

        Takes one fresh acquisition (scope ends as it was: running/stopped).
        Resolution ~ 1 / (10 x s/div) - set the timebase first.  The data is
        quantised to the function's vertical window (8 bits over
        ``range_db`` centred on ``offset_db``), so values pinned at its
        edges are clipped (``info["clipped"]``).  Function settings are
        restored afterwards unless ``keep``.
        """
        saved = [self.query(q) for q in (":FUNCtion?", ":FUNCtion:SOURce?",
                                         ":FUNCtion:WINDow?", ":FUNCtion:SPAN?",
                                         ":FUNCtion:CENTer?")]
        was_running = self.is_running()
        try:
            for cmd in (":FUNCtion:OPERation FFT", f":FUNCtion:SOURce {source}",
                        f":FUNCtion:WINDow {window}", ":FUNCtion:DISPlay 1",
                        f":FUNCtion:RANGe {range_db}", f":FUNCtion:OFFSet {offset_db}"):
                self.command(cmd)
            if span:
                self.command(f":FUNCtion:SPAN {span}")
            if center is not None:
                self.command(f":FUNCtion:CENTer {center}")
            self.acquire_single(timeout=timeout)
            info = {"source": source, "window": self.query(":FUNCtion:WINDow?"),
                    "span": float(self.query(":FUNCtion:SPAN?")),
                    "center": float(self.query(":FUNCtion:CENTer?"))}
            # Service Guide: 0.097656 / (s/div) - the FFT record spans 10.24 divisions
            info["resolution_hz"] = 1.0 / (1.024 * float(self.query(":TIMebase:RANGe?")))
            freqs, db, _ = self.capture("FUNCtion", points=1000, check=False)
            vals = [float(v) for v in db if v is not None]
            lo, hi = offset_db - range_db / 2, offset_db + range_db / 2
            step = range_db / 256
            info["clipped"] = bool(vals) and (max(vals) >= hi - 2 * step
                                              or min(vals) <= lo + 2 * step)
            info["window_dbv"] = (lo, hi)
            # strongest peak: frequency from the trace (refined between its points
            # except for FLATtop), level from the scope's own Maximum - within 0.1 dB
            # of the time-domain rms of DAC sines with both windows, on and between
            # FFT bins, while the 8-bit trace read 0.2-0.9 dB low (2026-12-06)
            tp = fft_peak(freqs, db, interpolate=not info["window"].upper().startswith("FLAT"))
            sp = (self.query_float(":MEASure:XMAX? FUNCtion"),
                  self.query_float(":MEASure:VMAX? FUNCtion"))
            info["trace_peak"], info["scope_peak"] = tp, sp
            info["peak"] = tp
            if tp is not None and sp[1] is not None:
                info["peak"] = (tp[0], sp[1])
        finally:
            if not keep:
                self.command(saved[0])
                self.command(f":FUNCtion:SOURce {saved[1]}")
                self.command(f":FUNCtion:WINDow {saved[2]}")
                self.command(f":FUNCtion:SPAN {saved[3]}")
                self.command(f":FUNCtion:CENTer {saved[4]}")
            if was_running:
                self.command(":RUN")
        return freqs, db, info

    # -- trigger helpers (semantics verified on a 54622D, FW A.02.31) --------
    @staticmethod
    def _src(name: str) -> str:
        """D3 -> DIGital3, 1 -> CHANnel1; CHAN1/DIG3/EXT/LINE pass through."""
        n = name.upper()
        if n.startswith("D") and n[1:].isdigit():
            return "DIGital" + n[1:]
        if n.isdigit():
            return "CHANnel" + n
        return n

    def _trigger(self, mode: str, cmds, sweep: str | None) -> None:
        self.command(f":TRIGger:MODE {mode}")
        for c in cmds:
            self.command(c)
        if sweep:
            self.command(f":TRIGger:SWEep {sweep}")

    def trigger_edge(self, source: str, slope: str = "POS", level: float | None = None,
                     sweep: str | None = None) -> None:
        cmds = [f":TRIGger:EDGE:SOURce {self._src(source)}", f":TRIGger:EDGE:SLOPe {slope}"]
        if level is not None:  # analog only; digital uses the pod threshold
            cmds.append(f":TRIGger:EDGE:LEVel {level}")
        self._trigger("EDGE", cmds, sweep)

    def trigger_glitch(self, source: str, less: float | None = None,
                       greater: float | None = None, polarity: str = "POS",
                       sweep: str | None = None) -> None:
        """Pulse-width trigger; fires at the END of the qualifying pulse.
        less only -> LESS, greater only -> GREaterthan, both -> RANGe."""
        cmds = [f":TRIGger:GLITch:SOURce {self._src(source)}",
                f":TRIGger:GLITch:POLarity {polarity}"]
        if less is not None and greater is not None:
            cmds += [":TRIGger:GLITch:QUALifier RANGe", f":TRIGger:GLITch:RANGe {greater},{less}"]
        elif less is not None:
            cmds += [":TRIGger:GLITch:QUALifier LESSthan", f":TRIGger:GLITch:LESSthan {less}"]
        elif greater is not None:
            cmds += [":TRIGger:GLITch:QUALifier GREaterthan",
                     f":TRIGger:GLITch:GREaterthan {greater}"]
        else:
            raise ScopeError("glitch trigger needs less and/or greater")
        self._trigger("GLITch", cmds, sweep)

    @classmethod
    def pattern_bits(cls, levels: dict):
        """{"D2": 0, "D3": 1, "CHAN1": 1} -> (value, mask) for the pattern
        commands: bits 0-15 = D0-D15, 16/17 = CHAN1/CHAN2."""
        value = mask = 0
        for name, lv in levels.items():
            n = cls._src(name)
            bit = int(n[7:]) if n.startswith("DIGital") else 15 + int(n[-1])
            mask |= 1 << bit
            value |= (1 if lv else 0) << bit
        return value, mask

    def trigger_pattern(self, levels: dict, edge_source: str | None = None,
                        edge: str = "POS", sweep: str | None = None) -> None:
        """``levels`` = {"D2": 0, "D3": 1, "CHAN1": 1, ...}; others don't care.
        Fires when the pattern starts."""
        value, mask = self.pattern_bits(levels)
        # Always send the edge part: without it the scope keeps the previous edge
        # qualifier (even across mode changes) and silently waits for that edge.
        src = self._src(edge_source) if edge_source else "NONE"
        self._trigger("PATTern", [f":TRIGger:PATTern {value},{mask},{src},{edge}"], sweep)

    def trigger_duration(self, levels: dict, less: float | None = None,
                         greater: float | None = None, timeout: float | None = None,
                         outside: bool = False, sweep: str | None = None) -> None:
        """Pattern held for a time.  less / greater / both (= in range, or out of
        range with ``outside``) fire when the pattern is LEFT; ``timeout`` fires
        while the pattern is still present, ``timeout`` after it started."""
        value, mask = self.pattern_bits(levels)
        cmds = [f":TRIGger:DURation:PATTern {value},{mask}"]
        if timeout is not None:
            cmds += [":TRIGger:DURation:QUALifier TIMeout", f":TRIGger:DURation:GREaterthan {timeout}"]
        elif less is not None and greater is not None:
            cmds += [f":TRIGger:DURation:QUALifier {'OUTRange' if outside else 'INRange'}",
                     f":TRIGger:DURation:RANGe {greater},{less}"]
        elif less is not None:
            cmds += [":TRIGger:DURation:QUALifier LESSthan", f":TRIGger:DURation:LESSthan {less}"]
        elif greater is not None:
            cmds += [":TRIGger:DURation:QUALifier GREaterthan",
                     f":TRIGger:DURation:GREaterthan {greater}"]
        else:
            raise ScopeError("duration trigger needs less, greater or timeout")
        self._trigger("DURation", cmds, sweep)

    def trigger_sequence(self, find_levels: dict | None = None, find_edge=None,
                         find_exit: bool = False, trigger_edge=None, count: int = 1,
                         trigger_levels: dict | None = None, trigger_exit: bool = False,
                         reset_levels: dict | None = None, reset_exit: bool = False,
                         reset_on_find_exit: bool = False, reset_timer: float | None = None,
                         sweep: str | None = None) -> None:
        """Two-stage trigger: FIND (pattern entered/exited, or an edge), then
        TRIGGER on the ``count``-th edge or on a pattern; optional RESET back to
        FIND (pattern, find-pattern exit, or timer).  Edges are (source, slope).
        Resources: find = PATT1/EDGE1, trigger = PATT2/EDGE2, so a reset pattern
        needs an edge trigger stage.  The edge count restarts with every new FIND."""
        cmds = []
        if find_levels:
            v, m = self.pattern_bits(find_levels)
            cmds += [f":TRIGger:SEQuence:PATTern1 {v},{m}",
                     f":TRIGger:SEQuence:FIND PATTern1,{'EXITed' if find_exit else 'ENTered'}"]
        elif find_edge:
            cmds += [f":TRIGger:SEQuence:EDGE1 {self._src(find_edge[0])},{find_edge[1]}",
                     ":TRIGger:SEQuence:FIND EDGE1"]
        else:
            raise ScopeError("sequence trigger needs find_levels or find_edge")
        if trigger_edge:
            cmds += [f":TRIGger:SEQuence:EDGE2 {self._src(trigger_edge[0])},{trigger_edge[1]}",
                     ":TRIGger:SEQuence:TRIGger EDGE2,COUNt", f":TRIGger:SEQuence:COUNt {count}"]
        elif trigger_levels:
            v, m = self.pattern_bits(trigger_levels)
            cmds += [f":TRIGger:SEQuence:PATTern2 {v},{m}",
                     f":TRIGger:SEQuence:TRIGger PATTern2,{'EXITed' if trigger_exit else 'ENTered'}"]
        else:
            raise ScopeError("sequence trigger needs trigger_edge or trigger_levels")
        if reset_timer is not None:
            cmds += [f":TRIGger:SEQuence:TIMer {reset_timer}", ":TRIGger:SEQuence:RESet TIMer"]
        elif reset_levels:
            if trigger_levels:
                raise ScopeError("PATTern2 is taken by the trigger stage; use an edge trigger")
            v, m = self.pattern_bits(reset_levels)
            cmds += [f":TRIGger:SEQuence:PATTern2 {v},{m}",
                     f":TRIGger:SEQuence:RESet PATTern2,{'EXITed' if reset_exit else 'ENTered'}"]
        elif reset_on_find_exit:
            if not find_levels:
                raise ScopeError("reset_on_find_exit needs a find pattern")
            cmds.append(":TRIGger:SEQuence:RESet PATTern1,EXITed")
        else:
            cmds.append(":TRIGger:SEQuence:RESet NONE")
        self._trigger("SEQuence", cmds, sweep)

    @staticmethod
    def spi_pattern(data: bytes, msb_first: bool = True):
        """(value, width) for :TRIG:SPI:PATT:DATA.  The scope compares the first
        ``width`` bits after CS with the FIRST bit received as the pattern LSB,
        i.e. bit-reversed against the usual MSB-first notation."""
        bits = []
        for b in data:
            seq = [(b >> k) & 1 for k in range(7, -1, -1)]
            bits += seq if msb_first else seq[::-1]
        return sum(v << i for i, v in enumerate(bits)), len(bits)

    def trigger_spi(self, clk: str, data_src: str, cs: str | None = None,
                    data: bytes = b"\x00", mask: bytes | None = None,
                    cs_active_low: bool = True, clock_slope: str = "POS",
                    timeout: float | None = None, sweep: str | None = None) -> None:
        """Match ``data`` (MSB-first bytes, 4-32 bits) at the START of a frame
        (CS asserted, or after a clock-idle ``timeout``); later bytes never match."""
        value, width = self.spi_pattern(data)
        mval, _ = self.spi_pattern(mask if mask is not None else b"\xff" * len(data))
        if not 4 <= width <= 32:
            raise ScopeError("SPI pattern must be 4..32 bits (1-4 bytes)")
        cmds = [f":TRIGger:SPI:SOURce:CLOCk {self._src(clk)}",
                f":TRIGger:SPI:SOURce:DATA {self._src(data_src)}",
                f":TRIGger:SPI:CLOCk:SLOPe {clock_slope}",
                f":TRIGger:SPI:PATTern:WIDTh {width}",
                f':TRIGger:SPI:PATTern:DATA "0x{value:X}","0x{mval:X}"']
        if cs:
            # short forms: "NOTChipselect" exceeds the 12-char IEEE 488.2 limit (-112)
            cmds += [f":TRIGger:SPI:FRAMing {'NOTC' if cs_active_low else 'CHIP'}",
                     f":TRIGger:SPI:SOURce:FRAMe {self._src(cs)}"]
        else:
            cmds += [":TRIGger:SPI:FRAMing TIMeout",
                     f":TRIGger:SPI:CLOCk:TIMeout {timeout or 10e-6}"]
        self._trigger("SPI", cmds, sweep)

    I2C_TYPES = {"START": "STARt", "STOP": "STOP", "NACK": "NACK", "RESTART": "RESTart",
                 "WRITE": "WRITe7", "READ": "READ7", "WRITE10": "WRITe10",
                 "EEPROM": "READE"}  # "READEeprom" is refused (-224); doc: irregular short forms

    def trigger_i2c(self, scl: str, sda: str, kind: str = "START",
                    addr: int | None = None, data: int | None = None,
                    qualifier: str | None = None, sweep: str | None = None) -> None:
        """kind: START, STOP, NACK, RESTART, WRITE/READ (7-bit addr + FIRST data
        byte; None = don't care), WRITE10 (10-bit addr), EEPROM (read of a
        1010xxx device; ``data`` compared with ``qualifier``).  Verified: wrong
        addr or a later data byte does not fire; WRITE/READ need the address ACKed."""
        cmds = [f":TRIGger:IIC:SOURce:CLOCk {self._src(scl)}",
                f":TRIGger:IIC:SOURce:DATA {self._src(sda)}",
                f":TRIGger:IIC:TRIGger:TYPE {self.I2C_TYPES[kind.upper()]}",
                f":TRIGger:IIC:PATTern:ADDRess {-1 if addr is None else addr}",
                f":TRIGger:IIC:PATTern:DATA {-1 if data is None else data}"]
        if qualifier:  # EEPROM only: EQUal | NOTequal | LESSthan | GREaterthan
            cmds.append(f":TRIGger:IIC:TRIGger:QUALifier {qualifier}")
        self._trigger("IIC", cmds, sweep)

    def trigger_lin(self, source: str, baud: int = 19200, definition: str = "TX",
                    sweep: str | None = None) -> None:
        """Sync break only (2400/9600/19200 Bd); TX/RX/LIN are dominant-low."""
        self._trigger("LIN", [f":TRIGger:LIN:SOURce {self._src(source)}",
                              f":TRIGger:LIN:SIGNal:BAUDrate {baud}",
                              f":TRIGger:LIN:SIGNal:DEFinition {definition}",
                              ":TRIGger:LIN:TRIGger SYNCbreak"], sweep)

    def trigger_can(self, source: str, bitrate: int = 500000, definition: str = "TX",
                    sweep: str | None = None) -> None:
        """Start of frame only - ID/DATA/ERRor need the N2758A module (-220)."""
        self._trigger("CAN", [f":TRIGger:CAN:SOURce {self._src(source)}",
                              f":TRIGger:CAN:SIGNal:BAUDrate {bitrate}",
                              f":TRIGger:CAN:SIGNal:DEFinition {definition}",
                              ":TRIGger:CAN:TRIGger SOF"], sweep)

    # -- annotation / housekeeping -----------------------------------------
    def label(self, channel: str, text: str) -> None:
        """Label CHAN1/CHAN2/D0..D15 (max 6 chars) and show labels."""
        ch = channel.upper()
        if ch.startswith("D") and not ch.startswith("DIG"):
            ch = "DIGital" + ch[1:]
        elif ch.isdigit():
            ch = "CHANnel" + ch
        safe = text.replace('"', "'")[:6]
        self.command(f':{ch}:LABel "{safe}"')
        self.command(":DISPlay:LABel 1")

    def message(self, text: str = "") -> None:
        """Text box in the middle of the screen (``""`` removes it)."""
        safe = text.replace('"', "'")[:254]
        self.command(f':SYSTem:DSP "{safe}"')

    def clock(self) -> str:
        d = [int(v) for v in self.query(":SYSTem:DATE?").split(",")]
        t = [int(v) for v in self.query(":SYSTem:TIME?").split(",")]
        return f"{d[0]:04d}-{d[1]:02d}-{d[2]:02d} {t[0]:02d}:{t[1]:02d}:{t[2]:02d}"

    def set_clock(self, when: time.struct_time | None = None) -> None:
        tm = when or time.localtime()
        self.command(f":SYSTem:DATE {tm.tm_year},{tm.tm_mon},{tm.tm_mday}")
        self.command(f":SYSTem:TIME {tm.tm_hour},{tm.tm_min},{tm.tm_sec}")

    # -- measurements ------------------------------------------------------
    def measure(self, quantity: str, source: str | None = None, retries: int = 1,
                retry_wait: float = 0.4, guard: bool = True) -> float | None:
        """``:MEASure:<quantity>? [source]``; ``None`` when not measurable.

        Every setup change clears the record, so right after one the scope
        answers 9.9E+37 ("no data yet"); ``retries`` asks again after
        ``retry_wait`` before giving up.  ``guard`` (default) first runs
        ``check_data_ready``: running NORMal sweep without triggers leaves
        every :MEASure query unanswered and the link blocked (RS-232: power
        cycle), so None comes back unasked and ``self.note`` says why.  A
        COUNter that comes back invalid gets its reason from
        ``counter_check`` in ``self.note`` (a level outside the signal
        answers 9.9E+37 at once - no hang, GPIB 2026-12-06).
        """
        self.note = None
        if guard:
            try:
                self.check_data_ready()
            except ScopeError as exc:
                self.note = str(exc)
                return None
        cmd = f":MEASure:{quantity}?"
        if source:
            cmd += f" {source}"
        v = None
        for attempt in range(retries + 1):
            v = self.query_float(cmd)
            if v is not None or attempt == retries:
                break
            time.sleep(retry_wait)
        if v is None and guard and quantity.upper().startswith("COUN"):
            # the scope already said "nothing counted": one record explains it
            self.note = self.counter_check(source, tries=1)
        return v

    def counter_check(self, source: str | None = None, tries: int = 4) -> str | None:
        """Why ``:MEASure:COUNter? <source>`` has nothing to count, or None.

        The counter counts crossings of the source's own trigger level
        (``:TRIGger:EDGE:LEVel? <source>``; the pod threshold for Dn) at the
        trigger slope.  Reasons: an analog level outside VMIN..VMAX of up to
        ``tries`` records (their union - a slow signal shows only part of its
        swing per screen), or a digital line that does not toggle.  The scope
        answers 9.9E+37 then, within 0.5 s, running or stopped (GPIB
        2026-12-06); an unanswered COUNter query is the NORMal-sweep-without-
        triggers case ``check_data_ready`` refuses.  No data, channel off or
        EXT -> None (no reason found)."""
        if source is None:
            source = self.query(":MEASure:SOURce?").split(",")[0].strip()
        src = self._src(source)
        up = src.upper()
        if up.startswith("DIG"):
            line = f"D{int(''.join(c for c in up if c.isdigit()))}"
            act = self.activity(window=0.3)[line]
            if act["toggling"]:
                return None
            return (f"{source} does not toggle (stays {act['level']}) - "
                    "the counter counts its threshold crossings")
        if not up.startswith("CHAN"):
            return None
        level = self.query_float(f":TRIGger:EDGE:LEVel? {src}")
        lo = hi = None
        for i in range(tries):
            if i:
                time.sleep(0.15)
            vmin = self.query_float(f":MEASure:VMIN? {src}")
            vmax = self.query_float(f":MEASure:VMAX? {src}")
            if vmin is None or vmax is None:
                continue
            lo = vmin if lo is None else min(lo, vmin)
            hi = vmax if hi is None else max(hi, vmax)
            if level is None or lo < level < hi:
                return None
        if lo is None or level is None:
            return None
        return (f"{source} trigger level {level:g} is outside the signal on screen "
                f"({lo:g}..{hi:g}) - the counter counts crossings of that level; "
                f"set it: send ':TRIGger:EDGE:LEVel <value>,{src}'")

    def measure_medians(self, quantities, source: str | None = None, n: int = 5,
                        gap: float | None = None, timeout: float = 10.0) -> dict:
        """Median of each quantity over ``n`` fresh records ->
        ``{quantity: (median or None, valid readings)}``.

        Needed for VAVerage/VRMS of a periodic signal: the scope computes
        1-13 % of the records over a wrong interval (FW A.02.31, verified
        2026-12-06) and asking a stopped record again repeats the wrong value.
        A running scope is read every ``gap`` s (default 1.5 screen widths,
        at least 0.3 s); a stopped one takes a :SINGle per round (waiting up
        to ``timeout`` s for the trigger) and stays stopped.  ``self.note``
        keeps the last counter-check refusal."""
        quantities = list(quantities)
        running = self.is_running()
        if gap is None:
            gap = max(0.3, 15 * float(self.query(":TIMebase:SCALe?")))
        vals = {q: [] for q in quantities}
        note = None
        for i in range(n):
            if not running:
                self.acquire_single(timeout=timeout)
            elif i:
                time.sleep(gap)
            for q in quantities:
                v = self.measure(q, source)
                note = self.note or note
                if v is not None:
                    vals[q].append(v)
        self.note = note
        out = {}
        for q, v in vals.items():
            s = sorted(v)
            m = len(s) // 2
            med = None
            if s:
                med = s[m] if len(s) % 2 else (s[m - 1] + s[m]) / 2
            out[q] = (med, v)
        return out

    def measure_median(self, quantity: str, source: str | None = None, n: int = 5,
                       gap: float | None = None, timeout: float = 10.0):
        """``measure_medians`` for one quantity -> (median or None, readings)."""
        return self.measure_medians([quantity], source, n, gap, timeout)[quantity]

    def find_pulse_width(self, source: str, polarity: str = "POS", longest: bool = False,
                         lo: float = 5e-9, hi: float = 1.0, wait: float = 1.0,
                         tol: float = 0.05, level: float | None = None):
        """Shortest (or longest) pulse of ``polarity`` on ``source`` by bisecting
        the glitch-trigger threshold: ``LESSthan T`` fires iff a pulse < T exists,
        ``GREaterthan T`` iff one > T exists.  NEG polarity = low pulses (gaps).
        Each step waits up to ``wait`` s for a trigger, so ``wait`` must cover
        the repetition period of the event.  Returns ``(lower, upper)`` bounds in
        seconds, or None when no pulse in [lo, hi] exists.  The trigger setup
        and run state are restored afterwards."""
        lo, hi = max(lo, 5e-9), min(hi, 10.0)  # glitch qualifier range
        if not lo < hi:
            raise ScopeError("pulse-width search needs 5 ns <= lo < hi <= 10 s")
        saved = [_replayable(self.query(":TRIGger?")), self.query(":TRIGger:SWEep?")]
        was_running = self.is_running()

        def fires(t):
            if longest:
                self.trigger_glitch(source, greater=t, polarity=polarity, sweep="NORMal")
            else:
                self.trigger_glitch(source, less=t, polarity=polarity, sweep="NORMal")
            if level is not None:
                self.command(f":TRIGger:GLITch:LEVel {level}")
            try:
                self.acquire_single(timeout=wait)
                return True
            except ScopeError:
                return False

        try:
            # bracket: for "shortest" lo must not fire and hi must; reversed for "longest"
            if longest:
                if not fires(lo):
                    return None
                if fires(hi):
                    return (hi, float("inf"))
            else:
                if not fires(hi):
                    return None
                if fires(lo):
                    return (0.0, lo)
            a, b = lo, hi
            while b / a > 1 + tol:
                mid = math.sqrt(a * b)  # bisect on a log scale
                if fires(mid) != longest:
                    b = mid   # shortest: a pulse < mid exists
                else:
                    a = mid   # longest: a pulse > mid exists
            return (a, b)
        finally:
            self.command(":TRIGger:MODE EDGE")
            self.command(saved[0])
            self.command(f":TRIGger:SWEep {saved[1]}")
            self.command(":RUN" if was_running else ":STOP")

    def define_delay(self, edge1: str = "+1", edge2: str = "+1",
                     sources: str = "CHANnel1,CHANnel2") -> None:
        """Edges used by ``:MEASure:DELay?`` (e.g. "+1","-1" = rising -> next
        falling = positive pulse width on one channel).  FW quirk: a definition
        with a falling edge returns -221 until a DELay? query and :MEASure:CLEar
        have been done - this helper does both (it clears on-screen measurements)."""
        self.command(f":MEASure:SOURce {sources}")
        self.query(f":MEASure:DELay? {sources}")
        self.command(":MEASure:CLEar")
        self.command(f":MEASure:DEFine DELay,{edge1},{edge2}")
        errs = self.errors()
        if errs:
            raise ScopeError(f"DEFine DELay,{edge1},{edge2} refused: {errs}")

    def define_thresholds(self, spec: str) -> str:
        """Levels for edge-based measurements (rise/fall, width, period,
        delay...): ``"STANdard"`` (10/50/90 %), ``"PERCent,80,50,20"`` or
        ``"ABSolute,2.5,1.65,0.8"`` (upper,middle,lower in V).  Stays set on
        the scope (it is part of the setup); returns ``:MEAS:DEF? THR``."""
        parts = [p.strip() for p in spec.split(",")]
        mode = parts[0].upper()
        if mode.startswith("STAN") and len(parts) == 1:
            self.command(":MEASure:DEFine THResholds,STANdard")
        elif mode[:3] in ("PER", "ABS") and len(parts) == 4:
            u, m, low = (float(v) for v in parts[1:])
            if not u > m > low:
                raise ScopeError(f"thresholds must be upper > middle > lower: {spec}")
            if mode.startswith("PER") and not (0 <= low and u <= 100):
                raise ScopeError(f"percent thresholds must lie in 0..100: {spec}")
            kind = "PERCent" if mode.startswith("PER") else "ABSolute"
            self.command(f":MEASure:DEFine THResholds,{kind},{u:g},{m:g},{low:g}")
        else:
            raise ScopeError(f"thresholds: STANdard, PERCent,u,m,l or ABSolute,u,m,l - got {spec!r}")
        errs = self.errors()
        if errs:
            raise ScopeError(f"DEFine THResholds refused: {errs}")
        return self.query(":MEASure:DEFine? THResholds").strip()

    def measure_source(self, source: str) -> None:
        self.command(f":MEASure:SOURce {source}")

    def measure_clear(self) -> None:
        self.command(":MEASure:CLEar")

    # -- waveform ----------------------------------------------------------
    def setup_waveform(
        self,
        source: str = "CHAN1",
        fmt: str = "BYTE",
        points: int | str | None = None,
        byteorder: str = "LSBFirst",
    ) -> None:
        """Source, format, points (and byte order) in one program message."""
        cmds = [f":WAVeform:SOURce {source}", f":WAVeform:FORMat {fmt.upper()}"]
        if points is not None:
            cmds.append(f":WAVeform:POINts {points}")
        if fmt.upper() == "WORD":
            cmds.append(f":WAVeform:BYTeorder {byteorder}")
        self.command(";".join(cmds))

    def preamble(self) -> dict:
        """Return the 10-element waveform preamble as a dict of floats."""
        resp = self.query(":WAVeform:PREamble?")
        parts = [p.strip() for p in resp.split(",")]
        if len(parts) < len(PREAMBLE_KEYS):
            raise ScopeError(f"short preamble: {resp!r}")
        return {k: float(v) for k, v in zip(PREAMBLE_KEYS, parts)}

    def waveform(self, timeout: float = 30.0, fmt: str | None = None) -> bytes:
        """Raw ``:WAVeform:DATA?`` payload (format set by ``setup_waveform``;
        pass it as ``fmt`` to save the ``:WAVeform:FORMat?`` round trip)."""
        fmt = (fmt or self.query(":WAVeform:FORMat?")).upper()
        return self.queryblock(":WAVeform:DATA?", timeout=timeout,
                               binary=not fmt.startswith("ASC"))

    max_transfer_s = 600.0  # refuse longer waveform transfers (see _check_transfer)

    def _check_transfer(self, fmt: str, points: int | None = None) -> None:
        """Estimate the transfer time of the selected record; refuse if too long.
        ``points`` = the preamble's count (else ``:WAVeform:POINts?`` is asked)."""
        baud = getattr(self.transport, "baudrate", None)
        if not baud:
            return
        n = int(points) if points is not None else int(float(self.query(":WAVeform:POINts?")))
        key = "ASCII" if fmt.upper().startswith("ASC") else fmt.upper()
        est = n * BYTES_PER_POINT.get(key, 1) * 10 / baud
        if est > 30:
            print(f"note: {n} points ~ {est:.0f} s transfer at {baud} Bd", file=sys.stderr)
        if est > self.max_transfer_s:
            raise ScopeError(f"{n} points would take ~{est:.0f} s (> {self.max_transfer_s:.0f} s); "
                             "use fewer points or raise max_transfer_s / --max-transfer")

    def capture(self, source: str = "CHAN1", points: int | str = 1000,
                fmt: str | None = None, timeout: float = 30.0, check: bool = True):
        """Read the current acquisition of ``source``.

        Returns ``(times, volts, preamble)``; for POD1/POD2 ``volts`` is a dict
        ``{"D0": [0/1, ...], ...}``.  ``fmt`` defaults to BYTE on a binary-safe
        link and ASCii under XON (13 bytes/point: 1000 points take ~14 s at
        9600 Bd).  Call :meth:`acquire_single` first for a fresh, frozen
        record of all channels taken at the same instant; ``points="MAXimum"``
        then gives the whole memory (up to 1 M points/channel here, ~3 min
        per channel at 57600 Bd).
        """
        if check:
            self.check_data_ready(source)
        if source.upper().startswith("POD"):
            return self.capture_pod(source, points=points, fmt=fmt, timeout=timeout)
        chosen = fmt is not None
        fmt = (fmt or ("BYTE" if self.binary_safe else "ASCii")).upper()
        self.setup_waveform(source, fmt=fmt, points=points)
        pre = self.preamble()
        fmt = self._record_notes(pre, fmt, chosen, points)
        self._check_transfer(fmt, pre["points"])
        raw = self.waveform(timeout=timeout, fmt=fmt)
        times, volts = decode_waveform(pre, raw, fmt=fmt)
        return times, volts, pre

    #: biggest averaged record still switched to WORD automatically
    AVER_WORD_MAX = 100_000

    def _record_notes(self, pre: dict, fmt: str, chosen: bool, points) -> str:
        """Adapt the format to the record type (preamble ``type``: 0 normal,
        1 peak, 2 average/high-res) and say what the record is.

        Averaged and high-res data carry 12 bits (16 low-byte values seen in
        WORD, 2026-12-06), which BYTE truncates to 8: a defaulted BYTE becomes
        WORD up to :attr:`AVER_WORD_MAX` points.  An average with COUNt > 1
        holds at most 2000 points even for MAXimum.  PEAK data are (min, max)
        pairs, see :func:`peak_envelope`."""
        kind = int(pre["type"])
        if kind == 2 and fmt == "BYTE" and not chosen and pre["points"] <= self.AVER_WORD_MAX:
            self.command(":WAVeform:FORMat WORD;:WAVeform:BYTeorder LSBFirst")
            fmt = "WORD"
            pre.update(self.preamble())     # the y scaling differs for WORD
        if kind == 2 and pre["count"] > 1 and str(points).upper().startswith("MAX"):
            print(f"note: averaged record ({pre['count']:.0f} averages) holds only "
                  f"{pre['points']:.0f} points; the full memory needs :ACQ:TYPE NORMal "
                  f"or :ACQ:COUNt 1 (high-res)", file=sys.stderr)
        if kind == 1:
            print("note: PEAK record - the values come in (min, max) pairs, one pair "
                  "per 2 x xincrement; split them with peak_envelope() (capture CSV "
                  "writes <src>_min/<src>_max)", file=sys.stderr)
        return fmt

    def screen_image(self, fmt: str | None = None, area: str = "SCReen",
                     timeout: float = 20.0) -> bytes:
        """``:DISPlay:DATA? <fmt>,<area>`` (binary; needs DTR).

        SCReen: full 512x349 8-bit grey display - TIFF (PackBits, 22-57 kB,
        7-14 s at 57600 Bd) or BMP (~180 kB, ~38 s, same pixels).  The scope
        packs the TIFF slowly (~8 kB/s), so over GPIB the bigger BMP is faster
        (2.0 s against 3.1 s); the default is BMP on GPIB, TIFF elsewhere.
        GRATicule: trace area only, 1-bit TIFF only (BMP gives ``-221 Settings
        conflict`` and no reply), ~9.5 kB, 2 s (0.25 s over GPIB).
        """
        if fmt is None:
            gpib = getattr(self.transport, "handshake", "") == "GPIB"
            fmt = "BMP" if gpib and area.upper().startswith("SCR") else "TIFF"
        if area.upper().startswith("GRAT") and fmt.upper() != "TIFF":
            raise ScopeError("GRATicule data is TIFF only")
        return self.queryblock(f":DISPlay:DATA? {fmt},{area}", timeout=timeout)

    # -- trace (pixel) memories PMEM0-2 = INTERN_0-2 in Save/Recall ---------
    def read_trace(self, n: int, timeout: float = 20.0) -> bytes | None:
        """TIFF (1024x256, 1 bit) of trace memory ``n``; None when it is empty
        (the scope then answers nothing and logs -250 Mass storage error)."""
        self.command(f":DISPlay:SOURce PMEMory{n}")
        try:
            return self.queryblock(":DISPlay:DATA?", timeout=timeout)
        except ScopeError:
            self.transport.reset_input()
            self.errors()
            return None

    def write_trace(self, n: int, tiff: bytes, pace: float | None = None,
                    verify: bool = True, attempts: int = 3,
                    scratch: int | None = None) -> None:
        """Store a TIFF (from :meth:`read_trace`) in trace memory ``n``.

        The scope stores the file as sent - over GPIB it reads back
        byte-identical (measured on every variant tried, 2026-12-05); over
        RS-232 one extra byte (any value) is appended, which decodes and
        draws the same (2026-12-06).  It does not validate the file at write
        time: a broken PackBits strip is accepted with "+0,No error" and only
        fails at render time with +107 "Invalid trace file".  The file must
        still be in the scope's native format (1024x256, 1 bit, PackBits
        32773, photometric 0, 12 tags) or the memory will not draw.

        Over GPIB a TIFF fits the scope's 2048-byte input buffer directly up
        to 2030 bytes: the short-form ``:DISP:DATA`` command is deliberate
        (the long form costs 3 bytes and misses the buffer for 2028-byte
        traces).  A BIGGER trace is restored the same way a big picture is
        drawn - in chunks that are merged on the scope (``:MERGe``), which
        encodes the copy itself, so the memory ends up holding the whole file
        regardless of size (verified 2026-12-05: a 4645 B PMEM2 backup read
        back pixel-identical).  That route is slower (~0.7 s per chunk) and
        needs a temporarily clean display, so a file that fits stays direct.

        Over RS-232 a trace of any size goes in one message, but the scope
        corrupts a block that holds 2000 bytes in a row without a 0xFF byte
        (``pmem.RS232_MAX_RUN``) - which a scope-made trace bigger than
        ~2 kB usually does.  Such a file is re-encoded first
        (``pmem.rs232_tiff``: the same pixels, a few rows carrying a 0xFF,
        a few bytes longer); only pixels that cannot carry one (~14 rows of
        noise in a row) fall back to the chunk route.  See
        :meth:`_direct_tiff`.

        The chunk route borrows a second pixel memory as scratch and puts it
        back afterwards (see :meth:`_borrow_scratch`); ``scratch`` picks it
        explicitly.  When both other memories hold traces that cannot be
        written back in one message the restore is refused unless
        ``scratch`` is given (that memory is then lost).
        """
        if not self.binary_safe:
            raise ScopeError("writing a trace memory sends binary data; needs DTR")
        import pmem
        direct = self._direct_tiff(tiff)
        gpib = self._trace_budget() is not None
        if direct is None and tiff[:4] == b"MM\x00\x2a":
            raw = pmem.decode_native(tiff)[2]
            why = (f"does not fit one GPIB transfer ({self._trace_budget()} B "
                   f"max)" if gpib else
                   f"has rows that cannot carry the 0xFF byte RS-232 needs "
                   f"every {pmem.RS232_MAX_RUN} B")
            print(f"note: trace TIFF {len(tiff)} B {why}; restoring it in "
                  f"{len(pmem.chunk_rows(raw))} chunks merged on the scope "
                  f"(~0.7 s each)", file=sys.stderr)
            self._write_trace_accumulated(n, raw, pace=pace, verify=verify,
                                          attempts=attempts, scratch=scratch)
            return
        if direct is None and not gpib:
            raise ScopeError(
                f"trace file {len(tiff)} B is not a native TIFF and holds "
                f"{pmem.max_run(tiff)} B in a row without a 0xFF byte - RS-232 "
                f"would store it corrupt and it cannot be re-encoded")
        if direct is None:
            direct = tiff           # not native: GPIB refuses it below
        elif direct is not tiff:
            print(f"note: trace TIFF re-encoded for RS-232 ({len(tiff)} -> "
                  f"{len(direct)} B, same pixels): the scope corrupts 2000 B "
                  f"in a row without a 0xFF byte", file=sys.stderr)
        self._write_direct(n, direct)

    def _write_direct(self, n: int, tiff: bytes) -> None:
        """One ``:DISP:DATA`` message with ``tiff``, verbatim, into memory ``n``."""
        self.command(f":DISPlay:SOURce PMEMory{n}")
        try:
            self.transport.write(b":DISP:DATA " + encode_block(tiff))
        except ScopeError as exc:
            if self._trace_budget() is None:
                raise
            raise ScopeError(
                f"trace TIFF {len(tiff)} B does not fit one transfer "
                f"(scope input buffer 2048 B, max ~2030 B of TIFF over GPIB); "
                f"use write_picture() to split it over PMEM0-2, or restore "
                f"this trace over RS-232") from exc
        self.sync()

    def _write_one(self, n: int, tiff: bytes) -> None:
        """Write ``tiff`` in ONE message (re-encoded for RS-232 if needed);
        never the chunk route - for the chunk route's own writes."""
        direct = self._direct_tiff(tiff)
        if direct is None:
            raise ScopeError(f"a {len(tiff)} B trace cannot be written in one "
                             f"message on this link")
        self._write_direct(n, direct)

    def _trace_budget(self) -> int | None:
        """Biggest native TIFF one ``:DISP:DATA`` write can carry; None when
        the link has no such limit.

        GPIB: the scope takes one EOI-terminated transfer of ``MAX_WRITE``
        (2048) B, and ``:DISP:DATA `` (11 B) + ``#4nnnn`` (6 B) + NL leave
        2030 B (``pmem.MAX_TIFF``).  RS-232 has no ``MAX_WRITE``: the DTR
        handshake paces the scope's input buffer, so a trace of any size
        goes in one message - but see :meth:`_direct_tiff` for the 0xFF rule.
        """
        limit = getattr(self.transport, "MAX_WRITE", None)
        return None if limit is None else limit - 18

    def _direct_tiff(self, tiff: bytes) -> bytes | None:
        """What one ``:DISP:DATA`` message sends for ``tiff`` on this link,
        or None when the trace needs the chunk route.

        GPIB: the file itself when it fits one transfer
        (:meth:`_trace_budget`).  RS-232 (``BLOCK_RUN_LIMIT``): the file, or
        the same pixels re-encoded with a 0xFF byte at least every
        ``pmem.RS232_MAX_RUN`` bytes (``pmem.rs232_tiff``); None when the
        pixels cannot carry them or the file is not a native TIFF.  Any other
        transport: the file.
        """
        import pmem
        budget = self._trace_budget()
        if budget is not None:
            return tiff if len(tiff) <= budget else None
        if getattr(self.transport, "BLOCK_RUN_LIMIT", None) is None:
            return tiff
        try:
            return pmem.rs232_tiff(tiff)
        except ValueError:
            return None

    def _borrow_scratch(self, n: int,
                        scratch: int | None = None) -> tuple[int, bytes | None]:
        """The memory the chunk route may borrow, and its current trace.

        Restoring memory ``n`` in chunks needs a second memory to show each
        chunk from - and that memory is overwritten.  It is put back after,
        so the best scratch is one whose trace can be written back in one
        message (verbatim over GPIB, the same pixels over RS-232), then an
        empty one (it is left blank - a memory cannot be made empty again).
        Before 2026-12-06 PMEM0 (or PMEM1) was simply overwritten.  When both
        candidates hold a bigger trace, refuse: nothing is written yet, and
        the caller can name the memory to sacrifice with ``scratch``.
        """
        if scratch is not None:
            if scratch == n or scratch not in (0, 1, 2):
                raise ScopeError(f"scratch must be a pixel memory other than {n}")
            return scratch, self.read_trace(scratch)
        cands = [(m, self.read_trace(m)) for m in (0, 1, 2) if m != n]
        fits = sorted((len(d), m, d) for m, d in cands
                      if d is not None and self._direct_tiff(d) is not None)
        if fits:
            return fits[0][1], fits[0][2]
        empty = [m for m, d in cands if d is None]
        if empty:
            return empty[0], None
        sizes = " and ".join(f"PMEM{m} ({len(d)} B)" for m, d in cands)
        gpib = self._trace_budget() is not None
        raise ScopeError(
            f"restoring PMEM{n} in chunks needs a scratch memory, but "
            f"{sizes} both hold traces that cannot be written back in one "
            f"message{' over GPIB' if gpib else ''}; save them first (trace "
            f"save) and pass scratch=<memory> / --scratch N to sacrifice "
            f"one{', or restore over RS-232' if gpib else ''}")

    def _write_trace_accumulated(self, n: int, raw: bytes,
                                 pace: float | None = None,
                                 verify: bool = True,
                                 attempts: int = 3,
                                 scratch: int | None = None) -> None:
        """Restore a trace memory of ANY size in chunks (GPIB; RS-232 only for
        pixels that cannot carry the 0xFF bytes it needs).

        The same trick as :meth:`_write_picture_accumulated`, but the target
        is an arbitrary memory: every chunk goes into a scratch memory, the
        display shows the target and the scratch, and ``:MERGe PMEMoryN``
        folds the result back into the target.  Only the pixel memories may
        be on screen while that runs (a live channel trace would be merged
        into the file as ink), so the channels are blanked and put back, and
        so is the scratch memory (:meth:`_borrow_scratch`).

        ``attempts`` re-runs the whole accumulation when the read-back does
        not match.  A ``:MERGe`` the scope drops loses that band's pixels:
        measured 2026-12-07 over RS-232, the 5766 B dither trace lost 3 of
        its 4 bands once (bench.py run), traced to unpaced command bursts
        overflowing the input buffer (-113, see :meth:`_accumulate_trace`);
        not reproduced in nine dedicated rounds.  Re-running is the safety
        net the old error message asked the caller for ("try the restore
        again") while nothing did it.
        """
        import pmem
        tries = max(1, attempts)
        again = None
        for attempt in range(1, tries + 1):
            self._accumulate_trace(n, raw, pace, scratch)
            if not verify:
                return
            again = self.read_trace(n)
            if again is None:
                raise ScopeError(f"trace memory {n} did not keep the restore")
            if pmem.decode_native(again)[2] == raw:
                return
            if attempt < tries:
                print(f"note: PMEM{n} came back incomplete after attempt "
                      f"{attempt}; re-running the chunk restore",
                      file=sys.stderr)
        back = pmem.decode_native(again)[2]
        missing = (sum(bin(b).count("1") for b in raw)
                   - sum(bin(b).count("1") for b in back))
        raise ScopeError(
            f"trace memory {n} came back with {missing} pixels missing after "
            f"{tries} attempts; a command was lost (errors(): -113 on RS-232) "
            f"or the overlay was still being drawn")

    def _accumulate_trace(self, n: int, raw: bytes, pace: float | None,
                          scratch: int | None) -> None:
        """One pass of the chunk route (see :meth:`_write_trace_accumulated`).

        Every command goes through :meth:`_replay`: on RS-232 a burst of
        ``:VIEW``/``:BLANK``/``:MERGe`` sent back to back overflows the
        scope's input buffer and the mangled command is lost (the scope
        answers -113, and a lost ``:MERGe`` loses that band's pixels -
        measured 2026-12-07).
        """
        import pmem
        scratch, saved = self._borrow_scratch(n, scratch)
        srcs = ("CHANnel1", "CHANnel2", "POD1", "POD2")
        shown = [src for src in srcs
                 if self.query(f":STATus? {src}").strip() in ("1", "+1")]
        blank = pmem.native_tiff(pmem.PMEM_W, pmem.PMEM_H,
                                 bytes(pmem.FRAME_BYTES))
        try:
            self._write_one(n, blank)
            self._write_one(scratch, blank)
            for src in shown:
                self._replay(f":BLANK {src}")
            for rows in pmem.chunk_rows(raw):
                self._write_one(scratch, pmem.band_tiff(raw, rows))
                self._merge_chunk(n, scratch, pace)
            self._replay(":CDISplay")
            self._replay(f":VIEW PMEMory{n}")
            time.sleep(self.VIEW_PACE if pace is None else pace)
        finally:
            for src in shown:
                self._replay(f":VIEW {src}")
            # put the borrowed memory back (it fits one message)
            if saved is not None and self._direct_tiff(saved) is not None:
                self._write_one(scratch, saved)
            elif saved is None:
                self._write_one(scratch, blank)     # was empty: leave it blank
            else:
                print(f"warning: PMEM{scratch} ({len(saved)} B) was used as the "
                      f"scratch memory and cannot be put back in one message",
                      file=sys.stderr)
            self._replay(f":DISPlay:SOURce PMEMory{n}")

    #: seconds between the ``:VIEW`` commands of a multi-memory picture.
    #: The scope draws the pixel-memory overlays asynchronously; sending the
    #: commands back to back commits a partly drawn composite (measured
    #: 2026-12-05: 9 of 20 rounds wrong, with 40..364 pixels missing).
    #: With this pause in between: 0 of 20 rounds wrong.
    VIEW_PACE = 0.4
    #: chunk route: pause after showing the growing target memory, and after
    #: :MERGe.  Measured 2026-12-06 over GPIB (25-26 chunks of a 36 k-pixel
    #: trace and of 131 k pixels of noise): 0.15 s lost 657 pixels, 0.2 s
    #: none (12 rounds); the chunk itself needs no pause, *OPC? does not wait
    #: for the drawing.  The scope's own work is ~0.48 s per chunk.
    CHUNK_VIEW_PACE = 0.3
    MERGE_PACE = 0.1
    #: Restore: pause between the replayed commands on the SERIAL link only.
    #: Sent back to back, the scope's input buffer can overflow mid-line and the
    #: remainder is parsed as a new, unknown header (-113 Undefined header) or
    #: as a bad separator (-103).  Measured 2026-12-07 over RS-232 at 57600 Bd
    #: on a 40-command restore: 3 of 8 runs posted a command error, with a
    #: 0.01 s pause in between: 0 of 8.  Re-measured 2026-12-08: the overflow
    #: did not come back - 36 unpaced bursts (8 with handshake DTR, 8 with
    #: NONE, 20 back to back) posted 0 errors, and Windows never showed it
    #: (0/8 unpaced; the 12-07 Linux runs may have had no RTS/CTS - that
    #: host's config said handshake NONE).  So the pause is OFF by default:
    #: on Linux it added ~0.43 s to every RS-232 state restore (0.63 s ->
    #: 1.07 s for ~47 commands, ~1.8 kB).  If -113/-103 turn up again on a
    #: serial host (Scope.RESTORE_PACE = 0.01 brings the pause back), the
    #: recovery paths already re-run what was lost: ``_write_trace_accumulated``
    #: re-runs a chunk restore whose read-back does not match.
    #: GPIB frames every message with EOI, so it never needs a pause (hence the
    #: isinstance check, not a flat sleep).
    RESTORE_PACE = 0.0

    def _merge_chunk(self, target: int, scratch: int,
                     pace: float | None = None) -> None:
        """Show ``target`` + the chunk in ``scratch`` and fold both into
        ``target`` (``:MERGe``).  :CDISplay is the only way to un-show a
        memory (:VIEW is idempotent, not a toggle), and rewriting a shown
        memory does not redraw it, so every chunk starts from a clean
        display."""
        self._replay(":CDISplay")
        self._replay(f":VIEW PMEMory{target}")
        time.sleep(self.CHUNK_VIEW_PACE if pace is None else pace)
        self._replay(f":VIEW PMEMory{scratch}")
        self._replay(f":MERGe PMEMory{target}")
        time.sleep(self.MERGE_PACE)

    def _blank_screen(self) -> None:
        """Clean display: no pixel memory shown, no channel/pod traces."""
        self._replay(":CDISplay")
        for src in (":BLANK CHANnel1", ":BLANK CHANnel2",
                    ":BLANK POD1", ":BLANK POD2"):
            self._replay(src)

    def _show_memories(self, memories, pace: float | None = None) -> None:
        """Turn on the given pixel memories, paced (see :attr:`VIEW_PACE`)."""
        if pace is None:
            pace = self.VIEW_PACE
        for i in memories:
            self.command(f":VIEW PMEMory{i}")
            if pace:
                time.sleep(pace)

    def screen_frame(self, timeout: float = 30.0) -> bytes:
        """The trace area as a packed 1-bit frame (1024x256, sample 1 = BLACK).

        This is the ``:DISPlay:DATA? TIFF,GRATicule`` oracle: a native TIFF of
        the trace area that maps 1:1 onto the pixel-memory frame.  It shows
        what the scope actually put on the screen, so it is the reference for
        checking a picture.
        """
        import pmem
        data = self.screen_image(area="GRATicule", timeout=timeout)
        return pmem.decode_native(data)[2]

    def write_picture(self, picture: bytes, clear: bool = True,
                      show: bool = True, timeout: float = 20.0,
                      pace: float | None = None,
                      verify: bool = True, attempts: int = 3,
                      merge: bool = False,
                      accumulate: bool = False) -> list[int]:
        """Put a 1024x256 picture on the scope screen.

        ``picture`` is either a native TIFF (as returned by :meth:`read_trace`
        or built by ``pmem.native_tiff``) or a packed 1-bit frame (32768 B,
        sample 1 = BLACK).  A picture that fits one GPIB transfer goes into
        PMEM0; a bigger one is split by rows over as many memories as it
        needs (PMEM0-2) - the scope ORs them together, white is transparent,
        so the screen shows the picture unchanged (verified pixel-exact
        against the GRATicule oracle).  Over RS-232 (no transfer limit, see
        :meth:`_trace_budget`) every picture goes whole into PMEM0, re-encoded
        with the 0xFF bytes RS-232 needs (:meth:`write_trace`); a picture
        whose rows cannot carry them (noise) goes the chunk route below.

        ``clear=True`` (the default) gives a clean screen: ``:CDISplay``
        clears the display and the persistence (the memory *contents* stay),
        and the channels and pods are blanked (``:BLANK``) so their traces do
        not run through the picture.  With ``clear=False`` the picture is laid
        over whatever the scope is showing.

        The ``:VIEW`` commands are paced (:attr:`VIEW_PACE`) - the scope
        draws the overlays asynchronously and commits a partly drawn
        composite when they arrive back to back.  With ``verify=True`` (the
        default) the result is then checked against the GRATicule oracle and
        re-shown if it does not match, up to ``attempts`` times; a picture
        that still does not come out pixel-exact raises ScopeError.  The
        check needs a clean screen, so it is skipped with ``clear=False``.

        ``merge=True`` ends with the picture in ONE memory: the memories are
        shown, the finished display is copied back into PMEM0 with
        ``:MERGe`` (the scope then holds the whole picture as one native
        TIFF - 2999 B for a full 1024x256 picture) and only that memory is
        shown.  A single overlay is drawn exactly, so this is the safest
        form on screen; PMEM1-2 are blanked afterwards.  It needs a clean
        screen (``clear=True``), because ``:MERGe`` copies what is on it.

        A picture that does not fit into three memories (a dense one needs
        ~33 kB) is sent in 2030-B chunks that are merged on the scope
        (``:MERGe``), so even a full-screen noise picture reaches the scope
        over GPIB; ``accumulate=True`` forces that route.  It is slower
        (~0.7 s per chunk) but ends with the whole picture in PMEM0.

        Returns the memory numbers that carry the picture.
        """
        import pmem
        raw = pmem.as_frame(picture)
        if accumulate:
            if not show:
                raise ScopeError("accumulate needs the picture to be shown")
            return self._write_picture_accumulated(raw, pace=pace,
                                                    verify=verify,
                                                    attempts=attempts)
        budget = self._trace_budget()
        try:
            # no transfer limit (RS-232): the whole picture is one band
            bands = pmem.split_bands(raw, budget=budget or 1 << 30)
        except ValueError as exc:
            if not show:
                raise ScopeError(str(exc)) from exc
            print(f"note: {exc}; sending the picture in chunks and merging "
                  f"it on the scope", file=sys.stderr)
            return self._write_picture_accumulated(raw, pace=pace,
                                                    verify=verify,
                                                    attempts=attempts)
        if show and any(self._direct_tiff(t) is None for _r, t in bands):
            # RS-232 only (GPIB bands always fit): noise-like rows
            print(f"note: the picture has rows that cannot carry the 0xFF "
                  f"byte RS-232 needs every {pmem.RS232_MAX_RUN} B; sending "
                  f"it in chunks and merging it on the scope", file=sys.stderr)
            return self._write_picture_accumulated(raw, pace=pace,
                                                    verify=verify,
                                                    attempts=attempts)
        used = []
        for i, (_rows, tiff) in enumerate(bands):
            self.write_trace(i, tiff)
            used.append(i)
        if not show:
            return used
        if clear:
            self._blank_screen()
        if merge and clear and len(used) > 1:
            self._show_memories(used, pace=pace)
            if verify:
                self._verify_picture(raw, used, pace=pace, attempts=attempts)
            self._replay(":MERGe PMEMory0")
            time.sleep(0.5)
            self._blank_screen()
            self._show_memories([0], pace=pace)
            try:
                if verify:
                    self._verify_picture(raw, [0], pace=pace, attempts=attempts)
            except ScopeError:
                # the merged memory did not come out right - back to the
                # plain picture in the separate memories
                for i, (_rows, tiff) in enumerate(bands):
                    self.write_trace(i, tiff)
                self._blank_screen()
                self._show_memories(used, pace=pace)
                self._verify_picture(raw, used, pace=pace, attempts=attempts)
                return used
            for i in used[1:]:
                self.write_trace(i, pmem.native_tiff(pmem.PMEM_W, pmem.PMEM_H,
                                                     bytes(pmem.FRAME_BYTES)))
            return [0]
        self._show_memories(used, pace=pace)
        if verify and clear:
            self._verify_picture(raw, used, pace=pace, attempts=attempts)
        return used

    def _write_picture_accumulated(self, raw: bytes, pace: float | None = None,
                                   verify: bool = True,
                                   attempts: int = 3) -> list[int]:
        """Send a picture of any size in 2030-B chunks, merged on the scope.

        PMEM0 is the accumulator: every chunk (a band of rows whose native
        TIFF fits one GPIB transfer) is written into PMEM1, the display shows
        both memories, and ``:MERGe PMEMory0`` copies the finished display
        into PMEM0 - which the scope encodes itself, so PMEM0 ends up holding
        the whole picture as one native TIFF (33 kB of noise measured).  The
        picture therefore does not have to fit into three memories, and it
        does not need RS-232.
        """
        import pmem
        chunks = pmem.chunk_rows(raw)
        blank = pmem.native_tiff(pmem.PMEM_W, pmem.PMEM_H,
                                 bytes(pmem.FRAME_BYTES))
        self._write_one(0, blank)
        self._write_one(1, blank)
        self._blank_screen()
        self._show_memories([0], pace=pace)
        for rows in chunks:
            self._write_one(1, pmem.band_tiff(raw, rows))
            self._merge_chunk(0, 1, pace)
        self._blank_screen()
        self._show_memories([0], pace=pace)
        if verify:
            self._verify_picture(raw, [0], pace=pace, attempts=attempts)
        return [0]

    def _verify_picture(self, raw: bytes, used, pace: float | None = None,
                        attempts: int = 3) -> None:
        """Re-show the picture until the screen matches it exactly."""
        shown = None
        for attempt in range(1, max(1, attempts) + 1):
            time.sleep(0.25)                 # let the last overlay land
            try:
                shown = self.screen_frame()
            except ScopeError as exc:
                # no oracle -> the picture is on the screen, we just cannot
                # check it
                print(f"note: cannot verify the picture ({exc})", file=sys.stderr)
                return
            if shown == raw:
                return
            if attempt < attempts:
                # the composite was drawn badly - draw it again
                self._blank_screen()
                self._show_memories(used, pace=pace)
        missing = sum(bin(b).count("1") for b in raw) - \
            sum(bin(b).count("1") for b in shown)
        raise ScopeError(
            f"the scope did not draw the picture correctly "
            f"({missing} pixels missing after {attempts} attempts); "
            f"the pixel-memory overlay is drawn asynchronously - try again "
            f"or use a single memory (:MERGe PMEMory0 after showing the "
            f"picture, then show only that memory)")

    def merge_trace(self, n: int) -> None:
        """Copy the current display into trace memory ``n`` (overwrites it)."""
        self.command(f":MERGe PMEMory{n}")
        self.sync()

    def learn(self, timeout: float = 30.0) -> bytes:
        """``*LRN?`` setup block (binary, ~2 kB; needs DTR)."""
        return self.queryblock("*LRN?", timeout=timeout)

    def restore(self, setup_block: bytes) -> None:
        """Send a learn string back via ``:SYSTem:SETup`` (binary; needs DTR)."""
        if not self.binary_safe:
            raise ScopeError("restoring a setup sends binary data; needs DTR handshake")
        self.transport.write(b":SYSTem:SETup " + encode_block(setup_block))


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

MEAS_DEFAULT = ("FREQuency", "PERiod", "VPP", "VMAX", "VMIN", "VAMPlitude",
                "VAVerage", "VRMS", "DUTYcycle", "RISetime", "FALLtime")


def _fmt(v) -> str:
    return "n/a" if v is None else f"{v:.6g}"


def _write_csv(path: str, cols: dict) -> None:
    names = list(cols)
    n = max(len(c) for c in cols.values())
    with open(path, "w", encoding="ascii", newline="") as f:
        f.write(",".join(names) + "\n")
        for i in range(n):
            row = []
            for k in names:
                v = cols[k][i] if i < len(cols[k]) else None
                row.append("" if v is None else repr(v))
            f.write(",".join(row) + "\n")


def _cmd_send(scope, args):
    for c in args.commands:
        if "?" in c.split()[0]:
            print(scope.query(c))
        else:
            scope.command(c)


def _cmd_errors(scope, _args):
    errs = scope.errors()
    for code, text in errs:
        print(f"{code},{text}")
    if not errs:
        print('0,"No error"')


def _cmd_clear(scope, _args):
    scope.device_clear()
    print(f"device clear sent to {getattr(scope.transport, 'port', 'the scope')}")


def _cmd_measure(scope, args):
    if args.thresholds:
        print(f"thresholds: {scope.define_thresholds(args.thresholds)} (stay set)",
              file=sys.stderr)
    qty = args.quantity or MEAS_DEFAULT
    median = args.median if args.median and args.median > 1 else 0
    scope.check_data_ready()  # NORMal sweep without triggers: refuse once, not per quantity
    if median and not scope.is_running():
        print("note: the scope is stopped - every round takes a fresh :SINGle "
              "(the scope stays stopped)", file=sys.stderr)
    for src in args.sources:
        print(f"--- {src}")
        if median:
            res = scope.measure_medians(qty, src, n=median)
            vals = {q: res[q][0] for q in qty}
            for q in qty:
                med, got = res[q]
                spread = f"  (median of {len(got)}/{median}: {min(got):.6g}..{max(got):.6g})" if got else ""
                print(f"  {q:11s} {_fmt(med)}{spread}")
            if scope.note:
                print(f"  note: {scope.note}")
        else:
            vals = {}
            for q in qty:
                vals[q] = scope.measure(q, src)
                print(f"  {q:11s} {_fmt(vals[q])}" + (f"  ({scope.note})" if scope.note else ""))
        _counter_vs_freq(scope, src, vals)
    if not median and any(q.upper().startswith(("VAV", "VRMS")) for q in qty):
        print("note: one VAVerage/VRMS reading of a periodic signal is sometimes computed over "
              "a wrong interval (FW quirk) - `--median 5` for a value to rely on", file=sys.stderr)


def _counter_vs_freq(scope, src, vals) -> None:
    """Warn when COUNter and FREQuency disagree: the counter counts every
    crossing of the level - glitches and crosstalk too (verified on the rig:
    a 138 Hz sine read 666-817 Hz with a 1.2 kHz square next to it).
    FREQuency works on a ~1000-point screen grid (1.2 kHz at 2 ms/div read
    1220 Hz), so the tolerance is 2 % + two grid steps."""
    count = next((v for q, v in vals.items() if q.upper().startswith("COUN")), None)
    if count is None:
        return
    freq = next((v for q, v in vals.items() if q.upper().startswith("FREQ")), None)
    if freq is None:
        freq = scope.measure("FREQuency", src)
    if not freq:
        return
    tol = 0.02 + 0.02 * float(scope.query(":TIMebase:SCALe?")) * freq
    if abs(count / freq - 1) > tol:
        print(f"note: {src} COUNter {count:.6g} Hz vs FREQuency {freq:.6g} Hz - the counter "
              "counts every crossing of the trigger level, glitches and crosstalk included: "
              "`send ':TRIGger:HFReject 1'` (50 kHz low-pass in the trigger path) or "
              "':TRIGger:NREJect 1' and measure again (they change triggering too; 0 = off)",
              file=sys.stderr)


def _cmd_capture(scope, args):
    import json

    pts = int(args.points) if args.points.isdigit() else args.points
    if args.max_transfer:
        scope.max_transfer_s = args.max_transfer
    if args.enable_digital:
        for src in args.sources:
            if src.upper().startswith("POD"):
                scope.command(f":{src.upper()}:DISPlay 1")
    procs = []
    if args.armed_cmd and not scope.query(":TRIGger:SWEep?").strip().upper().startswith("NORM"):
        print("note: AUTO sweep can end the acquisition without the event - for a stimulus "
              "set `:TRIGger:SWEep NORMal`", file=sys.stderr)
    if args.single or args.digitize or args.enable_digital or args.armed_cmd:
        waited = scope.acquire_single(timeout=args.wait,
                                      on_armed=_armed_runner(args.armed_cmd, procs))
        print(f"acquired (waited {waited:.1f} s, scope STOPPED - `send :RUN` to resume)",
              file=sys.stderr)
    for p in procs:
        print(f"--armed-cmd exit code {p.wait()}", file=sys.stderr)
    cols, meta = {}, {}
    for src in args.sources:
        t0 = time.monotonic()
        times, data, pre = scope.capture(src, points=pts, fmt=args.fmt, timeout=60.0)
        cols.setdefault("time_s", times)
        if isinstance(data, dict):
            cols.update(data)
        elif int(pre["type"]) == 1:     # PEAK: (min, max) per pair, on both rows
            _, lo, hi = peak_envelope(times, data)
            cols[f"{src}_min"] = [lo[i // 2] if i // 2 < len(lo) else None for i in range(len(data))]
            cols[f"{src}_max"] = [hi[i // 2] if i // 2 < len(hi) else None for i in range(len(data))]
        else:
            cols[src] = data
        meta[src] = {"preamble": pre, "transfer_s": round(time.monotonic() - t0, 2)}
        print(f"{src}: {len(times)} points, dt={pre['xincrement']:.6g} s, "
              f"{meta[src]['transfer_s']} s", file=sys.stderr)
    meta["state"] = scope.state()
    _write_csv(args.out + ".csv", cols)
    with open(args.out + ".json", "w", encoding="utf-8") as f:
        json.dump(meta, f, indent=2)
    print(f"wrote {args.out}.csv / .json", file=sys.stderr)


def _armed_runner(cmd, procs):
    """on_armed callback for ``capture --armed-cmd``: start CMD (shell) and
    keep its process in ``procs``; None without a command."""
    if not cmd:
        return None
    import subprocess

    def run(waited):
        print(f"armed after {waited:.2f} s - running: {cmd}", file=sys.stderr, flush=True)
        procs.append(subprocess.Popen(cmd, shell=True))
    return run


def _cmd_state(scope, args):
    import json

    if args.action == "show":
        st = scope.state()
        for v in st["settings"].values():
            print(v)
        print(f"running={st['running']}")
    elif args.action == "save":
        st = scope.state()
        with open(args.file, "w", encoding="utf-8") as f:
            json.dump(st, f, indent=2)
        print(f"saved {len(st['settings'])} subsystems to {args.file}")
    else:
        with open(args.file, encoding="utf-8") as f:
            errs = scope.restore_state(json.load(f))
        print("restored" + (f" with errors {errs}" if errs else ""))


def _cmd_activity(scope, args):
    act = scope.activity(window=args.window)
    print("ch   toggling level")
    for ch, v in act.items():
        print(f"{ch:4s} {'yes' if v['toggling'] else '-':8s} {v['level']}")
    if scope.query(":POD1:DISPlay?").strip() != "1" and scope.query(":POD2:DISPlay?").strip() != "1":
        print("note: pods are off - levels follow the threshold "
              f"({scope.query(':POD1:THReshold?')} V); floating inputs may toggle")


def _peaks(xs, ys, top, min_sep):
    cand = [(ys[i], xs[i]) for i in range(1, len(ys) - 1)
            if ys[i] is not None and ys[i - 1] is not None and ys[i + 1] is not None
            and ys[i] >= ys[i - 1] and ys[i] > ys[i + 1]]
    cand.sort(reverse=True)
    out = []
    for y, x in cand:
        if all(abs(x - ox) > min_sep for _, ox in out):
            out.append((y, x))
        if len(out) >= top:
            break
    return out


def _cmd_fft(scope, args):
    freqs, db, info = scope.fft(args.source, span=args.span, center=args.center,
                                window=args.window, timeout=args.wait, keep=args.keep,
                                range_db=args.range_db, offset_db=args.offset_db)
    res = info["resolution_hz"]
    print(f"FFT {info['source']} window {info['window']}, span {info['span']:g} Hz "
          f"around {info['center']:g} Hz, {len(db)} points ({freqs[1] - freqs[0]:g} Hz/point), "
          f"resolution {res:g} Hz (1/record)")
    if info.get("clipped"):
        lo, hi = info["window_dbv"]
        print(f"  !! data touches the {lo:g}..{hi:g} dBV window - adjust --range-db/--offset-db")
    if args.peak:
        pk, tp, (sx, sy) = info["peak"], info["trace_peak"], info["scope_peak"]
        if pk is None:
            print("peak: no data")
        else:
            print(f"peak {pk[0]:.1f} Hz  {pk[1]:.2f} dBV  ({10 ** (pk[1] / 20) * 1e3:.4g} mV rms)")
            print(f"  level = scope Maximum {_fmt(sy)} dBV (X at Max {_fmt(sx)} Hz); "
                  f"trace {tp[0]:.1f} Hz {tp[1]:.2f} dBV (8 bits: reads a little low)")
    else:
        lobe = 5 if info["window"].upper().startswith("FLAT") else 2.5  # main-lobe half width
        for y, x in _peaks(freqs, db, args.top, min_sep=max(5 * (freqs[1] - freqs[0]), lobe * res)):
            print(f"  {x:12.3f} Hz  {y:7.1f} dBV  ({10 ** (y / 20) * 1e3:.4g} mV rms)")
    if args.out:
        _write_csv(args.out, {"freq_hz": freqs, "dbv": db})
        print(f"wrote {args.out}", file=sys.stderr)


def _print_summary(series: dict) -> None:
    import statistics

    print("--- summary")
    for q, v in series.items():
        if not v:
            print(f"  {q:11s} no valid sample")
            continue
        sd = statistics.stdev(v) if len(v) > 1 else 0.0
        print(f"  {q:11s} n={len(v)} mean={statistics.mean(v):.6g} "
              f"min={min(v):.6g} max={max(v):.6g} sd={sd:.3g}")


def _cmd_monitor(scope, args):
    qty = args.quantity or ["FREQuency", "VRMS"]
    series = {q: [] for q in qty}
    notes = []
    log = open(args.csv, "w", encoding="ascii") if args.csv else None
    try:
        if log:
            log.write("time," + ",".join(qty) + "\n")
        for i in range(args.count):
            t0 = time.monotonic()
            vals = []
            for q in qty:
                vals.append(scope.measure(q, args.source))
                if scope.note and scope.note not in notes:
                    notes.append(scope.note)
                    print(f"note: {q}: {scope.note}", file=sys.stderr)
            stamp = time.strftime("%H:%M:%S")
            for q, v in zip(qty, vals):
                if v is not None:
                    series[q].append(v)
            print(f"{stamp} " + "  ".join(f"{q}={_fmt(v)}" for q, v in zip(qty, vals)))
            if log:
                log.write(stamp + "," + ",".join("" if v is None else repr(v) for v in vals) + "\n")
                log.flush()
            if i + 1 < args.count:
                time.sleep(max(0.0, args.interval - (time.monotonic() - t0)))
    finally:
        if log:
            log.close()
    _print_summary(series)


def _si_value(text: str) -> float:
    """'40n' -> 4e-08, '1.5u' -> 1.5e-06, '2m' -> 0.002, '3e-6' -> 3e-06."""
    mult = {"p": 1e-12, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "M": 1e6}
    t = text.strip().rstrip("sS")
    if t and t[-1] in mult:
        return float(t[:-1]) * mult[t[-1]]
    return float(t)


def _levels(items) -> dict:
    """["D2=0", "D3=1"] -> {"D2": 0, "D3": 1}."""
    out = {}
    for item in items:
        name, _, val = item.partition("=")
        out[name] = int(val)
    return out


def _edge(spec):
    """"D11:POS" -> ("D11", "POS"); None -> None."""
    if not spec:
        return None
    src, _, slope = spec.partition(":")
    return src, (slope or "POS").upper()


def _hex_bytes(items) -> bytes:
    return bytes(int(x, 16) if x.lower().startswith("0x") else int(x) for x in items)


def _cmd_trigger(scope, args):
    sweep = args.sweep
    k = args.kind
    if k == "edge":
        scope.trigger_edge(args.source, args.slope, args.level, sweep)
    elif k == "glitch":
        scope.trigger_glitch(args.source, _si_value(args.less) if args.less else None,
                             _si_value(args.greater) if args.greater else None,
                             args.polarity, sweep)
    elif k == "pattern":
        scope.trigger_pattern(_levels(args.levels), args.edge_source, args.edge, sweep)
    elif k == "duration":
        sec = (lambda v: _si_value(v) if v else None)
        scope.trigger_duration(_levels(args.levels), sec(args.less), sec(args.greater),
                               sec(args.timeout_after), args.outside, sweep)
    elif k == "sequence":
        scope.trigger_sequence(
            find_levels=_levels(args.find) if args.find else None,
            find_edge=_edge(args.find_edge), find_exit=args.find_exit,
            trigger_edge=_edge(args.trigger_edge), count=args.count,
            trigger_levels=_levels(args.trigger) if args.trigger else None,
            trigger_exit=args.trigger_exit,
            reset_levels=_levels(args.reset) if args.reset else None,
            reset_exit=args.reset_exit, reset_on_find_exit=args.reset_find_exit,
            reset_timer=_si_value(args.reset_timer) if args.reset_timer else None,
            sweep=sweep)
    elif k == "spi":
        scope.trigger_spi(args.clk, args.data_src, args.cs, _hex_bytes(args.bytes),
                          _hex_bytes(args.mask) if args.mask else None,
                          not args.cs_active_high, args.clock_slope,
                          _si_value(args.clock_timeout) if args.clock_timeout else None, sweep)
    elif k == "i2c":
        scope.trigger_i2c(args.scl, args.sda, args.type,
                          int(args.addr, 0) if args.addr else None,
                          int(args.data, 0) if args.data else None, sweep)
    elif k == "lin":
        scope.trigger_lin(args.source, args.baud, args.definition, sweep)
    elif k == "can":
        scope.trigger_can(args.source, args.bitrate, args.definition, sweep)
    print(scope.query(":TRIGger?"))


def _add_trigger_parser(sub) -> None:
    t = sub.add_parser("trigger", help="set up edge/glitch/pattern/spi/i2c/lin/can triggers")
    t.add_argument("--sweep", choices=["AUTO", "NORMal"], help="also set the sweep mode")
    ts = t.add_subparsers(dest="kind", required=True)
    s = ts.add_parser("edge", help="edge on CHANn/Dn/EXT/LINE")
    s.add_argument("source")
    s.add_argument("--slope", default="POS", choices=["POS", "NEG"])
    s.add_argument("--level", type=float, help="volts (analog sources)")
    s = ts.add_parser("glitch", help="pulse width: --less, --greater or both (= range)")
    s.add_argument("source")
    s.add_argument("--less", help="e.g. 40n")
    s.add_argument("--greater", help="e.g. 1u")
    s.add_argument("--polarity", default="POS", choices=["POS", "NEG"])
    s = ts.add_parser("pattern", help="levels like D2=0 D3=1 CHAN1=1")
    s.add_argument("levels", nargs="+")
    s.add_argument("--edge-source", help="optional edge qualifier, e.g. D11")
    s.add_argument("--edge", default="POS", choices=["POS", "NEG"])
    s = ts.add_parser("duration", help="pattern held </>/in/out of range, or timeout")
    s.add_argument("levels", nargs="+", help="e.g. D2=0 D3=1")
    s.add_argument("--less", help="e.g. 100u (fires when the pattern ends)")
    s.add_argument("--greater", help="e.g. 300u (both = range)")
    s.add_argument("--outside", action="store_true", help="with both: out of range")
    s.add_argument("--timeout-after", help="fire while still present, e.g. 300u")
    s = ts.add_parser("sequence", help="FIND a pattern/edge, then TRIGGER on n-th edge or pattern")
    s.add_argument("--find", nargs="+", help="find pattern, e.g. D14=0")
    s.add_argument("--find-edge", help="find edge instead, e.g. D14:NEG")
    s.add_argument("--find-exit", action="store_true", help="find = pattern exited")
    s.add_argument("--trigger-edge", help="e.g. D11:POS (with --count)")
    s.add_argument("--count", type=int, default=1, help="n-th trigger edge (default 1)")
    s.add_argument("--trigger", nargs="+", help="trigger pattern instead, e.g. D13=1")
    s.add_argument("--trigger-exit", action="store_true")
    s.add_argument("--reset", nargs="+", help="reset pattern (needs an edge trigger stage)")
    s.add_argument("--reset-exit", action="store_true")
    s.add_argument("--reset-find-exit", action="store_true", help="reset when the find pattern ends")
    s.add_argument("--reset-timer", help="reset if no trigger within, e.g. 50u")
    s = ts.add_parser("spi", help="first 4-32 bits after CS (MSB-first bytes)")
    s.add_argument("--clk", required=True)
    s.add_argument("--data-src", "--mosi", dest="data_src", required=True)
    s.add_argument("--cs", help="frame line; omit to frame by clock timeout")
    s.add_argument("--cs-active-high", action="store_true")
    s.add_argument("--clock-slope", default="POS", choices=["POS", "NEG"])
    s.add_argument("--clock-timeout", help="clock-idle framing, e.g. 10u (no --cs)")
    s.add_argument("--bytes", nargs="+", required=True, help="e.g. 0x12 0x34")
    s.add_argument("--mask", nargs="+", help="per-byte mask, default 0xFF")
    s = ts.add_parser("i2c", help="START/STOP/NACK/RESTART/WRITE/READ/WRITE10/EEPROM")
    s.add_argument("--scl", required=True)
    s.add_argument("--sda", required=True)
    s.add_argument("--type", default="START", type=str.upper,
                   choices=["START", "STOP", "NACK", "RESTART", "WRITE", "READ",
                            "WRITE10", "EEPROM"])
    s.add_argument("--addr", help="7-bit address, e.g. 0x50 (default: any)")
    s.add_argument("--data", help="first data byte (default: any)")
    s = ts.add_parser("lin", help="sync break")
    s.add_argument("source")
    s.add_argument("--baud", type=int, default=19200, choices=[2400, 9600, 19200])
    s.add_argument("--definition", default="TX", choices=["TX", "RX", "LIN"])
    s = ts.add_parser("can", help="start of frame (ID/data need the N2758A module)")
    s.add_argument("source")
    s.add_argument("--bitrate", type=int, default=500000)
    s.add_argument("--definition", default="TX", choices=["TX", "RX", "CANH", "CANL"])


def _cmd_trace(scope, args):
    """Trace memories PMEM0-2 (= INTERN_0-2 in the Save/Recall menu)."""
    if args.action == "save":
        data = scope.read_trace(args.n)
        if data is None:
            print(f"PMEM{args.n} is empty")
            return
        out = _to_png(data) if args.file.lower().endswith(".png") else data
        with open(args.file, "wb") as f:
            f.write(out)
        print(f"wrote PMEM{args.n} ({len(data)} B TIFF) to {args.file}")
    elif args.action == "restore":
        with open(args.file, "rb") as f:
            data = f.read()
        # notes a chunked (GPIB) restore itself
        scope.write_trace(args.n, data, scratch=args.scratch)
        print(f"restored PMEM{args.n} from {args.file}")
    elif args.action == "merge":
        scope.merge_trace(args.n)
        print(f"display copied into PMEM{args.n}")
    else:
        scope.command(f":VIEW PMEMory{args.n}")


def _cmd_picture(scope, args):
    """Draw a picture on the scope screen (PMEM0-2, split when it is big)."""
    import pmem
    if args.action == "clear":
        scope.command(":CDISplay")
        print("display cleared")
        return
    ext = os.path.splitext(args.file.lower())[1]
    if ext in (".tif", ".tiff"):
        with open(args.file, "rb") as f:
            raw = pmem.as_frame(f.read())
    else:
        raw = pmem.frame_from_image(args.file, invert=args.invert)
    used = scope.write_picture(raw, clear=not args.overlay,
                               merge=args.merge and not args.overlay,
                               accumulate=args.accumulate)
    whole = len(pmem.native_tiff(pmem.PMEM_W, pmem.PMEM_H, raw))
    budget = scope._trace_budget()
    try:
        bands = pmem.split_bands(raw, budget=budget or 1 << 30)
    except ValueError:
        bands = []
    print(f"picture {args.file}: {whole} B as one TIFF"
          + ("" if bands else " (too big for PMEM0-2, sent in chunks)"))
    if bands:
        print("  " + ", ".join(f"PMEM{i} ({len(tif)} B, rows {rows[0]}..{rows[-1]})"
                               for i, (rows, tif) in enumerate(bands)))
    print(f"displayed from PMEM{', PMEM'.join(str(u) for u in used)}"
          + (" (merged into one memory)" if len(used) == 1 and len(bands) > 1
             else ""))


def _cmd_label(scope, args):
    scope.label(args.channel, args.text)


def _cmd_message(scope, args):
    scope.message(" ".join(args.text))


def _cmd_clock(scope, args):
    if args.sync:
        scope.set_clock()
    print(f"scope {scope.clock()}   pc {time.strftime('%Y-%m-%d %H:%M:%S')}")


def _cmd_save_setup(scope, args):
    data = scope.learn()
    if args.file.lower().endswith(".scp"):
        data = scp_wrap(data, scope.idn(), args.comment)
    with open(args.file, "wb") as f:
        f.write(data)
    print(f"wrote {len(data)} bytes to {args.file}")


def _cmd_restore_setup(scope, args):
    with open(args.file, "rb") as f:
        data = f.read()
    if data.split(b"|", 2)[1:2] == [b"scp"] or args.file.lower().endswith(".scp"):
        info, data = scp_unwrap(data)
        print(f"{args.file}: {info['manufacturer']} {info['model']} {info['serial']} "
              f"FW {info['firmware']}" + (f" - {info['comment']}" if info["comment"] else ""))
        if "546" not in info["model"]:  # IntuiLink accepts 546xx setups only
            raise ScopeError(f"{args.file} is a {info['model']!r} setup, not a 546xx one")
    scope.restore(data)
    scope.sync()


def _cmd_pulse_width(scope, args):
    kind = ("longest" if args.longest else "shortest") + \
        (" high pulse" if args.polarity == "POS" else " low pulse (gap)")
    t0 = time.monotonic()
    r = scope.find_pulse_width(args.source, args.polarity, args.longest, args.min,
                               args.max, args.wait, args.tol, args.level)
    took = time.monotonic() - t0
    if r is None:
        print(f"no {kind} between {args.min:g} and {args.max:g} s on {args.source} "
              f"(within {args.wait:g} s per probe) [{took:.1f} s]")
        return 1
    lo, hi = r
    if hi == float("inf"):
        print(f"{kind} on {args.source}: > {lo:.4g} s (above --max) [{took:.1f} s]")
    elif lo == 0.0:
        print(f"{kind} on {args.source}: < {hi:.4g} s (below --min) [{took:.1f} s]")
    else:
        print(f"{kind} on {args.source}: {lo:.4g} .. {hi:.4g} s "
              f"(~{math.sqrt(lo * hi):.4g} s) [{took:.1f} s]")
    return 0


def _to_png(data: bytes) -> bytes:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    from bmp2png import to_png
    return to_png(data)


def _cmd_screen(scope, args):
    t0 = time.monotonic()
    ext = os.path.splitext(args.file.lower())[1]
    fmt = args.fmt or {".bmp": "BMP", ".tif": "TIFF", ".tiff": "TIFF"}.get(ext)  # .png: fastest
    data = scope.screen_image(fmt=fmt, area=args.area)
    if args.file.lower().endswith(".png"):
        data = _to_png(data)
    with open(args.file, "wb") as f:
        f.write(data)
    print(f"wrote {len(data)} bytes to {args.file} ({time.monotonic() - t0:.1f} s)")


_HANDLERS = {
    "send": _cmd_send, "errors": _cmd_errors, "clear": _cmd_clear, "measure": _cmd_measure,
    "capture": _cmd_capture, "save-setup": _cmd_save_setup,
    "restore-setup": _cmd_restore_setup, "screen": _cmd_screen,
    "state": _cmd_state, "activity": _cmd_activity, "fft": _cmd_fft,
    "monitor": _cmd_monitor, "label": _cmd_label, "message": _cmd_message,
    "clock": _cmd_clock, "trigger": _cmd_trigger, "trace": _cmd_trace,
    "picture": _cmd_picture,
    "pulse-width": _cmd_pulse_width,
}
_CONN_OPTS = ("--port", "--baud", "--handshake", "--timeout")


def _build_parser():
    import argparse

    p = argparse.ArgumentParser(
        prog="scope",
        description="Agilent 54620/40-series (54622D) over RS-232 or GPIB - Windows and Linux.",
    )
    p.add_argument("--port", help=f"COMx, /dev/... or gpib:<address> (default ${ENV_PORT})")
    p.add_argument("--baud", type=int, choices=BAUD_RATES,
                   help=f"default ${ENV_BAUD} or {DEFAULT_BAUD}")
    p.add_argument("--handshake", type=str.upper, choices=HANDSHAKES,
                   help=f"default ${ENV_HANDSHAKE} or {DEFAULT_HANDSHAKE}")
    p.add_argument("--timeout", type=float, default=5.0, help="idle timeout [s]")
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("ports", help="list serial ports and NI GPIB-USB adapters")
    s = sub.add_parser("find", help="probe USB serial ports and the GPIB bus with *IDN? "
                                    "(or --scan one serial port)")
    s.add_argument("--save", action="store_true", help=f"store the hit in {CONFIG_PATH}")
    s.add_argument("--scan", action="store_true",
                   help="try every baud rate on the configured/--port port")
    sub.add_parser("config", help="show the effective connection settings")
    s = sub.add_parser("send", help="send commands; queries (header with '?') print the reply")
    s.add_argument("commands", nargs="+")
    sub.add_parser("errors", help="drain :SYSTem:ERRor?")
    sub.add_parser("clear", help="GPIB device clear: drop pending I/O, reset the scope's "
                                 "parser (frees a hung link; no setting changes)")
    s = sub.add_parser("measure", help="built-in measurements (CHAN1,CHAN2 for PHASe/DELay)")
    s.add_argument("sources", nargs="+", help="CHAN1 CHAN2 ... or CHAN1,CHAN2")
    s.add_argument("-q", "--quantity", action="append", help="e.g. VRMS (repeatable)")
    s.add_argument("--thresholds", metavar="SPEC",
                   help="measurement levels first: STANdard (10/50/90 %%), PERC,80,50,20 "
                        "or ABS,2.5,1.65,0.8 (V); stay set on the scope")
    s.add_argument("--median", type=int, metavar="N",
                   help="median of N fresh records (one VAVerage/VRMS reading of a periodic "
                        "signal is sometimes wrong); a stopped scope takes a :SINGle per round")
    s = sub.add_parser("capture", help="read waveform(s) to CSV/JSON (CHANn, POD1/POD2, FUNC)")
    s.add_argument("sources", nargs="+", help="CHAN1 CHAN2 POD1 POD2 FUNC")
    s.add_argument("--points", default="1000", help="100|250|500|1000|2000|MAXimum")
    s.add_argument("--format", dest="fmt", help="BYTE|WORD|ASCii (default by handshake)")
    s.add_argument("--single", action="store_true",
                   help="take one fresh acquisition first (:SINGle; scope ends STOPPED)")
    s.add_argument("--digitize", action="store_true", help="alias of --single")
    s.add_argument("--wait", type=float, default=10.0,
                   help="seconds to wait for the trigger with --single (default 10)")
    s.add_argument("--enable-digital", action="store_true",
                   help="switch the requested pods on and acquire (implies --single)")
    s.add_argument("--armed-cmd", metavar="CMD",
                   help="shell command started once the scope is ARMED (implies --single): "
                        "the stimulus - a pulse sent right after :SINGle is missed "
                        "(armed after 0.14 s at 1 ms/div, 2.9 s at 500 ms/div)")
    s.add_argument("--max-transfer", type=float, help="allowed transfer time [s] (default 600)")
    s.add_argument("--out", required=True, help="output path prefix (.csv + .json written)")
    s = sub.add_parser("state", help="text save/restore of the whole setup (works under XON)")
    s.add_argument("action", choices=["show", "save", "restore"])
    s.add_argument("file", nargs="?", help="JSON file for save/restore")
    s = sub.add_parser("activity", help="which digital lines D0-D15 toggle (logic probe)")
    s.add_argument("--window", type=float, default=0.5, help="observation time [s]")
    s = sub.add_parser("fft", help="scope-side FFT of a channel, peaks in dBV")
    s.add_argument("source", nargs="?", default="CHAN1")
    s.add_argument("--span", type=float, help="Hz (default: keep / follows timebase)")
    s.add_argument("--center", type=float, help="Hz")
    s.add_argument("--window", default="HANNing", choices=["HANNing", "FLATtop", "RECTangular"])
    s.add_argument("--top", type=int, default=10, help="peaks to list")
    s.add_argument("--peak", action="store_true",
                   help="only the strongest peak, frequency refined between the trace points, "
                        "plus the scope's own X at Max / Maximum")
    s.add_argument("--wait", type=float, default=20.0, help="trigger timeout [s]")
    s.add_argument("--keep", action="store_true", help="leave the FFT on the display")
    s.add_argument("--range-db", type=float, default=160.0, help="vertical window [dB]")
    s.add_argument("--offset-db", type=float, default=-40.0, help="window centre [dBV]")
    s.add_argument("--out", help="CSV with freq_hz,dbv")
    s = sub.add_parser("monitor", help="repeat measurements, log + statistics")
    s.add_argument("source", help="CHAN1, CHAN2 or CHAN1,CHAN2")
    s.add_argument("-q", "--quantity", action="append", help="default FREQuency + VRMS")
    s.add_argument("--interval", type=float, default=1.0, help="seconds between samples")
    s.add_argument("--count", type=int, default=10)
    s.add_argument("--csv", help="also log to this CSV")
    s = sub.add_parser("label", help="channel label on screen (max 6 chars)")
    s.add_argument("channel", help="CHAN1, CHAN2, D0..D15")
    s.add_argument("text")
    s = sub.add_parser("message", help="text box on the scope screen (no text = remove)")
    s.add_argument("text", nargs="*", default=[])
    s = sub.add_parser("clock", help="show scope clock; --sync sets it from the PC")
    s.add_argument("--sync", action="store_true")
    _add_trigger_parser(sub)
    s = sub.add_parser("trace", help="trace memories PMEM0-2: save (.tif/.png) / restore / merge / view")
    s.add_argument("action", choices=["save", "restore", "merge", "view"])
    s.add_argument("n", type=int, choices=[0, 1, 2])
    s.add_argument("file", nargs="?", help="for save/restore")
    s.add_argument("--scratch", type=int, choices=[0, 1, 2],
                   help="restore over GPIB: the memory a chunked restore may "
                        "borrow (default: one it can put back)")
    s = sub.add_parser("picture", help="draw a picture (PNG/JPG/TIF) on the scope screen")
    s.add_argument("action", choices=["show", "clear"])
    s.add_argument("file", nargs="?", help="image file for show")
    s.add_argument("--invert", action="store_true", help="light on dark instead of dark on light")
    s.add_argument("--overlay", action="store_true", help="keep the channels on the screen")
    s.add_argument("--merge", action="store_true",
                   help="end with the picture in one memory (:MERGe), "
                        "the scope draws a single overlay exactly")
    s.add_argument("--accumulate", action="store_true",
                   help="send the picture in 2030-B chunks merged on the scope "
                        "(:MERGe) - for pictures that do not fit PMEM0-2")
    s = sub.add_parser("save-setup", help="*LRN? to a file; *.scp = IntuiLink/floppy format (needs DTR)")
    s.add_argument("file", help="*.scp adds the header SCOPEn.SCP files have, else raw block data")
    s.add_argument("--comment", default="", help="user comment stored in a .scp header")
    s = sub.add_parser("restore-setup", help="send a saved setup (raw or .scp) back (needs DTR)")
    s.add_argument("file")
    s = sub.add_parser("pulse-width",
                       help="shortest/longest pulse or gap on a channel (glitch-trigger bisection)")
    s.add_argument("source", help="CHAN1, CHAN2, D0..D15")
    s.add_argument("--polarity", type=str.upper, default="POS", choices=["POS", "NEG"],
                   help="POS = high pulses, NEG = low pulses (gaps)")
    s.add_argument("--longest", action="store_true", help="longest instead of shortest")
    s.add_argument("--min", type=float, default=5e-9, help="search from [s] (>= 5 ns)")
    s.add_argument("--max", type=float, default=1.0, help="search up to [s] (<= 10 s)")
    s.add_argument("--wait", type=float, default=1.0,
                   help="seconds per probe; must exceed the repetition period of the pulse")
    s.add_argument("--tol", type=float, default=0.05, help="relative bracket width to stop at")
    s.add_argument("--level", type=float, help="trigger level for an analog source [V]")
    s = sub.add_parser("screen", help="screenshot to .png/.tif/.bmp (needs DTR)")
    s.add_argument("file", help="*.png is converted from the scope's image")
    s.add_argument("--area", default="SCReen", choices=["SCReen", "GRATicule"])
    s.add_argument("--format", dest="fmt", type=str.upper, choices=["TIFF", "BMP"],
                   help="transfer format (default: the file's type; for *.png the faster one - "
                        "TIFF on RS-232 (7-14 s, BMP 38 s), BMP on GPIB (2 s, TIFF 3 s))")
    return p, set(sub.choices)


def _normalize_argv(argv, subcommands):
    """`scope.py '*IDN?'` == `scope.py send '*IDN?'`."""
    argv = list(sys.argv[1:] if argv is None else argv)
    for i, a in enumerate(argv):
        if a.startswith("-") or (i > 0 and argv[i - 1] in _CONN_OPTS):
            continue
        if a not in subcommands:
            argv.insert(i, "send")
        break
    return argv


def _cmd_ports(_args) -> int:
    for dev, desc, hwid in list_ports():
        print(f"{dev:12s} {desc}  [{hwid}]")
    for a in gpib_adapters():
        print(f"{'gpib:<addr>':12s} {a['name']} serial {a['serial']}  "
              f"[USB bus {a['bus']} address {a['address']}]")
    return 0


def _cmd_config(args) -> int:
    port, baud, hs = link_settings(args.port, args.baud, args.handshake)
    link = (f"port={port} (GPIB, NI GPIB-USB adapter)" if parse_gpib_port(port)
            else f"port={port} baud={baud} handshake={hs}")
    print(f"{link}  (config file: {CONFIG_PATH}"
          f"{'' if os.path.exists(CONFIG_PATH) else ', missing'})")
    return 0


def _cmd_find(args) -> int:
    if args.scan and parse_gpib_port(link_settings(args.port)[0]):
        args.scan = False  # nothing to scan on GPIB: probe the bus instead
    if args.scan:
        port = resolve_port(args.port)
        hits = scan_port(port)
        for baud, idn in hits:
            print(f"{port} @ {baud} Bd: {idn}")
        if not hits:
            print(f"nothing answered on {port} at any baud rate - check cable/power, "
                  "Utility -> I/O -> Controller = RS-232", file=sys.stderr)
            return 1
        if args.save:
            baud = hits[0][0]
            print(f"saved to {save_config(port, baud, 'XON' if baud == 9600 else 'DTR')}")
        return 0
    _, baud, hs = link_settings(None, args.baud, args.handshake)
    gpib_hits = find_gpib()
    hits = find_scope(baud, hs) + gpib_hits
    for dev, idn in hits:
        print(f"{dev}: {idn}")
    if not hits:
        print(f"no scope answered (serial ports at {baud} Bd / {hs}"
              f"{', GPIB' if gpib_adapters() else ''})", file=sys.stderr)
        return 1
    if args.save:
        port = (gpib_hits or hits)[0][0]  # GPIB first: faster, and has device clear
        print(f"saved {port} to {save_config(port, baud, hs)}")
    return 0


_OFFLINE = {"ports": _cmd_ports, "config": _cmd_config, "find": _cmd_find}


def _main(argv=None) -> int:
    p, subcommands = _build_parser()
    args = p.parse_args(_normalize_argv(argv, subcommands))
    if not args.cmd:
        p.print_help()
        return 2
    if args.cmd in _OFFLINE:
        return _OFFLINE[args.cmd](args)

    try:
        scope = Scope.connect(args.port, args.baud, args.handshake, timeout=args.timeout)
    except ScopeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    try:
        scope.transport.reset_input()
        rc = _HANDLERS[args.cmd](scope, args)
        if args.cmd != "errors":
            for code, text in scope.errors():
                print(f"scope error: {code},{text}", file=sys.stderr)
    except ScopeError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        scope.close()
    return rc or 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main())
