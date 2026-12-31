#!/usr/bin/env python3
"""User-space driver for the NI GPIB-USB-HS adapter (pyusb, no NI-488.2).

Talks the adapter's own bulk protocol, so neither NI-488.2 / NI-PAL (Windows)
nor the linux-gpib kernel module is needed.  The protocol follows the
open-source linux-gpib driver ``ni_usb_gpib.c`` (Frank Mori Hess, GPL-2.0).

Setup
    Windows: give the adapter the in-box WinUSB driver (Device Manager ->
    Update driver -> Browse my computer -> Let me pick -> Universal Serial Bus
    devices -> WinUsb Device) and install a libusb-1.0 DLL for pyusb:
    ``pip install pyusb libusb-package``.
    Linux: ``pip install pyusb`` (libusb comes with the system); the user needs
    write access to the USB device node (udev rule for 3923:709b) and the
    ``ni_usb_gpib`` kernel module, if loaded, is detached from the interface.

The adapter is system controller and CIC at primary address 0.

    python gpib_usb.py info                 # adapter, bus lines
    python gpib_usb.py find                 # addresses with a listener
    python gpib_usb.py query 7 "*IDN?"      # one query to address 7
    python gpib_usb.py clear 7              # selected device clear
"""
from __future__ import annotations

import sys
import time

VID_NI = 0x3923
# product id -> (name, bulk out endpoint, bulk in endpoint)
PRODUCTS = {
    0x709B: ("GPIB-USB-HS", 0x02, 0x84),
    0x7618: ("GPIB-USB-HS+", 0x01, 0x82),
    0x725C: ("KUSB-488A", 0x02, 0x84),
    0x725D: ("MC USB-488", 0x02, 0x84),
}
PID_HS_PLUS = 0x7618

# ibsta bits (same values as NI-488.2 / linux-gpib)
DCAS, DTAS, LACS, TACS, ATN, CIC, REM, LOK = 0x1, 0x2, 0x4, 0x8, 0x10, 0x20, 0x40, 0x80
SRQI, END, TIMO, ERR = 0x1000, 0x2000, 0x4000, 0x8000

# GPIB command bytes (sent with ATN)
GTL, SDC, GET, LLO, DCL, SPE, SPD, UNL, UNT = 0x01, 0x04, 0x08, 0x11, 0x14, 0x18, 0x19, 0x3F, 0x5F

# adapter bulk message ids
_CAC, _TERM, _GTS, _REG_READ, _REG_WRITE, _SIC = 0x01, 0x04, 0x06, 0x08, 0x09, 0x0F
_READ, _COMMAND, _WRITE = 0x0A, 0x0C, 0x0D
_RD_DATA, _RD_XDATA, _RD_STATUS, _REG_DATA_START, _REG_DATA_END = 0x36, 0x37, 0x38, 0x34, 0x35
_TERM_BLOCK = bytes((_TERM, 0, 0, 0))
# vendor control requests (device -> host)
_STOP_REQ, _WAIT_REQ, _POLL_READY_REQ, _SERIAL_REQ = 0x20, 0x21, 0x40, 0x41
_CTRL_IN = 0xC0  # USB_DIR_IN | USB_TYPE_VENDOR | USB_RECIP_DEVICE

# register sub-devices and TNT4882 registers (nec7210 registers sit at 2*n)
_TNT, _UNK2, _UNK3 = 1, 2, 3
_AUXMR, _ADR, _ADMR, _IMR1, _IMR2 = 0x0A, 0x0C, 0x08, 0x02, 0x04
_AUXCR, _HSSEL, _CNT_KEYREG, _IMR3, _CMDR, _IMR0, _BSR = 0x06, 0x0D, 0x17, 0x12, 0x1C, 0x1D, 0x1F
# auxiliary commands / register selectors written to AUXMR
_AUX_PON, _AUX_CPPF, _AUX_CR, _AUX_CIFC, _AUX_CREN, _AUX_SREN = 0x00, 0x01, 0x02, 0x16, 0x17, 0x1F
_AUX_HLDI, _AUX_CLEAR_END, _AUX_LTN, _AUX_LUN = 0x51, 0x55, 0x13, 0x1C
_AUXRA_HLDA, _AUXRB_TRI, _AUXRG_NTNL, _AUXRI_USTD_SISB = 0x81, 0xA4, 0x48, 0xE9
_AUXRA_BIN, _AUXRB, _AUXRI_SISB, _KEYREG_MSTD = 0x10, 0xA0, 0xE1, 0x20
_SOFT_RESET, _SETSC = 0x22, 0x03
# EOS flags in the read request (NI REOS/BIN shifted down by 8)
_RD_REOS, _RD_BIN = 0x04, 0x10

# adapter error codes in status blocks
# 14 is not in linux-gpib: the write timeout (it comes exactly when the bus
# timeout runs out) - the listener held NRFD.  Seen while the scope was stuck
# in an unanswered query (:MEAS:COUN? without a trigger) and while it was
# still dropping the rest of an aborted waveform block after a device clear.
_ERRORS = {1: "aborted", 2: "ATN state", 3: "addressing", 4: "EOS mode",
           5: "no devices on the bus", 8: "no listener", 10: "timeout",
           14: "write timeout - device did not accept data (busy? try a device clear)"}
