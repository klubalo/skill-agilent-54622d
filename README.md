# agilent-54622d - a Claude Code skill for the Agilent 54622D oscilloscope

It lets Claude measure with an Agilent / Keysight 54620-series scope (written and tested on a 54622D mixed-signal scope:
2 analog + 16 digital channels) over RS-232 or GPIB, from Windows or Linux. GPIB works through an NI GPIB-USB-HS
adapter with an own user-space driver - no NI-488.2 or kernel module needed.

- **Connecting:** `find` tries every USB serial port and the GPIB bus and remembers the hit; `config` shows where the
  settings come from.
- **Measuring:** all scope measurements and the counter, median of several, FFT and math (power, energy), long-term
  monitoring, single-shot capture of rare events, search for the shortest/longest pulse or gap.
- **Data:** analog and digital waveforms to CSV, screenshots to PNG, setups saved and restored (also `.SCP` files from
  the scope's floppy), labels and messages on the screen, pictures and saved traces written into its pixel memories.
- **Analysis offline:** levels, frequency, harmonics and THD, duty, rise time (`analyze.py`); decoders for UART, LIN,
  SPI, I2C and CAN (`decode.py`).
- **Any GPIB instrument:** `gpib488.py` (NI-488.2 style) and `compat/` (linux-gpib's `gpib` / `Gpib` modules) over the
  same driver, so other scripts and pyvisa-py run without NI software.
- **Command index:** `cmds.py` lists all 260 commands with syntax, a short description and how each behaved on real
  hardware.

## Requirements

- Python 3.10+ and `pyserial`.
- GPIB: `pyusb` and libusb (`pip install pyusb libusb-package` on Windows; `python3-usb` on Debian). The adapter needs
  the WinUSB driver on Windows or a udev rule on Linux - see [SKILL.md](skills/agilent-54622d/SKILL.md).
- The scope: RS-232 (57600 Bd, DTR handshake recommended) or the N2757A GPIB module.

## Install

As a Claude Code plugin:

```
/plugin marketplace add klubalo/skill-agilent-54622d
/plugin install agilent-54622d@skill-agilent-54622d
```

Or clone the repository and link `skills/agilent-54622d` into `~/.claude/skills/` (Linux `ln -s`, Windows `mklink /J`).

Then ask Claude, e.g. "measure the frequency on channel 1", or use the script yourself:

```bash
cd skills/agilent-54622d
python scope.py find --save              # find the scope and remember the port
python scope.py '*IDN?'
python scope.py measure CHAN1 -q FREQuency
python scope.py screen shot.png
```

All commands and options: [SKILL.md](skills/agilent-54622d/SKILL.md).

## Manuals

The Agilent / Keysight manuals are not included. Everything works without them; with the Programmer's Reference
converted to Markdown, `cmds.py <command> --doc` also prints its full section - see
[docs/README.md](skills/agilent-54622d/docs/README.md).

## Safety and privacy

The skill only talks to the scope (and, for the test bench, to an ESP32 board). `find` sends `*IDN?` to every USB
serial port; give the port explicitly when other devices are connected. Scope screenshots and data are stored locally;
what Claude opens is sent to the model like any other file it reads.

## Tested with

- A 54622D (firmware A.02.31) with the N2757A GPIB module.
- Windows 11: RS-232 through a USB serial cable, GPIB through an NI GPIB-USB-HS.
- Debian 13 on a Raspberry Pi 4: the same cable and adapter.

Results and timings: [testbench/BENCHMARK.md](skills/agilent-54622d/testbench/BENCHMARK.md). Other 54620/54640-series
models should mostly work; reports are welcome.

## Development

```bash
python skills/agilent-54622d/selftest.py                  # offline, no scope needed
```

Hardware tests (scope + an ESP32 generator wired to its inputs): [testbench/README.md](skills/agilent-54622d/testbench/README.md).

Versions follow [semantic versioning](https://semver.org/); before 1.0 a minor version may change commands or output. A
release: set the number in `plugin.json`, `scope.py` and [CHANGELOG.md](CHANGELOG.md), then tag it `vX.Y.Z`.

## Licence

GPL-3.0-or-later, see [LICENSE](LICENSE). Not affiliated with Anthropic, Agilent, Keysight or National Instruments. The
GPIB-USB-HS protocol knowledge comes from the [linux-gpib](https://linux-gpib.sourceforge.io/) `ni_usb_gpib` driver and
from measurements on the adapter; no code of theirs is included.
