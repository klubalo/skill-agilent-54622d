"""``Gpib`` class of linux-gpib / gpib-ctypes, served by gpib488.py.

    Gpib("gpib0")              board (or a ``devN`` name)
    Gpib(0)                    board 0
    Gpib(0, 7[, sad[, timeout[, send_eoi[, eos_mode]]]])   device, like ibdev()

(``gpib`` is a package folder next to this file: on Windows ``gpib.py`` and
``Gpib.py`` would be the same file.)
"""
from __future__ import annotations

import gpib

RQS = 1 << 11
SRQ = 1 << 12
TIMO = 1 << 14


class Gpib:
    def __init__(self, name="gpib0", pad=None, sad=0, timeout=13, send_eoi=1, eos_mode=0):
        self._own = False
        if isinstance(name, str):
            self.id = gpib.find(name)
            self._own = self.id >= 16
        elif pad is None:
            self.id = name
        else:
            self.id = gpib.dev(name, pad, sad, timeout, send_eoi, eos_mode)
            self._own = True

    def __del__(self):
        try:
            self.close()
        except Exception:  # noqa: BLE001 - interpreter shutdown
            pass

    def __repr__(self):
        return f"{self.__class__.__name__}({self.id})"

    def close(self):
        if self._own:
            self._own = False
            gpib.close(self.id)

    def command(self, cmd):
        return gpib.command(self.id, cmd)

    def config(self, option, value):
        self.res = gpib.config(self.id, option, value)
        return self.res

    def interface_clear(self):
        gpib.interface_clear(self.id)

    def write(self, data):
        gpib.write(self.id, data)

    def write_async(self, data):
        gpib.write_async(self.id, data)

    def read(self, len=512):  # noqa: A002 - linux-gpib's parameter name
        self.res = gpib.read(self.id, len)
        return self.res

    def listener(self, pad, sad=0):
        self.res = gpib.listener(self.id, pad, sad)
        return self.res

    def lines(self):
        self.res = gpib.lines(self.id)
        return self.res

    def ask(self, option):
        self.res = gpib.ask(self.id, option)
        return self.res

    def clear(self):
        gpib.clear(self.id)

    def wait(self, mask):
        return gpib.wait(self.id, mask)

    def serial_poll(self):
        self.spb = gpib.serial_poll(self.id)
        return self.spb

    def trigger(self):
        gpib.trigger(self.id)

    def remote_enable(self, val):
        gpib.remote_enable(self.id, val)

    def ibloc(self):
        self.res = gpib.ibloc(self.id)
        return self.res

    def ibsta(self):
        self.res = gpib.ibsta()
        return self.res

    def ibcnt(self):
        self.res = gpib.ibcnt()
        return self.res

    def timeout(self, value):
        return gpib.timeout(self.id, value)