_LINES = (("REN", 0x01), ("IFC", 0x02), ("SRQ", 0x04), ("EOI", 0x08),
          ("NRFD", 0x10), ("NDAC", 0x20), ("DAV", 0x40), ("ATN", 0x80))
# Longest read/write in one adapter request.  The protocol field allows 0xFFFF,
# but the GPIB-USB-HS builds a read reply in a 5184-byte (0x1440) buffer =
# 162 blocks of 32 B.  Measured 2026-12-04, every size 2048..4831 B:
#   <= 4830 B data (161 x 30) - correct reply (data blocks + status block);
#   4831..4860 B - no room for the status: 16 B of foreign memory instead;
#   6144 / 10001 B - firmware dead (no reply, not even to EP0, replug only),
#   probably the data blocks overwriting memory past the buffer.
# The request size alone does not matter, only the data that arrives.
# linux-gpib reads 0x4000 per request (gpib_os.c buffer_length, no HS limit
# in ni_usb_gpib.c), so it would hang this unit the same way.  2 kB is as fast as 4800 B
# (a MAXimum record 32.4 s either way - the scope's pace); writes share the
# cap.  Measured against the scope 2026-12-04: writes must also stay small,
# but the limit is the scope, not the adapter - one EOI-terminated transfer
# of <= 2048 B total (2048 OK, 2114 stalls; the scope does not drain its
# input buffer before EOI, not even between LF-terminated messages), and a
# write request without the EOI bit never completes at any size (even 14 B;
# the adapter waits out its bus timeout while the scope holds the
# handshake).  So ``write()`` must never get more data than the device
# accepts in one transfer.
# Re-measured on Linux 2026-12-04 with this very driver: none of the Windows
# read limits above reproduce.  A single read() of 4830-5184, 6144, 65536 and
# even 500000 B returned a 179 766 B EOI-terminated BMP byte-exact, status
# block intact - the adapter loops its 5184-byte buffer and EOI ends the
# transfer (the request count is only a cap; beyond 65536 it wraps in the
# 16-bit field, harmlessly).  The Windows figures above are a Windows-driver
# artifact.  The 2 kB cap stays anyway: it costs no speed and keeps the worst
# case bounded on both platforms.
_MAX_IO = 0x800


