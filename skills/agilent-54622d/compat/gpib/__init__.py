"""``gpib`` module of linux-gpib / gpib-ctypes, served by gpib488.py.

Lets scripts written for the linux-gpib Python binding (``import gpib``,
``from Gpib import Gpib``) - and pyvisa-py's GPIB support, which loads those
two modules - run on the NI GPIB-USB-HS adapter without NI-488.2 or the
linux-gpib kernel driver.  Put this folder first on the module path:

    PYTHONPATH=<skill>/compat python script.py          (Linux)
    set PYTHONPATH=<skill>\\compat & python script.py   (Windows cmd)

Calls raise ``GpibError`` when ibsta has ERR (``.code`` = iberr), like
gpib-ctypes.  Do not install gpib-ctypes next to it: pyvisa-py prefers that.
"""
from __future__ import annotations

import os
import sys

_SKILL = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _SKILL not in sys.path:
    sys.path.insert(0, _SKILL)
import gpib488 as _ni  # noqa: E402

# Re-export NI constants under the names linux-gpib uses.
for _name in dir(_ni):
    if _name[:1].isupper() or _name.startswith(("Ibc", "Iba")):
        globals()[_name] = getattr(_ni, _name)
NO_SAD, ALL_SAD = _ni.NO_SAD, _ni.ALL_SAD


class GpibError(Exception):
    """``funcname() error: Iberr <code>, <text>``; ``.code`` = iberr."""

    def __init__(self, funcname: str) -> None:
        self.code = _ni.iberr
        self.sverrno = None
        super().__init__(f"{funcname}() error: Iberr {self.code}, "
                         f"{_ni.ERRORS.get(self.code, 'unknown error')}")


def _check(funcname: str, sta: int) -> int:
    if sta & _ni.ERR:
        raise GpibError(funcname)
    return sta


def ask(handle: int, conf: int) -> int:
    value = _ni.ibask(handle, conf)
    _check("ask", _ni.ibsta)
    return value


def clear(handle: int) -> None:
    _check("clear", _ni.ibclr(handle))


def close(handle: int) -> None:
    if handle >= 16:  # board descriptors are board numbers: nothing to free
        _check("close", _ni.ibonl(handle, 0))


def command(handle: int, cmd) -> int:
    return _check("command", _ni.ibcmd(handle, cmd))


def config(handle: int, conf: int, value: int) -> int:
    _check("config", _ni.ibconfig(handle, conf, value))
    return _ni.iberr  # previous value, as ibconfig leaves it


def dev(board: int, pad: int, sad: int = NO_SAD, tmo: int = _ni.T30s, sendeoi: int = 1,
        eos: int = 0) -> int:
    ud = _ni.ibdev(board, pad, sad, tmo, sendeoi, eos)
    if ud < 0:
        raise GpibError("dev")
    return ud


def find(name: str) -> int:
    ud = _ni.ibfind(name)
    if ud < 0:
        raise GpibError("find")
    return ud


def ibcnt() -> int:
    return _ni.ibcnt


def ibloc(handle: int) -> int:
    return _check("ibloc", _ni.ibloc(handle))


def ibsta() -> int:
    return _ni.ibsta


def interface_clear(handle: int) -> None:
    _check("interface_clear", _ni.ibsic(handle))


def lines(board: int) -> int:
    word = _ni.iblines(board)
    _check("lines", _ni.ibsta)
    return word


def listener(board: int, pad: int, sad: int = NO_SAD) -> bool:
    present = _ni.ibln(board, pad, sad)
    _check("listener", _ni.ibsta)
    return present


def read(handle: int, length: int = 512) -> bytes:
    data = _ni.ibrd(handle, length)
    _check("read", _ni.ibsta)
    return data


def remote_enable(handle: int, enable: int) -> None:
    _check("remote_enable", _ni.ibsre(handle, 1 if enable else 0))


def serial_poll(handle: int) -> int:
    stb = _ni.ibrsp(handle)
    _check("serial_poll", _ni.ibsta)
    return stb


def spoll_bytes(handle: int) -> int:
    """Status bytes queued by ibwait(RQS) for this device."""
    _, dev_ = _ni._lookup(handle)
    return len(dev_.stb_queue) if dev_ else 0


def timeout(handle: int, t: int) -> int:
    return _check("timeout", _ni.ibtmo(handle, t))


def trigger(handle: int) -> None:
    _check("trigger", _ni.ibtrg(handle))


def version() -> str:
    return _ni.ibvers()


def wait(handle: int, eventmask: int) -> int:
    return _check("wait", _ni.ibwait(handle, eventmask))


def write(handle: int, data) -> int:
    if isinstance(data, str):
        data = data.encode("latin-1")
    return _check("write", _ni.ibwrt(handle, data))


def write_async(handle: int, data) -> int:
    return write(handle, data)
