"""Wiring of the ESP32 test rig, read from ``pinmap.json`` (``map_pins.py``).

The hardware tests ask for roles - a UART line, three SPI lines in one pod, the
analog channels the ESP drives, ... - instead of hard-coding GPIO numbers, so
they follow a rewired rig once ``map_pins.py`` has re-measured it.  A role
keeps the lines the tests were written for (``PREFERRED``) while the ESP drives
all of them; otherwise the first suitable driven lines are taken.  A role that
the wiring cannot fill is None and the tests that need it are skipped.

``$ESP_TESTBENCH_PINMAP`` points to another map file.
"""

from __future__ import annotations

import json
import os

HERE = os.path.dirname(os.path.abspath(__file__))
DAC_OF_GPIO = {25: 1, 26: 2}          # siggen DAC numbers (dac(), cw(), wave() x/y)
SPARE_INPUTS = (33, 32, 27, 14)       # unwired GPIOs usable as SPI MISO (input)
Z_GPIO = 4                            # siggen.xy(blank=...) drives the Z axis on GPIO4
ROLE_SIZE = {"ser": 1, "pulse": 1, "idle": 1, "i2c": 2, "spi": 3, "group": 4}
PREFERRED = {"ser": ("D4",), "pulse": ("D10",), "idle": ("D6",), "i2c": ("D2", "D3"),
             "spi": ("D11", "D13", "D14"), "group": ("D2", "D3", "D4", "D5")}


def pod(line: str) -> str:
    """'D3' -> 'POD1', 'D12' -> 'POD2'."""
    return "POD1" if int(line[1:]) < 8 else "POD2"


def long_name(src: str) -> str:
    """'CHAN2' -> 'CHANnel2' (the form :TRIGger/:MARKer/... settings want)."""
    return "CHANnel" + src[4:] if src.startswith("CHAN") else src


class Rig:
    def __init__(self, path: str | None = None) -> None:
        self.path = path or os.environ.get("ESP_TESTBENCH_PINMAP") or os.path.join(HERE, "pinmap.json")
        with open(self.path, encoding="utf-8") as f:
            m = json.load(f)
        self.mapped = m.get("mapped", "?")
        self.gpio = {dn: g for dn, g in m["dn_to_gpio"].items() if isinstance(g, int)}
        self.analog = {ch: m[k] for ch, k in (("CHAN1", "ch1"), ("CHAN2", "ch2"))
                       if isinstance(m.get(k), int)}
        self.ext = m["ext"] if isinstance(m.get("ext"), int) else None
        self.quiet_lines = tuple(m.get("flash") or ()) + tuple(
            x for x in (m.get("uart_tx"), m.get("uart_rx")) if x)  # toggle by themselves
        unused = m.get("unused_gpio") or []
        self.spare = next((g for g in SPARE_INPUTS if g in unused), None)
        self.roles = {r: self._role(r) for r in ROLE_SIZE}
        if self.roles["idle"] and self.roles["group"] and self.roles["idle"][0] in self.roles["group"]:
            rest = [d for d in self._driven() if d not in self.roles["group"]]
            self.roles["idle"] = (rest[0],) if rest else None

    # -- role selection -----------------------------------------------------
    def _driven(self) -> list[str]:
        """Driven lines, plain GPIOs before the DAC pads (those also feed analog tests)."""
        lines = sorted(self.gpio, key=lambda d: int(d[1:]))
        return [d for d in lines if self.gpio[d] not in DAC_OF_GPIO] + \
               [d for d in lines if self.gpio[d] in DAC_OF_GPIO]

    def _role(self, role: str):
        want = PREFERRED[role]
        if all(d in self.gpio for d in want):
            return want
        n, driven = ROLE_SIZE[role], self._driven()
        for p in ("POD1", "POD2"):
            in_pod = [d for d in driven if pod(d) == p]
            if role == "group":  # consecutive numbers: the tests read a 4-bit value
                nums = sorted(int(d[1:]) for d in in_pod)
                for k in nums:
                    if all(k + i in nums for i in range(n)):
                        return tuple(f"D{k + i}" for i in range(n))
            elif len(in_pod) >= n:
                return tuple(in_pod[:n])
        return None

    # -- queries --------------------------------------------------------------
    def lines(self, role: str):
        """Dn names of a role (tuple) or None."""
        return self.roles[role]

    def pins(self, role: str):
        """GPIO numbers of a role (tuple) or None."""
        r = self.roles[role]
        return tuple(self.gpio[d] for d in r) if r else None

    def esp_analog(self) -> list[tuple[str, int]]:
        """[(channel, gpio)] of the analog channels the ESP drives, CHAN1 first."""
        return sorted(self.analog.items())

    def dac(self, ch: str):
        """siggen DAC number feeding ``ch`` (1/2) or None."""
        return DAC_OF_GPIO.get(self.analog.get(ch))

    def shared_dac(self):
        """(Dn, channel, dac) of a digital line on the same DAC pad as an
        analog channel - the digital threshold can be measured against the
        analog reading there - or None."""
        for dn, g in sorted(self.gpio.items(), key=lambda kv: int(kv[0][1:])):
            for ch, ga in self.esp_analog():
                if g == ga and self.dac(ch):
                    return dn, ch, self.dac(ch)
        return None

    def describe(self) -> str:
        roles = " ".join(f"{r}={'/'.join(v) if v else '-'}" for r, v in self.roles.items())
        ana = " ".join(f"{ch}=GPIO{g}" + (f"(DAC{self.dac(ch)})" if self.dac(ch) else "")
                       for ch, g in self.esp_analog()) or "none"
        return (f"rig {os.path.basename(self.path)} ({self.mapped}): {roles}; analog {ana}; "
                f"EXT {'GPIO' + str(self.ext) if self.ext is not None else '-'}")