class GpibError(Exception):
    """Adapter or bus error.  ``code`` is the adapter error code (or None)."""

    def __init__(self, message: str, code: int | None = None, data: bytes = b"",
                 count: int = 0, usb_timeout: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.data = data    # bytes read before the error
        self.count = count  # bytes written before the error
        self.usb_timeout = usb_timeout  # the adapter's reply never came

    @property
    def timeout(self) -> bool:
        return self.code == 10


# NI timeout steps T10us ... T100s = codes 0xF1 ... 0xFF (0xF0 = none)
_TIMEOUT_STEPS = (10e-6, 30e-6, 100e-6, 300e-6, 1e-3, 3e-3, 10e-3, 30e-3, 100e-3,
                  300e-3, 1.0, 3.0, 10.0, 30.0, 100.0)
# The adapter's clock runs slow: T1s ended a read after 1.44 s, T10s after 14.75 s.
_ADAPTER_SLOWDOWN = 1.5


def _timeout_code(seconds: float) -> int:
    """Adapter timeout code: the smallest NI step >= ``seconds``; 0 = none."""
    if seconds <= 0:
        return 0xF0
    for n, limit in enumerate(_TIMEOUT_STEPS):
        if seconds <= limit:
            return 0xF1 + n
    return 0x01 if seconds <= 300 else 0x02


def _timeout_seconds(code: int) -> float:
    """Nominal length of a timeout code (inf for 0xF0)."""
    if code == 0xF0:
        return float("inf")
    if 0xF1 <= code <= 0xFF:
        return _TIMEOUT_STEPS[code - 0xF1]
    return 300.0 if code == 0x01 else 1000.0


def _pad4(buf: bytearray) -> bytearray:
    buf += bytes(-len(buf) % 4)
    return buf


def _status(raw: bytes, off: int = 0) -> tuple[int, int, int, int]:
    """(id, ibsta, error code, count not transferred) of an 8-byte status block."""
    count = (-(raw[off + 4] | (raw[off + 5] << 8))) & 0xFFFF
    return raw[off], (raw[off + 1] << 8) | raw[off + 2], raw[off + 3], count


def _find_backend():
    """libusb-1.0 backend; prefers the DLL shipped by ``libusb-package``."""
    import usb.backend.libusb1
    try:
        import libusb_package
        backend = usb.backend.libusb1.get_backend(find_library=libusb_package.find_library)
        if backend is not None:
            return backend
    except ImportError:
        pass
    return usb.backend.libusb1.get_backend()


def list_adapters() -> list[dict]:
    """Attached NI GPIB-USB adapters: [{"name", "serial", "bus", "address"}]."""
    import usb.core
    found = []
    for dev in usb.core.find(find_all=True, idVendor=VID_NI, backend=_find_backend()) or ():
        if dev.idProduct in PRODUCTS:
            try:
                serial = dev.serial_number
            except (ValueError, usb.core.USBError):
                serial = None
            found.append({"name": PRODUCTS[dev.idProduct][0], "serial": serial,
                          "bus": dev.bus, "address": dev.address})
    return found


class NiUsbGpib:
    """One NI GPIB-USB adapter as system controller (board address ``pad``).

    Not thread-safe: use one instance from one thread.  ``timeout`` (s) is the
    bus timeout of every read/write/command; the USB wait is longer, so a
    stuck adapter ends in ``GpibError`` and never hangs the caller.
    """

    def __init__(self, serial: str | None = None, timeout: float = 10.0, pad: int = 0) -> None:
        try:
            import usb.core
            import usb.util
        except ImportError as exc:  # pragma: no cover
            raise GpibError("pyusb is required (pip install pyusb libusb-package)") from exc
        self._usb = usb
        backend = _find_backend()
        if backend is None:
            raise GpibError("no libusb-1.0 library found (pip install libusb-package)")
        self._backend = backend
        self._serial_want = serial.upper() if serial else None
        self.timeout = timeout
        self.pad = pad
        self._addressed: tuple | None = None  # (listener, talker) left by the last read
        self._bus_tcode: int | None = None    # timeout code now in the adapter
        self._stale = False                   # a late reply may still be queued
        self.ibsta = 0                        # adapter status of the last request
        self.t1_ns = 500                      # handshake T1 delay set by _init_chip
        devs = self._find_devices()
        if not devs:
            raise GpibError("no NI GPIB-USB adapter found"
                            + (f" with serial {serial}" if serial else "")
                            + " (Windows: is it bound to WinUSB?)")
        self.dev = devs[0]
        self.name, self.ep_out, self.ep_in = PRODUCTS[self.dev.idProduct]
        # A wedged adapter (firmware no longer answers EP0) is recovered by a
        # USB port reset here, so the caller never has to replug: retry the
        # whole claim+init a few times, resetting the device between attempts.
        # Linux only: on Windows/WinUSB libusb cannot reset the port
        # (dev.reset() just aborts and resets the pipes), so an EP0-dead
        # adapter still needs a replug there.
        last: Exception | None = None
        for _ in range(4):
            try:
                self._claim_and_init()
                return
            except (ValueError, usb.core.USBError) as exc:  # firmware not answering
                last = exc
            except BaseException:
                # any other failure (adapter not ready, no reply to the init
                # requests, Ctrl+C): give the interface back, or WinUSB keeps
                # it claimed and this process cannot open the adapter again
                # (measured 2026-12-06: "Access denied" even after gc)
                self._release()
                raise
            try:
                self.dev.reset()          # USB port reset (USBDEVFS_RESET)
            except usb.core.USBError:
                pass
            self._release()
            time.sleep(0.5)
            devs = self._find_devices()   # it may re-enumerate (new number)
            if not devs:
                raise GpibError(
                    f"{self.name} does not answer USB requests ({last}) - "
                    "adapter disappeared, check the USB cable") from last
            self.dev = devs[0]
        raise GpibError(f"{self.name} does not answer USB requests ({last}) - "
                        "USB port reset did not help, unplug and replug the adapter") from last

    def _find_devices(self) -> list:
        """All NI GPIB-USB adapters (optionally filtered by serial)."""
        usb = self._usb
        devs = [d for d in usb.core.find(find_all=True, idVendor=VID_NI,
                                         backend=self._backend) or ()
                if d.idProduct in PRODUCTS]
        if self._serial_want:
            keep = []
            for d in devs:
                try:
                    if (d.serial_number or "").upper() == self._serial_want:
                        keep.append(d)
                except (ValueError, usb.core.USBError):
                    pass
            devs = keep
        return devs

    def _claim_and_init(self) -> None:
        """Claim interface 0 and bring the adapter up.

        Raises GpibError (cannot open - permissions/driver) or
        ValueError/USBError (firmware not answering EP0 - the caller resets
        the device and retries).
        """
        usb = self._usb
        try:
            if sys.platform.startswith("linux") and self.dev.is_kernel_driver_active(0):
                self.dev.detach_kernel_driver(0)
            try:
                self.dev.get_active_configuration()
            except usb.core.USBError:
                self.dev.set_configuration()
            usb.util.claim_interface(self.dev, 0)
        except usb.core.USBError as exc:
            raise GpibError(f"cannot open {self.name}: {exc}"
                            " (Windows: WinUSB driver bound? another program using it?"
                            " Linux: permissions / udev rule?)") from exc
        self.serial = self.dev.serial_number  # ValueError/USBError: EP0 dead
        # A reply left over from an interrupted session: one already queued
        # comes at once (30 ms instead of 100 ms takes 70 ms off every open).
        self._drain(30)
        self._wait_for_ready()
        if self.dev.idProduct == PID_HS_PLUS:
            self._hs_plus_init()
        self._ctrl(_WAIT_REQ, 0x300, 0, 8)  # interrupt monitor off (as linux-gpib)
        self._init_chip()
        self.interface_clear()
        self.remote_enable(True)

    def recover(self) -> bool:
        """Recover a wedged adapter in place: USB port reset + full re-init.

        True when it answers again (retry the failed operation); False when
        even the port reset failed (the adapter is gone from the bus - check
        the USB cable).  On Windows/WinUSB libusb has no port reset -
        ``dev.reset()`` only aborts and resets the pipes (libusb 1.0.30
        source) - so there this is a pipe reset + re-init: harmless and
        enough after a stalled transfer, but an adapter whose firmware no
        longer answers EP0 still needs a replug."""
        try:
            self.dev.reset()
        except self._usb.core.USBError:
            return False
        self._release()
        time.sleep(0.5)
        devs = self._find_devices()
        if not devs:
            return False
        self.dev = devs[0]
        self.name, self.ep_out, self.ep_in = PRODUCTS[self.dev.idProduct]
        self._addressed = None
        self._stale = False
        try:
            self._claim_and_init()
            return True
        except (ValueError, self._usb.core.USBError, GpibError):
            self._release()
            return False

    # ------------------------------------------------------------- USB layer
    def _ctrl(self, request: int, value: int, index: int, length: int,
              timeout_ms: int = 1000, recipient: int = _CTRL_IN) -> bytes:
        return bytes(self.dev.ctrl_transfer(recipient, request, value, index, length, timeout_ms))

    def _bus_wait_ms(self) -> int:
        """Longest time the adapter may take to end a bus operation."""
        bus = _timeout_seconds(self._bus_tcode or _timeout_code(self.timeout))
        if bus == float("inf"):
            return 0  # libusb: no timeout
        return int(2000 + 1000 * bus * _ADAPTER_SLOWDOWN * 1.5)

    def _usb_timeout_ms(self) -> int:
        """USB wait for a bus operation: well past the adapter's own timeout."""
        return self._bus_wait_ms()

    def _bulk(self, out: bytes, in_len: int, timeout_ms: int | None = None) -> bytes:
        """Send one request and return the adapter's reply."""
        usb = self._usb
        if self._stale:
            self._drain()
            self._stale = False
        tmo = self._usb_timeout_ms() if timeout_ms is None else timeout_ms
        in_len = (in_len + 511) // 512 * 512  # whole packets: no libusb overflow
        try:
            self.dev.write(self.ep_out, out, tmo)
            return bytes(self.dev.read(self.ep_in, in_len, tmo))
        except usb.core.USBTimeoutError:
            # Ask the adapter to stop, then wait for its late reply so the next
            # request does not receive it.  (In tests STOP did not shorten a
            # pending read - the reply came when the adapter's timeout ran out.)
            try:
                self._ctrl(_STOP_REQ, 0, 0, 8)
                self.dev.read(self.ep_in, in_len, self._bus_wait_ms())
            except usb.core.USBError:
                self._stale = True  # drain before the next request
            raise GpibError("adapter did not answer (USB timeout)",
                            usb_timeout=True) from None
        except usb.core.USBError as exc:
            raise GpibError(f"USB error: {exc}") from exc

    def _apply_timeout(self) -> int:
        """Load the bus timeout into the adapter (register 2 of sub-device 2 -
        the read ignores the code in its own header); returns the code."""
        code = _timeout_code(self.timeout)
        if code != self._bus_tcode:
            self._write_registers(((_UNK2, 0x02, code),))
            self._bus_tcode = code
        return code

    def _drain(self, timeout_ms: int = 100) -> bytes:
        """Discard whatever the adapter still has queued on bulk IN."""
        stale = bytearray()
        while True:
            try:
                stale += bytes(self.dev.read(self.ep_in, 0x10000, timeout_ms))
            except self._usb.core.USBTimeoutError:
                return bytes(stale)
            except self._usb.core.USBError:
                return bytes(stale)

    def _wait_for_ready(self) -> None:
        self._ctrl(_SERIAL_REQ, 0, 0, 16)
        for _ in range(50):
            b = self._ctrl(_POLL_READY_REQ, 0, 0, 16, 100) + bytes(16)
            if b[6] or b[7] or b[10]:
                return
            time.sleep(0.1)
        raise GpibError(f"{self.name} did not become ready")

    def _hs_plus_init(self) -> None:
        self._ctrl(0x48, 0, 0, 16)
        self._ctrl(0x4B, 1, 0, 2)                   # LED stops blinking
        self._ctrl(0xF8, 0, 1, 9, recipient=0xC1)   # vendor, interface

    # -------------------------------------------------------- adapter requests
    def _write_registers(self, writes) -> int:
        out = bytearray((_REG_WRITE, len(writes), 0))
        for dev, addr, value in writes:
            out += bytes((dev, addr, value))
        resp = self._bulk(bytes(_pad4(out) + _TERM_BLOCK), 0x20, 1000)
        if len(resp) != 16:
            raise GpibError(f"register write: {len(resp)}-byte reply")
        sid, ibsta, err, _ = _status(resp)
        # The error field still holds the code of the previous read/write
        # (seen: 3, 10), so only the completed count tells success here.
        if sid != _REG_WRITE or resp[8] != len(writes):
            raise GpibError(f"register write failed (id {sid:#x}, error {err}, "
                            f"{resp[8]}/{len(writes)} done)", err)
        self.ibsta = ibsta
        return ibsta

    def _read_registers(self, regs) -> list[int]:
        """Read registers, three per request (the adapter answers only one
        3-value chunk however many were asked).  Only BSR is live; the other
        addresses return what the firmware last wrote there."""
        values = []
        for pos in range(0, len(regs), 3):
            group = regs[pos:pos + 3]
            out = bytearray((_REG_READ, len(group)))
            for dev, addr in group:
                out += bytes((dev, addr))
            resp = self._bulk(bytes(_pad4(out) + _TERM_BLOCK), 0x20, 1000)
            if resp[:1] != bytes((_REG_DATA_START,)):
                raise GpibError(f"register read: unexpected reply {resp.hex()}")
            values += resp[1:1 + len(group)]
        return values

    def _simple(self, msg_id: int, arg: int = 0) -> int:
        resp = self._bulk(bytes((msg_id, arg, 0, 0)) + _TERM_BLOCK, 0x20, 1000)
        if len(resp) != 12:
            raise GpibError(f"request {msg_id:#x}: {len(resp)}-byte reply")
        self.ibsta = _status(resp)[1]
        return self.ibsta

    def _init_chip(self) -> None:
        """TNT4882 set-up of linux-gpib's ni_usb_init: system controller,
        address ``pad``, no secondary address, T1 = 500 ns, plus the bus
        timeout register (2, 2) - verified on the adapter."""
        self._write_registers((
            (_UNK3, 0x10, 0x00),
            (_TNT, _CMDR, _SOFT_RESET),
            (_TNT, _AUXMR, _AUXRA_HLDA),
            (_TNT, _AUXCR, _AUXRA_HLDA),
            (_TNT, _HSSEL, 0x01),                # one-chip mode
            (_TNT, _AUXMR, _AUX_CR),
            (_TNT, _IMR0, 0x80),
            (_TNT, _IMR1, 0x00),
            (_TNT, _IMR2, 0x00),
            (_TNT, _IMR3, 0x00),
            (_TNT, _AUXMR, _AUX_HLDI),
            (_TNT, _AUXMR, _AUXRI_USTD_SISB),    # T1 delay 500 ns ...
            (_TNT, _AUXMR, _AUXRB_TRI),
            (_TNT, _CNT_KEYREG, 0x00),
            (_TNT, _AUXMR, _AUXRG_NTNL),         # no talking without listeners
            (_TNT, _CMDR, _SETSC),               # system controller
            (_TNT, _AUXMR, _AUX_CIFC),
            (_TNT, _ADR, self.pad),
            (_UNK2, 0x00, self.pad),
            (_TNT, _ADR, 0xE0),                  # no secondary address
            (_TNT, _ADMR, 0x31),
            (_UNK2, 0x01, 0x00),
            (_UNK2, 0x02, _timeout_code(self.timeout)),  # bus timeout
            (_TNT, 0x0F, 0x11),
            (_TNT, _AUXMR, _AUX_PON),
            (_TNT, _AUXMR, _AUX_CPPF),
        ))
        self._bus_tcode = _timeout_code(self.timeout)

    # ------------------------------------------------------ board-level I/O
    def take_control(self) -> int:
        """Assert ATN (synchronously)."""
        self._addressed = None
        return self._simple(_CAC, 1)

    def standby(self) -> int:
        """Release ATN."""
        return self._simple(_GTS)

    def interface_clear(self) -> None:
        """Pulse IFC: every device unaddressed, the adapter becomes CIC."""
        self._addressed = None
        self._simple(_SIC)

    def remote_enable(self, on: bool) -> None:
        self._aux(_AUX_SREN if on else _AUX_CREN)

    def _aux(self, cmd: int) -> int:
        """Write one auxiliary command to the TNT4882; returns ibsta."""
        return self._write_registers(((_TNT, _AUXMR, cmd),))

    def command(self, data: bytes) -> None:
        """Send command bytes (ATN must be asserted: ``take_control`` first)."""
        tcode = self._apply_timeout()
        for pos in range(0, len(data), 16):
            chunk = data[pos:pos + 16]
            out = bytearray((_COMMAND, (~(len(chunk) - 1)) & 0xFF, 0, tcode)) + chunk
            resp = self._bulk(bytes(_pad4(out) + _TERM_BLOCK), 0x10)
            if len(resp) != 12:
                raise GpibError(f"command: {len(resp)}-byte reply")
            _, self.ibsta, err, left = _status(resp)
            if err:
                raise GpibError(f"command {chunk.hex()}: {_ERRORS.get(err, err)}", err,
                                count=pos + len(chunk) - left)

    def write(self, data: bytes, eoi: bool = True) -> int:
        """Board write (the adapter must be addressed to talk); returns the
        byte count.  On an error ``GpibError.count`` = bytes sent before it.
        Call it with ATN still asserted (no ``standby()`` after addressing):
        GTS ends the adapter's talker state, the write itself releases ATN."""
        tcode = self._apply_timeout()
        for pos in range(0, max(len(data), 1), _MAX_IO):
            chunk = data[pos:pos + _MAX_IO]
            last = pos + _MAX_IO >= len(data)
            c = ~(len(chunk) - 1)
            out = bytearray((_WRITE, c & 0xFF, (c >> 8) & 0xFF, tcode, 0, 0,
                             0x08 if (eoi and last) else 0, 0)) + chunk
            resp = self._bulk(bytes(_pad4(out) + _TERM_BLOCK), 0x10)
            if len(resp) != 12:
                raise GpibError(f"write: {len(resp)}-byte reply")
            _, self.ibsta, err, left = _status(resp)
            if err:
                raise GpibError(f"write: {_ERRORS.get(err, err)} "
                                f"({len(chunk) - left}/{len(chunk)} bytes sent)", err,
                                count=pos + len(chunk) - left)
        return len(data)

    def read(self, length: int = _MAX_IO, eos: int | None = None,
             eos_8bit: bool = True) -> tuple[bytes, bool]:
        """Board read of up to ``length`` bytes (capped at ``_MAX_IO`` = 2 kB
        per request - callers loop; on Linux a single bigger read is harmless,
        the cap is a conservative bound kept for the Windows behavior); returns
        (data, END seen).

        Stops at EOI, at the ``eos`` byte when one is given (8-bit compare, or
        7-bit with ``eos_8bit=False``), or when ``length`` bytes arrived.  A
        bus timeout raises ``GpibError`` (``.timeout``) with the bytes read
        before it.
        """
        length = max(1, min(length, _MAX_IO))
        c = ~(length - 1)
        # The adapter refuses (error 4) EOS bits without REOS: all 0 when unused.
        mode = char = 0
        if eos is not None:
            mode = _RD_REOS | _RD_BIN if eos_8bit else _RD_REOS
            char = eos & 0xFF
        out = bytearray((_READ, mode, char, self._apply_timeout(), c & 0xFF, (c >> 8) & 0xFF, 0, 0))
        out += bytes((_REG_WRITE, 2, 0, _TNT, _AUXMR, _AUX_HLDI, _TNT, _AUXMR, _AUX_CLEAR_END))
        resp = self._bulk(bytes(_pad4(out) + _TERM_BLOCK), (length // 30 + 1) * 0x20 + 0x20)
        data, ibsta, err = self._parse_read(resp, length)
        self.ibsta = ibsta
        if err:
            raise GpibError(f"read: {_ERRORS.get(err, err)} after {len(data)} bytes", err, data)
        end = bool(ibsta & END)
        if eos is not None and data:  # stopped on the EOS byte = END as well
            mask = 0xFF if eos_8bit else 0x7F
            end = end or (data[-1] & mask) == (eos & mask)
        return data, end

    @staticmethod
    def _parse_read(raw: bytes, length: int) -> tuple[bytes, int, int]:
        """(data, ibsta, error) of a read reply: data blocks, then a status block."""
        data = bytearray()
        i = 0
        while True:
            if i >= len(raw) or raw[i] not in (_RD_DATA, _RD_XDATA):
                break
            block_len = 15 if raw[i] == _RD_DATA else 30
            i += 1 if raw[i] == _RD_DATA else 2  # the 30-byte block has a 0 after its id
            data += raw[i:i + block_len]
            i += block_len
        if i + 8 > len(raw):
            raise GpibError(f"read: reply ends without status {raw[:48].hex()}")
        sid, ibsta, err, left = _status(raw, i)
        if sid != _RD_STATUS:
            raise GpibError(f"read: unexpected reply {raw[:48].hex()}")
        # The status block's count is authoritative: after a timeout the
        # adapter still sends a full block of stale buffer bytes.
        return bytes(data[:max(0, length - left)]), ibsta, err

    def lines(self) -> dict[str, bool]:
        """State of the GPIB control lines (True = asserted)."""
        bsr = self._read_registers(((_TNT, _BSR),))[0]
        return {name: bool(bsr & bit) for name, bit in _LINES}

    def status(self) -> int:
        """Current ibsta of the adapter (SRQI from the live SRQ line)."""
        st = _status(self._ctrl(_WAIT_REQ, 0x200, 0, 8))[1] & ~SRQI
        if self.lines()["SRQ"]:
            st |= SRQI
        self.ibsta = st
        return st

    def set_pad(self, pad: int) -> None:
        """Change the adapter's own primary address (0..30)."""
        self._write_registers(((_TNT, _ADR, pad), (_UNK2, 0x00, pad)))
        self.pad = pad

    def set_t1(self, ns: int) -> int:
        """Source handshake T1 delay: <= 350, <= 500, <= 1100 ns or 2000 ns.
        Returns the delay set (linux-gpib ni_usb_setup_t1_delay)."""
        actual = next(step for step in (350, 500, 1100, 2000) if ns <= step or step == 2000)
        self._write_registers((
            (_TNT, _AUXMR, _AUXRI_USTD_SISB if actual <= 1100 else _AUXRI_SISB),
            (_TNT, _AUXMR, _AUXRB_TRI if actual <= 500 else _AUXRB),
            (_TNT, _CNT_KEYREG, _KEYREG_MSTD if actual <= 350 else 0),
        ))
        self.t1_ns = actual
        return actual

    # ------------------------------------------------------ device-level I/O
    def _address(self, listener: int, talker: int, standby: bool = True) -> None:
        self.take_control()
        self.command(bytes((UNL, 0x20 | listener, 0x40 | talker)))
        if standby:
            self.standby()

    def dev_write(self, pad: int, data: bytes, eoi: bool = True) -> None:
        """Send ``data`` to the device at ``pad`` (EOI on the last byte).

        No GTS before the write: on this adapter GTS drops the board's talker
        state (write -> addressing error 3); the write releases ATN itself.
        ``eoi=False`` (an intermediate chunk) never completes on the 54622D -
        the transfer hangs until the bus timeout - so a message longer than
        the device's input buffer cannot be split; see the note at ``_MAX_IO``.
        """
        self._address(pad, self.pad, standby=False)
        self.write(data, eoi)

    def dev_read(self, pad: int, length: int = _MAX_IO) -> tuple[bytes, bool]:
        """Read from the device at ``pad``; consecutive reads are not re-addressed."""
        if self._addressed != (self.pad, pad):
            self._address(self.pad, pad)
            self._addressed = (self.pad, pad)
        try:
            data, end = self.read(length)
        except GpibError:
            self._addressed = None
            raise
        if end:
            self._addressed = None
        return data, end

    def query(self, pad: int, text: str) -> str:
        self.dev_write(pad, text.encode("ascii") + b"\n")
        out = bytearray()
        while True:
            data, end = self.dev_read(pad)
            out += data
            if end or out.endswith(b"\n"):
                return out.decode("ascii", "replace").rstrip("\r\n")

    def clear(self, pad: int) -> None:
        """Selected Device Clear: the device empties its buffers, resets its parser."""
        self.take_control()
        self.command(bytes((UNL, 0x20 | pad, SDC)))

    def local(self, pad: int) -> None:
        """Go To Local for the device at ``pad``."""
        self.take_control()
        self.command(bytes((UNL, 0x20 | pad, GTL)))

    def trigger(self, pads) -> None:
        """Group Execute Trigger to the devices at ``pads`` (one int or several)."""
        pads = [pads] if isinstance(pads, int) else list(pads)
        self.take_control()
        self.command(bytes([UNL] + [0x20 | p for p in pads] + [GET]))

    def local_lockout(self) -> None:
        """Local Lockout (universal): front panels of devices in remote lock."""
        self.take_control()
        self.command(bytes((LLO,)))

    def listener(self, pad: int) -> bool:
        """Is a device listening at ``pad``?  The adapter addresses itself to
        talk (an active talker does not hold NDAC), the device to listen, and
        reads NDAC.  Nothing is sent to the device.  Raises GpibError (code 5)
        on an empty bus."""
        self.take_control()
        self.command(bytes((UNL, 0x20 | pad, 0x40 | self.pad)))
        self.standby()
        present = self.lines()["NDAC"]
        self.take_control()
        self.command(bytes((UNL, UNT)))
        return present

    def serial_poll(self, pad: int) -> int:
        self.take_control()
        self.command(bytes((UNL, SPE, 0x20 | self.pad, 0x40 | pad)))
        self.standby()
        try:
            data, _ = self.read(1)
        finally:
            self.take_control()
            self.command(bytes((SPD, UNT)))
        return data[0] if data else -1

    def listeners(self, pads=range(1, 31)) -> list[int]:
        """Addresses that answer as listeners (NDAC held after addressing).

        Nothing is sent to the devices except addressing.  Raises GpibError
        (code 5) when no device on the bus is powered/connected.
        """
        return [pad for pad in pads if pad != self.pad and self.listener(pad)]

    def close(self) -> None:
        try:
            self.remote_enable(False)  # every device back to local
        except GpibError:
            pass
        self._release()

    def _release(self) -> None:
        try:
            self._usb.util.release_interface(self.dev, 0)
        except Exception:  # noqa: BLE001
            pass
        self._usb.util.dispose_resources(self.dev)

    def __enter__(self) -> "NiUsbGpib":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


def _selftest_lines(g: NiUsbGpib, check) -> None:
    g.remote_enable(False)
    ren_off = g.lines()["REN"]
    g.remote_enable(True)
    ren_on = g.lines()["REN"]
    check("REN line follows remote_enable()", ren_on and not ren_off)
    on = g.take_control()
    atn_on = g.lines()["ATN"]
    off = g.standby()
    atn_off = g.lines()["ATN"]
    check("ATN line + ibsta: take_control() asserts, standby() releases",
          atn_on and not atn_off and bool(on & ATN) and not off & ATN,
          f"ibsta {on:#06x} / {off:#06x}")


def _selftest_errors(g: NiUsbGpib, check, skip, code_of) -> None:
    g.take_control()
    try:
        listeners = g.listeners()
    except GpibError:
        listeners = []              # nothing answers = empty bus
    err = code_of(lambda: g.command(bytes((UNL,))))
    if listeners:
        # with a device on the bus the command byte is accepted (it holds
        # NDAC), so an ENOL write timeout cannot be observed here
        skip("command byte on an empty bus -> 'no devices' (5)",
             f"{len(listeners)} listener(s) on the bus ({listeners}) - "
             f"the write is accepted, code {err}")
    else:
        check("command byte on an empty bus -> 'no devices' (5)",
              err == 5, f"code {err}")
    g.standby()
    err = code_of(lambda: g.write(b"x"))
    check("write while not addressed to talk -> addressing error (3)", err == 3, f"code {err}")
    try:
        g.remote_enable(True)
        ok = True
    except GpibError:
        ok = False
    check("register write right after a failed write (stale error code ignored)", ok)


def _selftest_timeouts(g: NiUsbGpib, check, code_of) -> None:
    g.take_control()
    g._aux(_AUX_LTN)  # the adapter itself listens; nobody talks
    g.standby()
    for tmo, lo, hi in ((0.1, 0.0, 0.6), (1.0, 1.0, 2.2)):
        g.timeout = tmo
        t = time.monotonic()
        err = code_of(lambda: g.read(16))
        dt = time.monotonic() - t
        check(f"read with no talker ends with a bus timeout after ~{tmo:g} s x1.45",
              err == 10 and lo <= dt <= hi, f"code {err}, {dt:.2f} s")
    g.timeout, usb_tmo = 3.0, g._usb_timeout_ms
    g._usb_timeout_ms = lambda: 1500  # USB gives up long before the adapter
    t = time.monotonic()
    try:
        g.read(16)
        msg = "no error"
    except GpibError as exc:
        msg = str(exc)
    g._usb_timeout_ms, g.timeout = usb_tmo, 0.1
    err = code_of(lambda: g.read(16))  # in step again: its own reply, not the old one
    dt = time.monotonic() - t
    check("USB timeout -> late reply absorbed, next request in step",
          "USB timeout" in msg and err == 10, f"{dt:.1f} s, next read code {err}")
    g.timeout = 1.0
    g.take_control()
    g._aux(_AUX_LUN)


def _selftest_latency(g: NiUsbGpib, check) -> None:
    n = 100
    t = time.monotonic()
    for _ in range(n):
        g.lines()
    bulk_ms = (time.monotonic() - t) * 1000 / n
    t = time.monotonic()
    for _ in range(n):
        g.status()
    ctrl_ms = (time.monotonic() - t) * 1000 / n
    check("request latency", bulk_ms < 20 and ctrl_ms < 20,
          f"bulk round trip {bulk_ms:.2f} ms, control {ctrl_ms:.2f} ms")


def adapter_selftest(serial: str | None = None) -> int:
    """Checks that need only the adapter (nothing else on the bus); returns
    the number of failures.  Data transfer itself needs a device."""
    fails = 0
    skipped = 0

    def check(name: str, ok: bool, detail: str = "") -> None:
        nonlocal fails
        fails += not ok
        print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail else ""), flush=True)

    def skip(name: str, detail: str = "") -> None:
        nonlocal skipped
        skipped += 1
        print(f"SKIP  {name}" + (f"  ({detail})" if detail else ""), flush=True)

    def code_of(fn) -> int | None:
        try:
            fn()
        except GpibError as exc:
            return exc.code
        return None

    t0 = time.monotonic()
    g = NiUsbGpib(serial, timeout=1.0)
    try:
        check("open: ready, chip init, IFC, REN", True,
              f"{g.name} {g.serial}, {1000 * (time.monotonic() - t0):.0f} ms")
        st = g.status()
        check("adapter is system controller and CIC", bool(st & CIC), f"ibsta {st:#06x}")
        _selftest_lines(g, check)
        _selftest_errors(g, check, skip, code_of)
        _selftest_timeouts(g, check, code_of)
        _selftest_latency(g, check)
    finally:
        g.close()

    ok = True
    for _ in range(3):
        with NiUsbGpib(serial, timeout=1.0) as h:
            ok &= bool(h.status() & CIC)
    check("close + reopen 3x", ok)
    tail = f", {skipped} skipped" if skipped else ""
    print(f"{'all checks passed' if not fails else f'{fails} check(s) FAILED'}{tail}")
    return fails


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--serial", help="adapter serial number (several adapters attached)")
    p.add_argument("--timeout", type=float, default=3.0, help="bus timeout [s]")
    sub = p.add_subparsers(dest="cmd", required=True)
    sub.add_parser("list", help="attached adapters (does not open them)")
    sub.add_parser("selftest", help="adapter checks, no instrument needed")
    sub.add_parser("info")
    sub.add_parser("find")
    s = sub.add_parser("query")
    s.add_argument("pad", type=int)
    s.add_argument("text")
    s = sub.add_parser("clear")
    s.add_argument("pad", type=int)
    args = p.parse_args(argv)

    if args.cmd == "list":
        for a in list_adapters():
            print(f"{a['name']}  serial {a['serial']}  (bus {a['bus']}, address {a['address']})")
        return 0
    try:
        if args.cmd == "selftest":
            return 1 if adapter_selftest(args.serial) else 0
        with NiUsbGpib(args.serial, args.timeout) as g:
            if args.cmd == "info":
                print(f"{g.name} serial {g.serial}, board address {g.pad}, ibsta {g.status():#06x}")
                print("lines:", " ".join(n for n, on in g.lines().items() if on) or "none asserted")
            elif args.cmd == "find":
                found = g.listeners()
                print("listeners at:", " ".join(map(str, found)) if found else "none")
            elif args.cmd == "query":
                print(g.query(args.pad, args.text))
            elif args.cmd == "clear":
                g.clear(args.pad)
                print(f"device clear sent to {args.pad}")
    except GpibError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
