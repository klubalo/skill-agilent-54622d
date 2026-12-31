#!/usr/bin/env python3
"""Minimal MicroPython raw-REPL client (pyserial only) for the ESP32 test rig.

    esp_repl.py --port /dev/ttyACM0 exec "print(1+1)"   # Windows: --port COM3
    esp_repl.py --port /dev/ttyACM0 put siggen.py          # copy a file to the board
    esp_repl.py --port /dev/ttyACM0 run "import siggen; siggen.uart()"   # don't wait
    esp_repl.py --port /dev/ttyACM0 stop                   # Ctrl-C the running code
    esp_repl.py --port /dev/ttyACM0 reset                  # soft reset

The port is opened with DTR and RTS de-asserted so the board's auto-reset
circuit does not reboot the ESP32.
"""

from __future__ import annotations

import os
import sys
import time

import serial

ENV_PORT = "ESP_TESTBENCH_PORT"

# USB-serial bridges that ESP32 boards present themselves as.  The choice is
# deliberate: FTDI adapters (the usual USB-RS232 cables, and the ones this rig
# may sit next to) are never matched, because on a shared host they belong to
# something else.
BRIDGES = ((0x1A86, 0x55D4),   # CH9102 (ESP32-C3 and most "D1 Mini32" clones)
           (0x1A86, 0x7523),   # CH340
           (0x10C4, 0xEA60))   # CP210x


def default_port():
    """Serial port of the ESP32 rig, or ``None`` when there is no obvious one.

    ``$ESP_TESTBENCH_PORT`` wins; otherwise the first attached bridge from
    ``BRIDGES`` (a plain USB ACM device as a last resort).  Nothing here is
    tied to one machine - pass ``--port`` or set the variable to override.
    """
    env = os.environ.get(ENV_PORT)
    if env:
        return env
    try:
        from serial.tools import list_ports
    except ImportError:
        return None
    ports = list(list_ports.comports())
    for vid, pid in BRIDGES:
        for p in ports:
            if (p.vid, p.pid) == (vid, pid):
                return p.device
    for p in ports:
        if p.device.endswith(("ACM0", "ACM1", "ACM2", "ACM3")):
            return p.device
    return None


class ReplError(Exception):
    pass


class Repl:
    def __init__(self, port: str, baud: int = 115200):
        s = serial.Serial()
        s.port, s.baudrate, s.timeout = port, baud, 0.05
        s.dtr = False
        s.rts = False
        s.open()
        self.s = s
        self._buf = bytearray()

    def close(self):
        self.s.close()

    def _read_until(self, marker: bytes, timeout: float) -> bytes:
        """Bytes up to and including ``marker``; the rest stays buffered."""
        end = time.monotonic() + timeout
        while marker not in self._buf:
            if time.monotonic() > end:
                raise ReplError(f"timeout waiting for {marker!r}; got {bytes(self._buf[-200:])!r}")
            self._buf += self.s.read(256)
        i = self._buf.index(marker) + len(marker)
        out, self._buf = bytes(self._buf[:i]), self._buf[i:]
        return out

    def interrupt(self):
        self.s.write(b"\r\x03\x03")
        time.sleep(0.2)
        self.s.reset_input_buffer()
        self._buf.clear()

    def enter_raw(self):
        """Enter the raw REPL.

        Opening the port can reset the board (the auto-reset circuit reacts to
        DTR/RTS), so the ESP32 may still be booting when we send Ctrl-A.  Wait
        for the boot banner to settle first, then retry Ctrl-A until the raw
        REPL prompt appears.
        """
        self.interrupt()
        deadline = time.monotonic() + 15.0
        while True:
            self.s.write(b"\r\x01")
            try:
                self._read_until(b"raw REPL; CTRL-B to exit\r\n>", 3)
                return
            except ReplError:
                if time.monotonic() >= deadline:
                    raise
                # Still booting (or the banner was not consumed yet): drain the
                # input and try again.
                self.s.reset_input_buffer()
                self._buf.clear()
                time.sleep(0.5)

    def exit_raw(self):
        self.s.write(b"\x02")

    def soft_reset(self):
        self.enter_raw()
        self.s.write(b"\x04")
        self._read_until(b"soft reboot", 5)
        time.sleep(1.0)
        self.s.reset_input_buffer()

    def hard_reset(self, baud: int = 115200):
        """Pulse EN through RTS (DTR stays low = normal boot); waits for the REPL."""
        self.s.baudrate = baud
        self.s.rts = True
        time.sleep(0.1)
        self.s.rts = False
        time.sleep(2.0)  # boot + main.py
        self.s.reset_input_buffer()
        self._buf.clear()
        self.interrupt()

    def exec(self, code: str, timeout: float = 15.0, wait: bool = True) -> str:
        """Run ``code`` in raw REPL; return stdout (raises on a Python error)."""
        self.enter_raw()
        data = code.encode()
        for i in range(0, len(data), 256):
            self.s.write(data[i:i + 256])
            time.sleep(0.01)
        self.s.write(b"\x04")
        self._read_until(b"OK", 3)
        if not wait:
            return ""
        stdout = self._read_until(b"\x04", timeout)[:-1].decode(errors="replace")
        stderr = self._read_until(b"\x04", 3)[:-1].decode(errors="replace").strip()
        self._read_until(b">", 2)
        if stderr:
            raise ReplError(stderr)
        return stdout

    def put(self, local: str, remote: str | None = None):
        remote = remote or os.path.basename(local)
        with open(local, "rb") as f:
            data = f.read()
        self.exec(f"f=open({remote!r},'wb')")
        for i in range(0, len(data), 512):
            self.exec(f"f.write({data[i:i + 512]!r})")
        self.exec("f.close()")
        size = int(self.exec(f"import os; print(os.stat({remote!r})[6])").strip())
        if size != len(data):
            raise ReplError(f"size mismatch {size} != {len(data)}")
        return size


def main(argv=None) -> int:
    import argparse

    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--port", default=default_port())
    p.add_argument("--timeout", type=float, default=15.0)
    sub = p.add_subparsers(dest="cmd", required=True)
    s = sub.add_parser("exec")
    s.add_argument("code")
    s = sub.add_parser("run")
    s.add_argument("code")
    s = sub.add_parser("put")
    s.add_argument("local")
    s.add_argument("remote", nargs="?")
    sub.add_parser("stop")
    sub.add_parser("reset")
    args = p.parse_args(argv)
    if not args.port:
        p.error(f"--port or ${ENV_PORT} required")

    r = Repl(args.port)
    try:
        if args.cmd == "exec":
            print(r.exec(args.code, timeout=args.timeout), end="")
        elif args.cmd == "run":
            r.exec(args.code, wait=False)
            print("started")
        elif args.cmd == "put":
            print(f"wrote {r.put(args.local, args.remote)} bytes")
        elif args.cmd == "stop":
            r.interrupt()
            print("interrupted")
        elif args.cmd == "reset":
            r.soft_reset()
            print("soft reset")
    except ReplError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        r.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
