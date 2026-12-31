---
name: agilent-54622d
description: Control and measure with the Agilent 54620/40-series oscilloscope (54622D mixed-signal scope, 2 analog + 16 digital channels) over RS-232 or GPIB from Windows or Linux - connect via COM port, /dev/ttyUSB or an NI GPIB-USB-HS adapter (own pyusb driver, no NI-488.2), SCPI queries, measurements and counter, waveform capture of analog and digital D0-D15 channels to CSV, single-shot capture of rare events, scope-side FFT and math (power/energy from voltage x current), long-term monitoring, signal analysis (frequency, harmonics, THD, duty, rise time, hum, crosstalk), XY mode, protocol triggers (edge, glitch/pulse width, pattern, pattern duration, two-stage sequence, SPI, I2C, LIN, CAN start-of-frame, TV/video PAL/NTSC) and offline decoding of UART/LIN/SPI/I2C/CAN, automatic search of the shortest/longest pulse or gap, screenshots to PNG, channel labels and on-screen messages, saving/restoring the scope setup incl. .SCP setup files from the scope's floppy or IntuiLink. Use whenever the user wants to measure or look at something with the oscilloscope, analyse a probed signal, catch a glitch/reset/bus transaction, decode serial communication, download a waveform or screenshot, send a command to the scope, or when the scope connection does not work ("osciloskop", "scope", "sonda", "změř", "průběh", "waveform", "trigger", "logic analyzer", "Agilent", "54622").
---

# agilent-54622d - oscilloscope over RS-232 or GPIB (Windows + Linux)

Only dependency: **pyserial**; GPIB additionally **pyusb + libusb**
(`pip install pyusb libusb-package`). Analysis and decoders are pure Python
(no numpy). Run the scripts from this skill's folder: `python` on Windows,
`python3` on Linux (written `python` below).

| file | purpose |
|---|---|
| `scope.py` | transport, `Scope` API and CLI (table below) |
| `gpib_usb.py` | user-space driver of the NI GPIB-USB-HS adapter (pyusb); `python gpib_usb.py selftest` checks the adapter alone |
| `gpib488.py` | NI-488.2 style API over it (`ibdev`/`ibwrt`/`ibrd`/`ibwait`/`ibconfig`..., 488.2 routines) - for any GPIB instrument |
| `compat/` | `gpib` + `Gpib` modules with the linux-gpib Python API over `gpib488` - foreign scripts and pyvisa-py run without NI software |
| `analyze.py` | CSV analysis: DC/RMS/Vpp, f0, harmonics + THD, levels, duty, rise/fall, spectrum, `--tone F` |
| `decode.py` | decoders: UART (auto baud), LIN, SPI, I2C, CAN 2.0A/B - analog or digital CSV columns |
| `bmp2png.py` | scope BMP / TIFF (1-bit and 8-bit grey) -> PNG (`screen x.png`, `trace save 0 x.png`, floppy PRINT_nn) |
| `pmem.py` | scope-native pixel-memory images: build the 1024x256 TIFF the scope renders (PackBits rows <= 129 B), split a picture over PMEM0-2 or into chunks (`python scope.py picture show x.png`) |
| `cmds.py` | index of 260 commands (syntax + short description); `cmds.py :TRIG:GLIT:SOUR --doc` prints the command and how it was tested (+ the manual section when the manual is in `docs/`); `cmds.py --coverage` = hardware-test coverage |
| `coverage.json` | per command: `hw` verified on this 54622D / `cfg` settable+readback only / `na` unsupported, with the test and quirks |
| `docs/` | place for the Programmer's Reference as Markdown (not included - `docs/README.md`) |
| `selftest.py` | offline test (mock, synthetic signals, all decoders) -> `all checks passed` |
| `testbench/` | hardware tests with an ESP32 generator - `testbench/README.md` |

## Connecting

Settings are resolved in this order: `--port/--baud/--handshake` ->
`AGILENT_SCOPE_PORT/_BAUD/_HANDSHAKE` -> `~/.config/agilent-54622d.json` ->
defaults 57600 / DTR (no default port).

```bash
python scope.py ports            # serial ports (+ /dev/serial/by-id) and GPIB adapters
python scope.py config           # effective settings
python scope.py find --save      # *IDN? on every USB serial port and the GPIB bus, store the hit
python scope.py find --scan      # try every baud rate on the configured serial port
python scope.py '*IDN?'          # = send '*IDN?'
python scope.py --port gpib:7 '*IDN?'   # GPIB address 7 (also GPIB0::7::INSTR, gpib:7@<adapter SN>)
python scope.py clear            # GPIB device clear (frees a hung link, keeps settings)
```

`find` writes `*IDN?` to **every** USB serial port - if controller consoles
hang on other adapters, give the port explicitly instead.  It waits only 0.5 s
per adapter for CTS/DSR (the scope has them up at once).  On GPIB it only
addresses each address (listener check) and asks `*IDN?` where someone
listens; `--save` prefers a GPIB hit.

### GPIB (NI GPIB-USB-HS) - verified with the scope

Status 2026-12-04: the scope answers at GPIB address 7
(`testbench/gpib_test.py` 17/17); analog and pod MAXimum records
(1.25 M points) come in ~30 s each (~40 kB/s, the scope's pace - about 7x
RS-232 at 57600); `testbench/rig_test.py` 61/61 (84 s) and `scope_test.py`
101/101 (131 s) pass over GPIB.  2026-12-06 on Windows (final code): GPIB
gpib_test 17/17, rig_test 61/61, scope_test 102/102 (incl. the new
PMEM2-after-`*SAV 2` check); RS-232 rig_test 60/61 (`duration > 700us
never` fired once - ESP pattern timing; 3/3 on rerun), scope_test 101/101 +
13/13 of the changed setup/trace tests.  Later 2026-12-06, rig rewired (both
DACs + EXT) and chunk pacing tuned: GPIB rig_test 67/67, scope_test 109/109
(nothing skipped: MULT, phase, XY + Z axis, EXT), selftest 154/154.  Evening
2026-12-06 (docs-gap round: `--armed-cmd`, AVER WORD, PEAK columns,
`--thresholds`, digital threshold test): GPIB rig_test 71/71, scope_test
109/109, `testbench/cli_check.py` 7/7, gpib_test 17/17, selftest 167/167.
Round 3 (same evening, RS-232 57600/DTR: `measure --median`, counter
check, `fft --peak`, power/energy, zoom-window measurements): rig_test
71/71, scope_test 118/118, cli_check 10/10, selftest 185/185.  Then over
GPIB (counter hang test: a level outside the signal does not hang, NORMal
sweep without triggers does; `measure()` now refuses that state): selftest
188/188, gpib_test 17/17, rig_test 71/71, scope_test 119/119, cli_check
10/10.  Re-run over RS-232 (2026-12-07): scope_test 119/119, cli_check
10/10, counter 4/4 without a hang; rig_test 71/71, but two rig checks fail
intermittently in long runs (see testbench/README.md).  Linux round
(2026-12-07, `RESTORE_PACE`, live chunk-route `attempts`) re-verified on
Windows over both links: selftest 192/192; GPIB gpib_test 17/17, cli_check
10/10, scope_test 119/119, rig_test 71/71; RS-232 counter 4/4, cli_check
10/10, scope_test 119/119, rig_test 71/71; `bench.py` part C clean on both.
**2026-12-08 Linux re-verification of the win7 skill on both links, and
`RESTORE_PACE` switched OFF** (36 unpaced restores, 0 errors - see
"Command bursts" below): selftest 195/195; GPIB gpib_test 17/17, cli_check
10/10, scope_test 119/119, rig_test 71/71, `bench.py` all rows OK
(`setup restored: exact`); RS-232 cli_check 10/10, scope_test 119/119,
rig_test 70/71 (the one failure is the intermittent I2C rig check, known
since 2026-12-07), `bench.py` all rows OK.
**The first live round with `RESTORE_PACE` off** (2026-12-08, scope on
RS-232, the win7 round re-run without the pause): selftest 195/195;
cli_check 10/10; scope_test 119/119 (297 s); rig_test 71/71 (the flaky I2C
check passed); `bench.py` A/B/C every row OK, part C
`pixels OK` / `screen OK` on all 8 memory writes, `PMEM0-2 put back: True`,
`setup restored: exact | errors []`, `restore_state()` 0.88 s (1.05 s in the
same round with the pause); 10 back-to-back unpaced restores of the live
snapshot: 0 errors, 0.72 s each.  GPIB is untouched by the change
(`_replay()` skips the pause on it, so the two values behave identically
there) and was not re-tested live this round.
Windows, same code (2026-12-08, RS-232, pause off): selftest 195/195,
counter 4/4, 10 unpaced `*RST` + `restore_state()` 0 errors (0.43 s each),
cli_check 10/10, scope_test 119/119, rig_test 70/71 (`duration > 700us
never` - a stretched rig pattern, see testbench/README.md), `bench.py` all
rows OK, `restore_state()` 458 ms (537 ms with the pause).  GPIB, same code:
`gpib_usb.py selftest` OK (1 skip), gpib_test 17/17, cli_check 10/10,
scope_test 119/119, rig_test 71/71, `bench.py` all rows OK (part C as in
`windows-gpib`).

- Scope side: N2757A GPIB module (rear slot; Utility -> Service -> About
  Oscilloscope shows it), Utility -> I/O -> Controller = **GPIB**, address
  with the Entry knob.  RS-232 is off while GPIB is selected.
- Windows: NI-488.2 is not needed.  Give the adapter the in-box
  WinUSB driver: Device Manager -> Update driver -> Browse my computer -> Let
  me pick -> Universal Serial Bus devices -> WinUsb Device.  `pip install
  pyusb libusb-package` (no admin).
- Linux: pyusb system-wide - Debian/RPi `sudo apt install python3-usb`
  (on a PEP 668 distro a plain `pip install` refuses, and `pip install
  --user pyusb` is invisible to `python3 -I`); libusb-1.0 comes with the
  system.  Access to the USB node (udev rule for `3923:709b`, e.g.
  `MODE="0666"`); a loaded `ni_usb_gpib` kernel module is detached from the
  interface automatically.
- The adapter is system controller at address 0 and asserts REN; closing
  clears REN, so the front panel is local again.  **GPIB LLO does not lock
  the panel** (verified 2026-12-04 with keys pressed: Run/Stop and the knobs
  work under LLO, `:SYSTem:LOCK?` stays 0, although the manual lists RL1) -
  `Scope.lock()` = `:SYSTem:LOCK ON` locks every key and knob (A/B-verified,
  both links; `OFF` or a power cycle releases).  Opening sends Selected
  Device Clear and waits until `*IDN?` is answered (up to 60 s).
  `scope.py clear` / `Scope.device_clear()` repeat the clear - it resets the
  parser and is the GPIB answer to the hangs that need a power cycle on
  RS-232 (verified: it freed a scope stuck in an unanswered
  `:MEAS:COUNter?` in NORMal sweep without triggers in 0.2 s; `Scope.query`
  clears by itself on a GPIB timeout).
- **A big transfer cut off midway** (Ctrl+C, adapter replug) leaves the scope
  producing the rest of the block for its GPIB module to drop: after the
  clear it accepts nothing, not even addressing, for ~25 s after an aborted
  MAXimum record.  Opening waits for that; other commands fail with adapter
  error 14 meanwhile.
- **Adapter error 14 = write timeout**: the scope held NRFD (busy, stuck in
  a query, or still dropping an aborted block) - `scope.py clear`, wait,
  retry.
- **Scope power-cycled during a session** (verified 2026-12-04): while it is
  off every call fails at once with "no devices on the bus"; while it boots
  one call can block ~30 s and end in "adapter did not answer (USB timeout)"
  (the driver stops the request and drains the late reply); then the same
  `Scope` object works again - no reopen, setup kept, no queued errors.
- **GPIB writes to the scope fit one 2048-byte transfer** (measured on
  Linux 2026-12-04, re-measured 2026-12-05 on the live adapter handle: a 2047 B message
  OK in 20 ms, a 2048 B message OK in 21 ms, a 2049 B message STALLS after
  49 s - the adapter gives up with "did not answer (USB timeout)" - and
  `gpib_usb.recover()` brings the adapter back in 0.9 s).  The limit is the
  scope's input buffer, identical on every OS.  Two different things are
  true and both matter:
  - **inside one transfer** the scope does not drain the buffer before EOI:
    a chunk without EOI never completes (even 14 B) and a chunk with EOI
    ends the program message early (`-101 Invalid character` inside the
    block data).  A message therefore cannot be split.
  - **between transfers** the buffer IS drained: three consecutive
    EOI-terminated 2048 B messages all went through (measured 2026-12-05).
    Each transfer is independent.
  Windows (2026-12-06, old skill without the guard): a 4473 B and a
  31861 B `:DISPlay:DATA` block both stalled 49 s ("did not answer (USB
  timeout)"), the scope then ignored the next query ~10 s while it dropped
  the rest; the adapter itself stayed alive (EP0 answered, reopen 0.4 s).
  A 2049 B *text* message did NOT stall there - the scope rejects the
  over-long string while parsing (-151) - so it is binary blocks the scope
  must hold whole that hit the buffer.
  `Scope.write` raises a clear error instead of hanging (any message
  > 2048 B, also text - conservative).  Affected: any block write > ~2 kB.
  Reads are unaffected (the scope paces them itself).  RS-232 has no size
  limit (the DTR handshake paces the scope's input) but a **0xFF rule** of
  its own - see the next bullet.
  `write_trace` restores traces with a TIFF up to **2030 B** over GPIB -
  exactly the maximum: `:DISP:DATA ` is 11 B, the `#4xxxx` block header 6 B
  and the terminating NL 1 B, so 2030 B of TIFF is a 2048 B message
  (measured: a 2030 B TIFF is accepted and reads back byte-identical, a
  2031 B one is 2049 B and is refused).  The short form `:DISP:DATA` is
  deliberate (the long form costs 3 bytes and misses the limit).  A BIGGER
  trace is restored the same way a big picture is drawn - in 2030-B chunks
  that are merged on the scope (`:MERGe`), which encodes the copy itself, so
  the memory ends up holding the whole file at any size (verified
  2026-12-05: a 4645 B PMEM2 backup in 3 chunks / 5.7 s and a 31861 B one in
  25 chunks / 45 s, both read back **pixel-identical**).  `write_trace`
  picks the route by size and needs only a momentarily clean display; over
  RS-232 a trace of any size goes in one message (`Scope._trace_budget()`
  is None there - but see the 0xFF rule below).  **The chunk route borrows
  a second pixel memory** to show each chunk from; it picks one whose trace
  can be written back in one message (put back afterwards - verbatim over
  GPIB, the same pixels over RS-232) or an empty one (left blank), and
  refuses up front when both other memories hold bigger traces
  (`scratch=N` / `trace restore --scratch N` sacrifices one).  Until
  2026-12-06 it silently overwrote PMEM0 (PMEM1 when restoring PMEM0) - a
  GPIB `scope_test` run restoring PMEM2 did that too.  The chunk route
  verifies what it wrote when asked (`write_trace(..., verify=True,
  attempts=3)` re-runs the whole restore instead of failing, since a dropped
  command loses that band - see the input-buffer bullet below).
- **RS-232 corrupts a binary block with 2000 bytes in a row without a
  0xFF.**  The scope inserts a 0x00 into what it receives right after the
  2000th such byte, so a trace is stored one byte longer and corrupt: +107
  "Invalid trace file" when displayed, nothing drawn (measured 2026-12-06,
  A.02.31, 57600 Bd DTR: a stretch of 1999 B is intact, 2000 B corrupt,
  counted from the block data; every 0xFF restarts the count; re-measured
  2026-12-07 on Linux with the same scope: 1995 B intact, 2097 B broken, the
  stored raster 462 B short of 32768 - so the 0x00 is the scope's own doing
  on both OSes, not the Windows FTDI driver's as one early reading guessed).
  Pacing
  (down to 16 B per 20 ms), the fast-LF setting and the block size make no
  difference, CTS never drops, and GPIB is not affected (a 2021 B block
  without 0xFF goes through intact).  Scope-made traces over ~2 kB nearly
  always hit it (a blank row encodes as `81 00`, no 0xFF): a 4473 B and a
  31861 B backup both came back corrupt - the 12-04 skill wrote them that
  way too.  `write_trace` therefore re-encodes such a file first
  (`pmem.rs232_tiff`): 0xFF is the header of a 2-byte PackBits repeat, so a
  few rows get an `FF v` token (a blank row becomes `FF 00 83 00`) - the
  same pixels, a few bytes longer, a 0xFF at least every 1800 B (verified:
  4473 -> 4475 B and 31861 -> 31873 B read back intact and drew
  pixel-exact).  Only rows that cannot carry one - ~14 rows in a row of
  dither like `AA 55 ..`, without a 0xFF byte or two equal neighbours;
  random noise is fine, it holds 0xFF bytes of its own - fall back to the
  chunk route, which works over RS-232 too (verified: a dither trace in 4
  chunks / 6.8 s, a dither picture in 6.4 s, both pixel-exact).
  `SerialTransport.write` refuses any block that would be corrupted
  (`*LRN?` setups are ~1950 B, never affected).  Also on RS-232: the scope
  appends one byte (any value) to every stored trace - it decodes and draws
  the same.
- **Command bursts overflowed the scope's input buffer on RS-232 once
  (Linux, 2026-12-07), not reproducible since** (if real, probably the same
  buffer as the GPIB 2 kB limit - not proven).  Measured 2026-12-07 (Linux,
  the same scope, FW A.02.31; that host's config then said handshake
  `NONE`, so RTS/CTS may have been off): a ~47-command `restore_state()`
  (~1.8 kB) sent
  back to back posted **-113 / -103 in 3 of 8 runs**, 0 of 8 with **10 ms
  after each command** (`Scope.RESTORE_PACE`, a serial-only `time.sleep`).
  **Windows never showed it**: the same A/B there (2026-12-07, `*RST` then
  `restore_state()`, interleaved) gave 0 of 8 without the pause and 0 of 8
  with it, and no Windows RS-232 run of `scope_test`, `cli_check` or
  `bench.py` ever failed on it.
  **Re-measured 2026-12-08 on Linux: it did not come back.**  8 restores
  with handshake `DTR` (`rtscts True` after connect, same as Windows), 8
  with `NONE` (`rtscts False`) and 20 back-to-back restores - **36 unpaced
  bursts, 0 errors**.  So
  `RESTORE_PACE` is **0 (off) by default**: it cost ~0.43 s per RS-232
  restore (+70 %, 0.63 -> 1.07 s) and bought nothing measurable.  If a
  `-113`/`-103` shows up again on a serial host, `Scope.RESTORE_PACE = 0.01`
  brings the pause back (`selftest.py` checks both states).  A
  dropped `-113` command is not harmless where the command carries pixels:
  the chunk route lost a `:MERGe` that way and `testbench/bench.py` part C
  died with **15360 missing pixels** (3 of 6 traced rounds had posted -113).
  Every chunk-route command (`:VIEW`/`:CDISplay`/`:BLANK`/`:MERGe` and the
  display-source toggle) therefore goes through `Scope._replay()` - on
  RS-232 it applies `RESTORE_PACE` after each command (0 by default since
  2026-12-08), on GPIB nothing, where the same burst is safe - and
  `write_trace(..., attempts=N)` re-runs the whole chunk restore (with a
  pixel read-back) instead of failing.  After the fix: **6/6 rounds
  pixel-exact**, error queue empty, no retry, 7.0 s per traced round (the
  pause was on then; the pauses were 4 % of it).  Related but different:
  several `:VIEW`s sent back to back are *drawn* partly (see the PMEM
  section) - there the pixels come later, here the command is lost.
- **Never raise `_MAX_IO` in `gpib_usb.py` (2 kB per adapter request).** The
  GPIB-USB-HS builds a read reply in a 5184-byte buffer: at most 4830 data
  bytes per request come back right; 4831-4860 B lose the status block, and
  bigger reads (6144 B seen) kill the firmware - no reply at all, not even to
  USB control requests (`gpib_usb.py list` shows `serial None`), only a
  replug helps.  The request size alone does not matter, only the data that
  arrives.  2 kB costs no speed (4800 B is not faster - the scope's pace).
  (Re-measured 2026-12-04 on Linux with this driver: none of the read limits
  reproduce - a single read of 4830 B up to 500 kB returned a 179 766 B
  EOI-terminated BMP byte-exact with the status block intact.  The adapter
  loops its 5184-byte buffer and EOI ends the transfer; the Windows figures
  are a Windows-driver artifact.  The 2 kB cap stays - no speed either way,
  and it bounds the worst case on Windows.)
- **The GPIB adapter recovers itself from wedged states (2026-12-05) -
  fully on Linux, partly on Windows.**
  `gpib_usb.NiUsbGpib.recover()` does a USB port reset (`dev.reset()`) plus a
  full re-init; `__init__` retries the claim+init up to 4 times with a port
  reset between attempts (and gives the interface back on any other init
  failure - otherwise WinUSB keeps it claimed and the same process gets
  "Access denied" until it exits).  `GpibTransport._io` calls `recover()`
  on a USB-level error (no adapter code) and retries the operation once -
  **except after a USB timeout**: then the scope held the handshake (stalled
  block write, scope booting after a power cycle) and a retry would wait the
  whole ~49 s again; the next call finds the adapter fresh.  Verified on
  Linux: `recover()` after a real 2049-B write stall returns True and
  `*IDN?` answers again; a healthy adapter also survives the reset.  The one
  state userspace cannot fix without root is the adapter disappearing from
  the bus entirely (`dmesg` `-110` descriptor loop, `lsusb` shows nothing) -
  that needs a replug, but the skill's own operations never trigger it (only
  probes that bypass the 2 kB cap do).
  **Windows (WinUSB): libusb has no port reset** - `dev.reset()` only aborts
  and resets the pipes (libusb 1.0.30 source; WinUSB does not support
  host-initiated port reset/cycle), so `recover()` = pipe reset + re-init:
  harmless (0.56 s on a healthy adapter, verified 2026-12-06) and enough
  after a stalled transfer, but an adapter whose firmware stopped answering
  EP0 (`list` shows `serial None`) still needs a replug.
- Several queries in one message answer in one line joined by `;`
  (`:OPER?;:TER?` -> `+32;+0`), one round trip instead of several -
  `acquire_single` and `capture` use it.  Keep such a compound short: one
  with 29 subsystem queries (`:CHANnel1?;:CHANnel2?;...`) filled the output
  buffer while the rest was still coming, gave no reply and left `-430 Query
  DEADLOCKED`.
- Reading while the scope has nothing to send makes it log `-420 Query
  UNTERMINATED` (after a rejected query); RS-232 has no such error.
- Adapter quirks found while writing the driver (protocol from linux-gpib
  `ni_usb_gpib.c`): the read timeout is a register (the code in the read
  request is ignored), its clock runs ~1.45x slow (T1s = 1.44 s), STOP does
  not cut a pending read, the error code of the last read/write repeats in
  register-write replies, on a timeout the data block holds stale buffer
  bytes, and GTS (go to standby) ends the adapter's own talker state, so a
  write must follow the addressing with ATN still on - details in the
  `gpib_usb.py` comments (all verified on the adapter).

### NI-488.2 style API and foreign scripts (`gpib488.py`, `compat/`)

For other GPIB instruments, or scripts written for NI-488.2 / linux-gpib:

```python
import gpib488 as ni                       # next to scope.py
ud = ni.ibdev(0, 7, 0, ni.T3s, 1, 0)       # board 0 = first adapter, address 7
ni.ibwrt(ud, b"*IDN?\n"); print(ni.ibrd(ud, 200), hex(ni.ibsta), ni.ibcnt)
ni.ibwait(ud, ni.RQS | ni.TIMO); stb = ni.ibrsp(ud)   # SRQ (polls the SRQ line)
ni.FindLstn(0, range(1, 31)); ni.Send(0, 7, b"*RST"); ni.ibclr(ud); ni.ibtrg(ud)
```

- Same names, constants, `ibsta`/`iberr`/`ibcnt` (read them as
  `ni.ibsta`), ERR + `iberr` instead of exceptions; data calls return the
  data (`ibrd` -> bytes, `ibrsp` -> byte, `FindLstn` -> list ...).
- Done: device and board I/O, EOS (REOS/XEOS/BIN), EOT, SRQ and `ibwait`,
  serial poll, GET, DCL/SDC, REN/GTL/LLO, IFC, `ibcmd`/`ibcac`/`ibgts`,
  `ibln`/`iblines`, `ibconfig`/`ibask` (TMO, EOS, PAD, SRE, TIMING = T1,
  READDR, UnAddr ...), all 488.2 routines but parallel poll.  ECAP: parallel
  poll, secondary addresses, non-controller role, shadow handshake.
- Foreign Python scripts: `PYTHONPATH=<skill>/compat` (Windows `set
  PYTHONPATH=<skill>\compat`) makes `import gpib` / `from Gpib import Gpib`
  (linux-gpib binding) use the adapter; pyvisa-py then offers
  `GPIB0::7::INSTR` with `pyvisa.ResourceManager("@py")` (verified with
  pyvisa 1.16.2 / pyvisa-py 0.8.1 on an empty bus; do not install
  gpib-ctypes, pyvisa-py would prefer it).  C programs need NI-488.2 or
  linux-gpib - this is Python only.
- One process at a time owns the adapter (scope.py, gpib488 and pyvisa each
  open it): close one before starting the next.
- `testbench/gpib_test.py [--pyvisa <python>]` = the hardware test once the
  scope is on GPIB (IDN, EOS/XEOS, MAV, SRQ via *OPC, GET, device clear in an
  open binary block, LLO/GTL accepted - not that LLO locks anything, timeout,
  speed, scope.py, pyvisa).

### Link robustness

- The port is opened **without** `rtscts`; `scope.py` waits up to 5 s for the
  scope's CTS+DSR and enables `rtscts` only when CTS came up.  A healthy scope
  has both up within the open call.  With `rtscts` on and CTS low (scope stuck,
  off or still booting, cable dead) every write would block -
  `SerialTimeoutException` after 30 s on Windows, forever in `flush()` on
  Linux - so a dead link now ends in a response timeout instead of a hang.
- `open()` runs in a helper thread (up to max(5 s, 3 x timeout)) and `flush()`
  has a 1 s timeout, so a failing USB-serial chip cannot hang the program.
- Queries are **not** retried: an unanswered query is a wrong header or a dead
  link, and many queries clear what they report (`:TER?`, `*ESR?`,
  `:SYSTem:ERRor?`).

### Linux notes (Raspberry Pi, 2026-11-22)

- On a healthy cable the skill ran on Linux unchanged (`*IDN?`, binary
  blocks, `rig_test.py`).  Every hang seen there came from the failing cable
  below, and its symptoms look like a software problem: `open()` with
  `rtscts` blocking (the `ftdi_sio` flow-control request timing out),
  CTS/DSR/CD low on every adapter, garbage bytes instead of replies,
  `SerialTimeoutException: Write timeout` in the middle of a test.  **Check
  `dmesg` first.**
- **The ASIX UCAB232 cable is flaky.**  It enumerates as an FT232R (stable
  path `/dev/serial/by-id/usb-ASIX_UCAB232_-_RS232_USB_Cable_<serial>-if00-port0`),
  but a bad contact makes `dmesg` fill with `ftdi_set_termios FAILED`,
  `urb failed to set baudrate`, `failed to set flow control: -110`, then
  `device not accepting address ... error -71` and the node disappears.
  Recovery is a **physical replug** - unbind/bind and `authorized=0/1` do not
  bring it back.  A `-110`/`-71` storm in `dmesg` means the cable, not the
  scope or the software.
- **The full test battery passed on Linux (2026-12-07, RPi 4):** `--only
  counter` 4/4, `rig_test.py` 71/71 (257 s), `scope_test.py` **119/119**
  (296 s), `cli_check.py` **10/10** and both `bench.py` runs (GPIB and
  RS-232, `--max`) - numbers in `testbench/BENCHMARK.md`.  Open the RS-232
  port by its **by-id path** (`/dev/serial/by-id/usb-ASIX_...-if00-port0`,
  also `/dev/ttyUSB1`); `Scope.connect()` needs the absolute path.  The only
  remaining Linux gap is the short-reply latency: `latency_timer` is 16 on
  the FTDI (root-owned), so a short answer takes ~16 ms instead of Windows'
  6-15 ms (`fast_lf`) - GPIB has no such gap.  There is no `fast_lf` on Linux.

### Setup save/restore: one field is not exactly restorable

`:MEASure:SOURce?` returns `<source1>,<source2>|NONE`.  `NONE` is a
**return-only** value - setting it gives `-241 Hardware missing` - so a setup
saved while the front panel had a single-source measurement (source2=NONE)
cannot be replayed exactly: the scope keeps a real channel in source2 and the
one-source replay can post `-221 Settings conflict`.  `state()` records the
reply verbatim and `restore_state` drops the `,NONE` (and empty header values)
before replaying; `testbench/scope_test.py` treats that one field as the only
accepted deviation.

The binary route has the same blind spot: `:SYSTem:SETup <*LRN? block>`
posts `-222 Data out of range` and leaves source2 at `NONE`, even for a
block learned a moment before (2026-12-07, RS-232, measurement sources
CHAN1,CHAN2; which field gives the -222 is not identified).  Set
`:MEASure:SOURce` again after such a restore when source2 matters;
`state()` / `restore_state()` restores it.

### Link settings (verified 2026-11-21, 54622D FW A.02.31)

| scope (Utility -> I/O -> Controller RS-232) | PC side | status |
|---|---|---|
| **57600 + DTR** (recommended) | `rtscts` | everything incl. binary data |
| 9600 + XON | `xonxoff` | text only - binary blocks get corrupted |
| >9600 + XON | - | not possible, the scope does XON only at 9600 |

8N1 fixed; commands end with CRLF, replies with LF. **Never use XON for
binary data**: the driver treats 0x11/0x13 inside the data as flow control
and drops them (`*LRN?` arrived 1938 of 1950 bytes). Under XON `scope.py`
reads waveforms as ASCii and refuses binary queries.

## What the scope can do over RS-232 (all verified on this unit)

| area | how | notes |
|---|---|---|
| measurements | `measure CHAN1 -q VRMS -q DUTY` / `--thresholds PERC,80,50,20` (or `ABS,2.5,1.65,0.8`, `STANdard`) / `--median 5` | `:MEAS:FREQ?` is resolution-limited -> `-q COUNter`; **VAVerage/VRMS of a periodic signal: `--median 5`** (one reading is sometimes wrong; a stopped scope takes a `:SINGle` per round); what is measured where: "Measuring right" below |
| two-channel | `measure CHAN1,CHAN2 -q PHASe -q DELay` | `Scope.define_delay("+1","-1", "CHANnel2,CHANnel2")` -> DELay? = positive pulse width |
| edge timing | `send ':MEAS:TEDG? +1,DIG14' ':MEAS:TVAL? 2.5,+1,CHAN2' ':MEAS:VTIM? 0,CHAN2'` | time from trigger |
| digital measurements | `measure DIGital10 -q COUNter -q FREQuency -q DUTYcycle -q PWIDth` | timing measurements work on D0-D15 |
| exact frequency | `measure CHAN2 -q COUNter` | counts crossings of the channel's trigger level: a level outside the signal reads n/a at once and `measure` says why; it warns when COUNter and FREQuency disagree - glitches or crosstalk counted, `send ':TRIG:HFR 1'` (verified: 138 Hz sine read 666-817 Hz next to a 1.2 kHz square, 138.13 Hz with HFR) |
| analog waveform | `capture CHAN1 CHAN2 --out x` | 1000/2000 points (display record) or `--points MAXimum` |
| digital D0-D15 | `capture POD1 POD2 --enable-digital --out x` -> columns D0..D15 | threshold `send ':POD1:THR 1.65'` (TTL/CMOS/ECL/±8 V) |
| logic probe | `activity` | which Dn toggle + current levels, no capture |
| single event | `capture CHAN1 --single --wait 60 --out x` / `--armed-cmd "python reboot_cu.py ..."` | set the trigger first, sweep NORMal; `--armed-cmd` starts the stimulus only once the scope is armed (recipe "Catch a rare event") |
| scope FFT | `fft CHAN1 --span 1000 --center 500 [--window FLATtop]` / `--peak` | dBV rms; resolution = 0.097656/(s/div) (Service Guide; 2048 points over 1.024 x the screen width). The list comes from the 8-bit trace (levels 0.2-0.9 dB low). `--peak` = strongest peak: frequency refined between the trace points, level from the scope's own Maximum (`:MEAS:VMAX? FUNC`) - DAC sines on and between FFT bins, both windows: within 2.5 Hz (10 Hz grid) and 0.1 dB of the time-domain rms |
| math | `send ':FUNC:OPER SUBT\|MULTiply\|INTegrate\|DIFF' ':FUNC:DISP 1' ':FUNC:RANG 16' ':FUNC:OFFS 0'` -> `capture FUNC --single` | data clipped to the function's vertical window; DIFF needs a big range (V/s, e.g. 4e7); INT/DIFF/FFT of 1*2: `:FUNC:SOURce MULT`; power and energy: recipe below |
| triggers | `trigger edge/glitch/pattern/duration/sequence/spi/i2c/lin/can ...` (below) | all verified with the ESP32 rig, TV with generated PAL/NTSC sync; USB not in this firmware |
| pulse-width search | `pulse-width D10` / `--longest` / `--polarity NEG` (gaps) `[--max 0.1 --wait 0.5]` | bisects the glitch-trigger limit (log scale, 5 % bracket, ~5 s): rig pulses 25 ns -> 24.0-24.9 ns, 1 us -> 0.99-1.04 us, 2 us gap -> 1.96-2.04 us. `--wait` must exceed the repetition period; restores trigger and run state |
| holdoff | `send ':TRIG:HOLD 600e-6'` | verified: with holdoff > burst length the scope always triggers on the first pulse of a burst |
| trigger filters | `:TRIG:EDGE:COUP AC\|DC\|LFR`, `:TRIG:EDGE:REJ OFF\|LFR\|HFR`, `:TRIG:HFR`, `:TRIG:NREJ` | HF reject = 50 kHz low-pass, LF reject = 50 kHz high-pass (verified with DAC sines 140 Hz / 20 kHz / 300 kHz: HFR fires 1/1/0, LFR 0/0/1). Under AC and LF reject the level counts from the signal mean. `COUP LFR` = `REJ LFR` (a later `REJ OFF` switches it off). On a noisy/stepped signal a plain edge trigger may fire on the wrong slope: HFR fixes it reliably; NREJ (hysteresis, moves the trigger point 10-40 mV) only while the noise stays below its hysteresis |
| acquisition | `send ':ACQ:TYPE AVER' ':ACQ:COUN 64'` / `PEAK` / `NORM`, `:ACQ:MODE RTIM/ETIM` | AVER 64 cuts sample-to-sample noise ~2 mV -> < 0.1 mV rms on a DC level. **Averaged data has 12 bits**: `capture` reads it as WORD by itself (BYTE would cut it to 8 bits; measured step 0.49 mV = 1/16 LSB at 0.25 V/div); with COUNt > 1 the record is at most 2000 points even for MAXimum; COUNt 1 = high-res: 12 bits and the full memory (1 M points measured). **PEAK** data are (min, max) pairs over the correct time span; `capture` writes `<src>_min`/`<src>_max` columns (`peak_envelope()` in Python), MAXimum works (2 M points); do not feed PEAK CSVs to `analyze.py`/`decode.py`. RTIM = real 100 MSa/s (interpolated at 5 ns/div), ETIM fills fast timebases from repeated acquisitions. Memory and sample rate: table in "Measuring right"; a stopped scope reports its last record |
| timebase modes | `:TIM:MODE MAIN\|WIND\|XY\|ROLL` | Waveform queries answer in every mode (the Programmer's Guide says MAIN only - not on A.02.31): WIND returns the zoom window's data, XY the main record. ROLL needs >= 500 ms/div; read data only after one full screen. XY: X = CH1, Y = CH2 (each with its own V/div and offset), trigger mode becomes NONE, the timebase is off (`:TIM:SCAL` in XY -> -222, reads 100 us); the display shows only the last ~20-60 ms (persistence is MIN or INF only), so a figure must be redrawn within that time to appear whole; check it with `screen --area GRATicule` (1-bit 1024x256, traces only) - divisions are not square, a circle shows as an ellipse |
| channel setup | `:CHANn:BWL 1`, `:INV 1`, `:UNIT AMPeres`, `:PROB` | BWL: rise 15 -> 25 ns; PROBe is locked by a sensed AutoProbe (-222) |
| zoom window | `send ':TIM:MODE WIND' ':TIM:WIND:SCAL 1e-6' ':TIM:WIND:POS 1e-3'` | at most 1/2 of the main timebase; measurements in it: "Measuring right"; for reading part of a stopped record see the recipe "Read a slice of a stopped record" |
| cursors | `send ':MARK:MODE MAN' ':MARK:X1P 0' ':MARK:X2P 1e-3' ':MARK:XDEL?'` | setting X1P/X2P switches to MANual itself; X positions snap to display pixels (4 us at 200 us/div); in XY mode X/Y cursors read CH1/CH2 volts |
| monitoring | `monitor CHAN2 -q COUNter -q VPP --interval 1 --count 600 --csv log.csv` | min/max/mean/sd |
| setup save/restore | `state save x.json` / `state restore x.json` / `state show` | text, works under XON; also status registers, panel lock, hardcopy and measurement definitions; binary `save-setup`/`restore-setup` (DTR) or `:SYSTem:SETup?` |
| .SCP setup files | `save-setup x.scp [--comment ..]` / `restore-setup SCOPE1.SCP` | the format the scope writes to floppy (Save/Recall -> SCOPEn.SCP) and IntuiLink uses: `<offset>\|scp\|1\|model\|mfr\|serial\|fw\|comment\|file comment\|\|\|\|<len>\|#8<*LRN? data>`. The user's floppy SCOPE1/2.SCP loaded via RS-232 without errors; `scp_wrap` re-creates them byte-identically. Restore refuses non-546xx files. The other way works too: `save-setup x.scp` copied to the floppy as SCOPE1.SCP was recalled on the scope (Save/Recall -> Recall: Setup, From: SCOPE1) with every setting intact; any 8.3 name works (PCTEST.SCP was listed and recalled too). `.TRC` (floppy trace) = plain 1-bit TIFF 1024x256 -> `trace restore n x.TRC` (verified pixel-identical) |
| setup memories | `send '*SAV 1'` / `'*RCL 1'` (0-2) | **`*SAV` overwrites the user's memory - back it up first (`*RCL n` + `save-setup`) and ask.** **`*SAV n` also overwrites trace memory PMEMn** with the current display (INTERN_n holds both; measured 2026-12-06: PMEM2 4418 B -> 24669 B) - back that up too (`trace save n`) |
| trace memories | `trace save 0 x.png\|x.tif`, `trace restore 2 x.tif`, `trace merge 2`, `trace view 2` | PMEM0-2 = INTERN_0-2; empty memory -> no reply + -250; the scope stores a written TIFF **verbatim** (reads back byte-identical over GPIB; RS-232 appends one byte) and does not validate it at write time - a broken strip is accepted and only fails at render time with +107 "Invalid trace file". `:VIEW PMEMoryN` turns the memory ON; `:BLANK PMEMoryN` is **invalid on this scope** (-224) - use `:CDISplay`. `:MERGe PMEMoryN` copies the *display* into the memory (the scope encodes it itself, so the memory can hold more than one transfer), and that is also how a trace too big for one transfer comes back: over GPIB `trace restore n x.tif` splits it into 2030-B chunks, merges them on the scope (borrowing another memory as scratch and putting it back; `--scratch N`) and reads back pixel-identical (4645 B in 3 chunks / 5.7 s; 31861 B in 25 chunks / 45 s on Linux, 31.6 s on Windows); over RS-232 it goes in one message, re-encoded with the 0xFF bytes RS-232 needs (see the RS-232 gotcha; 31861 B in 5.6 s) |
| screenshot | `screen shot.png` / `--format TIFF\|BMP` or `send ':PRINt? BMP'` | 512x349 8-bit grey: PackBits TIFF (22-57 kB by content) or the 180 kB BMP, same pixels.  `*.png` takes the faster one: TIFF on RS-232 (7-14 s; BMP 38 s), BMP on GPIB (2.0 s; TIFF 3.1 s - the scope packs TIFF at ~8 kB/s).  `--area GRATicule x.png` = trace area only (1-bit TIFF, 2 s, 0.3 s over GPIB) |
| floppy | `:HARDcopy:DESTination FLOPpy`, `:HARDcopy:FORMat BMP\|TIFF\|CSV`, `:PRINt` | files PRINT_nn.*, ~45-60 s each - one at a time; CSV needs GRAYscale 0; a failed disk print queues **no** error - check `*ESR?` bit 4 |
| macros | `*DMC "NAME",#<block>`, `*GMC?`, `*LMC?`, `*EMC 0/1`, `*PMC` | verified; `*PMC` deletes ALL macros |
| status registers | `*ESR? *STB? *ESE *SRE :OPER? :OPEE :TER? :AER?` | no SRQ over RS-232 - poll; `:AER?` is a latched "armed" event (reliable; `:OPER?` bit 5 lasts ~0.1 s) - but a running scope re-arms itself all the time, so `:STOP` before clearing it. Quirk: `:TER?` read at the arming instant sometimes says +1 although nothing triggered (alone or in a compound; the next read is 0) - it cannot tell "triggered on arming". The on-screen advisory text cannot be read: `:SYSTem:DSP?` is -113 on A.02.31 (the Programmer's Guide lists it); out-of-range commands set only ESB (`*STB?` MSG bit 2 stayed 0) |
| trigger out | rear-panel Trig Out BNC | goes high on every acquisition's trigger - **auto-triggers in AUTO sweep too** (use NORMal to mark real events only); rising edge 68 ns after the trigger point (manual: ~55 ns), 6 ns rise, 0.09 V / 5.1 V open circuit (10:1 probe; the overshoot to 6 V is the probe's ground lead).  It stays high through the whole post-trigger record and is low through the whole pre-trigger part (100 ns-1 ms/div): **only the rising edge is usable** - the falling edge comes between acquisitions, where this scope cannot see it, so the width is unknown and depends on the timebase (measured 2026-12-06).  Push-pull, 50 Ohm source per the manual (~2.5 V into 50 Ohm, not measured - the inputs are 1 MOhm only).  An ESP32 / 3.3 V input only through a divider (1k/2k: ~3.4 V) |
| labels / message | `label CHAN1 VBUS` (max 6 chars), `message "text"`, `message` (clears) | handy before a screenshot for Jira |
| clock | `clock` / `clock --sync` | ask before changing the scope clock |
| info | `send '*OPT?' ':SER?' ':CAL:DATE?'` | `*OPT? 0,0` = no GPIB/CAN module |

Full benchmark (transfers, operations, pixel-memory writes; 12-04 vs 12-06,
RS-232 vs GPIB, Windows vs Linux - Linux complete 2026-12-07, both links):
`testbench/bench.py`, results in `testbench/BENCHMARK.md`.

Speeds measured 2026-12-04 (same scope, same workload; RS-232 = FTDI cable
at 57600/DTR on Windows):

| Operation | RS-232 | GPIB |
|---|---|---|
| open (`Scope.connect`) | 13 ms | 0.21 s (USB init, device clear, `*IDN?`) |
| short query (`:TIM:SCAL?`, `errors()`) | 6 ms | 3-4 ms |
| `*IDN?` (46 B) / `:MEAS:VPP?` | 13 / 15 ms | 3 / 12 ms |
| `acquire_single` (200 us/div) | 68 ms | 85 ms |
| `state()` / `restore_state()` | 0.64 / 0.45 s | 0.55 / 0.36 s |
| `capture` 1000 pts | 0.28 s | 41 ms |
| 2000 pts WORD / `*LRN?` | 0.86 / 0.42 s | 34 / 22 ms |
| screenshot (`*.png` default) | TIFF 7.7 s (BMP 38 s) | BMP 2.0 s (TIFF 3.1 s) |
| GPIB round trip (`*ESR?` / `:SYST:ERR?` / `*IDN?` / `*OPC?`) | - | 2.6 / 3.2 / 3.1 / 3.4 ms |
| GPIB bulk read: waveform 2000 B / graticule TIFF / screen BMP / screen TIFF | - | 32 ms (46 kB/s) / 220 ms (3.9 kB/s) / 2.0 s (87 kB/s) / 3.1 s (6.6 kB/s) |
| GPIB write: ASCII / binary TIFF / `*LRN?` block | - | ~100 kB/s (2019 B in 19.6 ms) / 89-97 kB/s (1206-2000 B) / 1950 B in 68 ms |
| trace restore (`write_picture`) | - | 14 ms write, 0.36 s until the picture is drawn (2.6 s for a 2-band picture: 0.4 s pacing per `:VIEW` + oracle check) |
| trace restore > 2030 B (chunks + `:MERGe`) | only rows without 0xFF carriers (5766 B dither: 4 chunks / 6.8 s on Windows, 7.0-7.3 s on Linux, both with the burst pacing) | ~1.8 kB/s, ~0.7 s per chunk (4473 B: 3 chunks / 2.4 s; 31861 B: 25 chunks / 17.9 s) |
| picture: 4196 B sine / 19334 B sparse / 33198 B noise / 5766 B dither | 2.5 s / 8.2 s / 13.5 s / 6.4 s (one message each, dither in chunks) | 1.8 s (3 memories) / 11.5 s / 19.2 s / 3.8 s (chunks + `:MERGe`) - all pixel-exact incl. the oracle check |
| analog MAXimum 1.25 M pts (2 ch) / 2.5 M (1 ch) - the count depends on timebase, sources and Single (memory table in "Measuring right") | ~3.5 min/ch / >7 min | ~30 s / 63 s (~40 kB/s) |
| slice of a stopped record (`:TIM:SCAL 10e-6` after `--single`, then MAXimum) | - | 20 k pts at 5 ns in 0.56 s |
| digital pod MAXimum, `--single`, analog off: 50 us/div / 1 ms/div | 20 s (100 k pts / 5 ns - measured running) | 4.5 s (200 k pts / 2.5 ns) / 88 s (4 M pts) - one or both pods the same |
| `*TST?` | ~60 s (the scope's own time) | same |

RS-232 blocks run at 4.6-4.8 kB/s = the line (57600 Bd = 5.76 kB/s), so
only fewer bytes help (measured on Linux 2026-12-07: 4.9-5.7 kB/s writes,
4.3-4.8 kB/s reads - the same baud-bound ceiling, and `MAXimum` 522.6 s
against Windows' 523.0 s, so the OS is not the limit).  Its short replies
used to wait 16 ms in the FTDI
chip (latency timer); `SerialTransport` sets the LF event character on
Windows (`fast_lf`), which halves them.  Linux has no `fast_lf` and
`latency_timer` is 16 (root-owned), so a short answer stays ~16 ms there -
the only Linux gap in the benchmark, and it does not touch bulk transfers.
(`setserial /dev/ttyUSBx low_latency` should do the same; not verified.)
GPIB blocks come at the scope's pace - 90-120 kB/s when it has
them ready (BMP, `*LRN?`, WORD), ~40 kB/s for the acquisition memory,
~8 kB/s for TIFF - the adapter waits 95-99 % of the time; a query costs
9 USB requests.  `state()` is ~29 subsystem queries at ~12 ms of the
scope's own time each, so it is similar on both links.

## Measuring right (memory, measurement rules, accuracy)

**Memory depth and sample rate** (measured 2026-12-06: preamble points and
x increment of a `--points MAXimum` read):

| timebase | sources shown | running | after `--single` |
|---|---|---|---|
| 1 ms/div | CHAN1 + CHAN2 | 1 M @ 10 ns | 2 M @ 5 ns |
| 1 ms/div | one channel | 2 M @ 5 ns | 2 M @ 5 ns |
| 1 ms/div | POD1 | 4 M @ 2.5 ns | 4 M @ 2.5 ns |
| 1 ms/div | POD1 + POD2 | 2 M @ 5 ns | 4 M @ 2.5 ns |
| 1 ms/div | channel + pod | 2 M @ 5 ns | 2 M @ 5 ns |
| 200 ms/div | CHAN1 + CHAN2 | 630 k @ 2 us | 2 M @ 1 us |
| 200 ms/div | one channel | 1.23 M @ 1 us | 4 M @ 0.5 us |
| 200 ms/div | POD1 | 1.23 M @ 1 us | 4 M @ 0.5 us |
| 200 ms/div | channel + pod | 1.19 M @ 1 us | 4 M @ 0.5 us |

- **Before `--points MAXimum` always stop with `--single`** (about 3x the
  points of a running scope at slow timebases) and show only the sources you
  need (analog off for a pod-only capture, one pod instead of two).  Check
  the points and x increment in the preamble rather than assuming them.
- A mixed channel + pod MAXimum capture has the same points, x increment and
  x origin for both kinds (verified), so the single `time_s` column is right.
- AVER with COUNt > 1 caps any record at 2000 points (above).

**Measurement rules** (Programmer's Reference / User's Guide; the verified
ones are marked):

- Default thresholds are 10/50/90 % between Top and Base (one User's Guide
  page says "10/50/100 %" - a typo).  Rise/fall run from the lower to the upper
  threshold; FREQ, PERiod and widths use the middle one and need both a lower
  and an upper crossing, so a runt is not counted.  `measure --thresholds
  PERC,80,50,20` (or `ABS,u,m,l` in volts, `STANdard`; API
  `define_thresholds`) sets them; u > m > l is checked (verified).  The
  setting stays on the scope - `state save/restore` keeps it.
- Time measurements use the edge, pulse or cycle on screen **closest to the
  trigger reference** (`:TIM:REF`).  VAVerage and VRMS run over whole periods
  on screen, otherwise over the whole screen.  **VRMS is RMS(dc) - the DC
  part is included** (AC RMS: `analyze.py`, or sqrt(VRMS^2 - VAV^2)).  Top and
  Base come from the histogram.
- In zoom mode (`:TIM:MODE WIND`) VMAX, VMIN, VPP and X at Max come from
  the window (verified: 200 us window on a sine peak -> VMIN 1.49 V, main
  record 0.235 V); VAVerage, VRMS and FREQuency without a full period in
  the window fall back to the main record (same values as in MAIN).
- A clipped waveform (beyond the 8 divisions) gives an invalid or wrong
  result - keep it on screen, ideally over 5-8 divisions.
- Rise/fall: the fastest timebase that still shows the whole edge.
- Digital channels: only COUNter, FREQuency, PERiod, DUTYcycle and +/-WIDth
  (no voltage, rise/fall, delay, phase, X at max/min).
- `:MEAS:COUN?` counts crossings of the channel's **own trigger level**
  (`:TRIG:EDGE:LEV? CHANnel2`; set it without changing the trigger source:
  `:TRIG:EDGE:LEV 0.86,CHANnel2`; Dn: the pod threshold) at the trigger
  slope; gate = 100 ms or 2x the screen width, whichever is longer, up to
  1 s; up to 125 MHz, lowest 1/(2 x gate); one counter at a time (answered
  in 0.25 s at 200 us/div).  **It counts every crossing** - glitches, crosstalk and DAC
  steps too (verified: the rig's 138 Hz sine read 666-817 Hz while a 1.2 kHz
  square ran on the neighbouring pin, at 1.1-4.4 kHz 1-4 % high from the DAC
  steps; `:TRIG:HFR 1` gave 138.13 Hz and exact values, `:TRIG:NREJ 1` fixed
  only the DAC steps).  A level outside the signal is answered 9.9E37
  (n/a) at once - no hang, running or stopped, AUTO or triggering on that
  channel (verified over GPIB 2026-12-06; an unanswered COUNter is the
  NORMal-without-triggers case below).  `measure -q COUNter` then says why
  (the level vs VMIN..VMAX on screen) and warns when COUNter differs from
  FREQuency by more than 2 % plus FREQ's screen-grid resolution.  Python:
  `measure()` returns None and `s.note` says why; `counter_check(src)`.
- **A single VAVerage/VRMS of a periodic signal can be wrong - take the
  median of several records: `measure --median 5`** / `measure_median()`
  (verified 2026-12-06 on the rig's 138 Hz DAC
  sine, 0.86 V mean): 1-13 % of the records gave 0.48 V (VRMS 0.54 instead
  of 1.03 V) - at 2 and 10 ms/div, running or stopped, AUTO or NORMal,
  trigger on the sine or on another signal, DC or AC coupling.  The record's
  data were right (own whole-period mean 0.859 V) and re-asking the same
  stopped record repeated the wrong value, so it is the scope's choice of
  interval.  Read 5-7 fresh records and take the median, or compute from
  `capture` data (`analyze.py`).
- `9.9E+37` (`None` in `scope.py`) = no valid result.

**Accuracy** (Service Guide; warranted after 30 min warm-up within +-10 C of
the last user calibration - `:CAL:DATE?`):

| quantity | specification | rule of thumb |
|---|---|---|
| DC gain | +-2 % of full scale (8 div) | 1 V/div -> +-160 mV on any reading: use a small V/div with offset (0.1 V/div: +-16 mV) |
| DC offset | +-0.1 div +-1 mV +-0.5 % of offset (< 200 mV/div; 1.5 % at >= 200 mV/div) | 0.1 V/div, offset 1.65 V -> +-19 mV more |
| difference of two cursors | +-(gain + 0.4 % full scale) | offset error cancels |
| noise | 2 % full scale or 1 mV p-p | AVER / high-res below it |
| vertical resolution | 8 bits; 12 bits averaged or high-res (WORD) | |
| bandwidth | 100 MHz (-3 dB), rise ~3.5 ns; single shot 50 MHz; BWL ~20 MHz | |
| time interval | +-(0.01 % of reading + 0.1 % of screen width + 40 ps) | let the interval fill the screen: 10 us at 5 us/div -> +-51 ns |
| digital edges | same + 1 sample (2.5 / 5 ns); channel-to-channel skew 2 ns typ., 3 ns max | |
| digital threshold | +-(100 mV + 3 % of the setting); swing >= 500 mVpp; probe 100 kOhm / 8 pF | **measured on this unit** (`rig_test.py` threshold: D1 and CH1 on the same DAC pad): switches +38..+57 mV above the set threshold over 0.5-3.0 V, hysteresis below one DAC step (13 mV), no chatter |
| trigger sensitivity | 0.35 div or 2.5 mV, whichever is greater | |

**Autoscale** (`:AUToscale`, `Scope.autoscale()`) keeps only channels with a
repetitive signal (>= 50 Hz, duty > 0.5 %, >= 10 mVpp) - DC rails and
one-shot lines are switched off - sets delay 0, time/div and thresholds, and
turns off cursors, measurements, trace memories and the zoom window.  There
is no remote undo: `state save` first.  For probing point to point
`:TRIG:SWEep AUTLevel` (accepted on this unit; analog/EXT edge trigger only)
tries a normal trigger, else sets the level to 50 % of a signal >= 10 % of
full scale, else free-runs.

**Digital probes:** connect the ground lead of every pod in use (D7-D0,
D15-D8) to the circuit; in a noisy setup also every third probe's own ground,
for edges < 3 ns each probe's ground.  Digital channels are reconstructed, so
ground bounce shows as random glitches or inconsistent data, never as
ringing - check a suspicious line with an analog probe.

## Triggers (`scope.py trigger ...` / `Scope.trigger_*`)

Sources: `D0..D15`, `CHAN1/2` (or `1/2`), `EXT`, `LINE`. Add `--sweep NORMal`
for real triggering (AUTO free-runs). All semantics below were measured with
the ESP32 test rig.

- Serial, pattern and duration triggers work on CH1/CH2 too (verified UART,
  LIN, SPI clock/MOSI, I2C, pattern bits). Their threshold is the channel's
  own trigger level: `send ':TRIG:EDGE:LEV 1.65,CHAN1' ':TRIG:EDGE:LEV 1.65,CHAN2'`
  sets it without changing the active source. `decode.py` thresholds analog
  CSV columns itself; in Python use `decode.to_logic(v, 1.65)` first.
- **EXT has no AutoProbe**: with a 10:1 probe set `send ':EXT:PROB 10'`,
  otherwise every level above 1/10 of the signal looks unreachable (no
  trigger, no error). Level range +-2 V x probe factor: a level beyond it
  reads back unchanged but is clamped (at 1:1 "4 V" fires on a 3.3 V
  square). Edge, HF reject and AC coupling verified on EXT.
- **XY mode: EXT = Z axis** - above 1.4 V *at the connector* the trace is
  blanked (verified: whole trace, and half a circle in step with the
  figure). A 10:1 probe divides 3.3 V logic below the threshold.

| trigger | example | verified behaviour |
|---|---|---|
| edge | `trigger edge D4 --slope NEG` | digital sources use the pod threshold |
| glitch | `trigger glitch D10 --less 40n` / `--greater 1u` / both = range | fires at the **end** of the qualifying pulse; 25 ns pulses caught, 15 ns limit rejects them |
| pattern | `trigger pattern D2=0 D3=1 D4=0 D5=1 [--edge-source D11]` | fires when the pattern is entered; bits 0-15 = D0-D15, 16/17 = CHAN1/2 |
| SPI | `trigger spi --clk D11 --mosi D13 --cs D14 --bytes 0x12 0x34` (or no `--cs` + `--clock-timeout 20u`) | matches only the **first** 4-32 bits after CS asserts (or after a clock-idle timeout - verified too); the scope wants the first bit as the pattern **LSB** - the helper bit-reverses MSB-first bytes for you (0x12 -> 0x48). Later bytes never match. |
| I2C | `trigger i2c --scl D2 --sda D3 --type WRITE --addr 0x50 --data 0x12` | types START/STOP/NACK/RESTART/WRITE/READ/WRITE10/EEPROM, all verified; `--data` = **first** data byte only; WRITE/READ need the address ACKed; WRITE10 = 10-bit address; EEPROM (API `qualifier=EQUal/NOTequal/LESSthan/GREaterthan`) compares **every** byte read from a 1010xxx device; omit addr/data = don't care |
| LIN | `trigger lin D4 --baud 19200` | sync break only; 2400/9600/19200 Bd; TX/RX/LIN dominant-low |
| duration | `trigger duration D2=0 D3=1 --less 100u` / `--greater 300u` / both (`--outside`) / `--timeout-after 300u` | pattern held for a time; less/greater/range fire when the pattern **ends**, timeout fires **while** it is still present (301 us after start for 300u). Recipe - UART frame start: `trigger duration D4=1 --greater 200u` = first start bit after >= 200 us idle |
| sequence | `trigger sequence --find D14=0 --trigger-edge D11:POS --count 5 [--reset-timer 200u \| --reset D13=1 \| --reset-find-exit]`; `--find-edge D14:NEG`, `--trigger D13=1` | FIND (pattern entered/exited or edge) -> TRIGGER on the n-th edge or a pattern; RESET back to FIND by pattern or timer. Verified: fires exactly on the 5th SCK edge after CS; timer 50 us (< CS-to-clock delay) blocks it, 200 us does not. The edge count restarts with every new FIND (it does not carry into the next frame). Resources: find = PATT1/EDGE1, trigger = PATT2/EDGE2 |
| TV | `send ':TRIG:MODE TV' ':TRIG:TV:SOUR CHAN1' ':TRIG:TV:STAN PAL' ':TRIG:TV:POL NEG' ':TRIG:TV:MODE LINEField1' ':TRIG:TV:LINE 10'` | composite video on an analog channel. Verified with interlaced PAL and NTSC sync from the rig: FIELD1/FIELD2 trigger at the end of the first broad pulse of the right field; LINEField1/2 line N fires exactly N - first_line lines after the field's vertical sync (PAL field 2 = lines 314-625, NTSC line 1 = first pre-equalising pulse); ALLLines fires on every sync pulse (also equalising/broad ones); LINEAlt alternates fields. `MODE LINE` reads back as ALLLines |
| CAN | `trigger can D10 --bitrate 125000` | **start of frame only** - ID/DATA/ERRor need the N2758A module (-220); decode the ID offline |

## Pictures on the screen (PMEM0-2)

The scope can hold a bitmap in each of its three pixel memories (PMEM0-2 =
INTERN_0-2) and draw it in the trace area.  This is the way to put a picture
on the screen, and - with the band split and `:MERGe` - the way around the
2048-byte GPIB write limit.

**The native format** (measured on FW A.02.31, 2026-12-05): the scope draws a
stored bitmap ONLY when the file is exactly its own format, everything else
fails at render time with **+107 "Invalid trace file"**:

- 1024 x 256 pixels, 1 bit per pixel (MSB first, 128 B per row)
- TIFF, big-endian (`MM\0*`), IFD at offset 8, 12 tags
- compression 32773 (PackBits), photometric **0** (WhiteIsZero: sample 0 =
  WHITE, sample 1 = BLACK), resolution 79/1 in XRes and YRes
- the strip holds one PackBits stream per row (the scope also writes
  continuous strips and decodes both - always decode the strip as ONE stream)
- **every encoded row must be at most 129 B** - the scope's row decoder
  refuses a longer one and the memory then draws nothing (+107, screen
  blank).  129 B is drawn, 130 B is refused; several literal runs in one row
  are fine (an 8 B row with two literals works), so it is the SIZE of the row
  that matters, not its shape.  The scope's own files never exceed 129 B per
  row either.

`pmem.py` builds such a file (`pmem.native_tiff`), decodes one
(`pmem.decode_native`) and makes frames (`pmem.frame_from_fn`,
`pmem.frame_from_image`).  `bmp2png.py`'s PNG output of a scope TIFF is
**inverted** (it maps a set bit to white) - it is a diagnostic, not the
picture.

**The scope stores what you write verbatim** (reads back byte-identical over
GPIB; RS-232 appends one byte, and mind its 0xFF rule - see the RS-232
gotcha above) and does not validate it at write time: a corrupted PackBits strip and a
corrupted zlib stream were both accepted with `+0,"No error"`.  The file is
only checked when it is displayed - a 130 B row is stored and refused later.

**The encoder has to be optimal.**  A 128 B row always fits (as one literal
run it costs 129 B), but a naive run-based encoder can be one byte over - a
scattered row came out as `L22 R2 L104` = 130 B and the scope refused the
whole file.  `pmem.packbits_row` therefore computes the *shortest* encoding
with a small dynamic program (repeats where they pay, literals elsewhere);
it never emits a repeat of one byte (token 256 is not representable) and
never exceeds 129 B.

**The band split - the way around the 2048-byte limit.**  PMEM0, PMEM1 and
PMEM2 are three independent 1024x256 layers that the scope ORs together on
the screen: **white is transparent** (an all-white memory does not erase
another memory's ink) and **the memories union** (their ink adds up).  So a
picture that does not fit one transfer is split *by rows* over the three
memories, each memory keeping its rows at their natural offset, and all
three are displayed at once.  The screen then shows the original picture
pixel for pixel.  As few memories as possible are used - a picture that fits
one transfer stays in ONE memory.  **All of this is GPIB-only**: over RS-232
there is no transfer limit, so `write_picture` writes every picture whole
into PMEM0 and `write_trace` restores every trace in one message - both
re-encoded with the 0xFF bytes RS-232 needs, and through the chunk route
below only when the rows cannot carry them.

```bash
python scope.py picture show logo.png      # PNG/JPG -> 1-bit frame -> PMEM0-2
python scope.py picture show logo.png --merge       # end in one memory
python scope.py picture show noise.png --accumulate  # any size, in chunks
python scope.py picture clear               # :CDISplay
```

```python
import pmem
raw = pmem.frame_from_fn(lambda x, y: ...)      # True = BLACK
scope.write_picture(raw)                        # splits over PMEM0-2, then :VIEW
scope.write_picture(raw, merge=True)            # one memory, one overlay
scope.write_picture(raw, accumulate=True)        # chunks + :MERGe, any size
```

**Several overlays are drawn asynchronously - pace them.**  `:VIEW PMEMory0`
`:VIEW PMEMory1` `:VIEW PMEMory2` sent back to back commit a *partly drawn*
composite: 9 of 20 rounds were wrong (40..364 pixels missing, on the
physical screen too).  It is not a settling time - waiting 3 s does not help,
and `:VIEW` is idempotent, not a toggle.  With **0.4 s between the
commands** 0 of 20 rounds were wrong, so `write_picture` paces them
(`Scope.VIEW_PACE`).  A single overlay is always drawn exactly.  On the
chunk route only the growing target memory needs that time (0.15 s lost 657
pixels of 36 k, 0.2 s none, also with 131 k pixels of noise; the chunk and
`:MERGe` need no pause, `*OPC?` does not wait for the drawing), so each
chunk waits `CHUNK_VIEW_PACE` = 0.3 s + `MERGE_PACE` = 0.1 s on top of the
scope's own ~0.48 s.  Rewriting a memory that is on screen does not redraw
it - every chunk starts from `:CDISplay` (measured 2026-12-06, GPIB).
On RS-232 the drawing pauses are not enough: a burst of these commands
can overflow the scope's input buffer and the mangled one is *lost* (-113),
which on this route means a lost `:MERGe` = lost pixels - `bench.py` part C
died that way with 15360 pixels missing.  The chunk route therefore paces
its commands through `Scope._replay()` (`RESTORE_PACE`, serial only).  The
pause is **off by default** (2026-12-08: 36 unpaced bursts, no overflow);
`bench.py` part C re-ran clean without it (see `BENCHMARK.md`), and a round
that still loses pixels is caught by the read-back check and re-run.  Should
it ever be needed again, `Scope.RESTORE_PACE = 0.01` made 6/6 rounds
pixel-exact in 2026-12-07 at 4 % of a traced round.

**Check what is really on the screen.**  `write_picture` compares the screen
with the picture against the graticule oracle and re-shows it if it does not
match (up to 3 attempts); a picture that still does not come out pixel-exact
raises ScopeError.  `:DISPlay:DATA? TIFF,GRATicule` returns the trace area as
a **1024x256 1-bit TIFF in exactly the native format** and maps 1:1 onto the
PMEM frame (source column x=0..7 shows up as plot column 0..7, source row
y=0..3 as plot row 0..3).  It is the clean oracle: no popup, no UI chrome,
and it also carries the live trace ink.  The 512x349 screen BMP shows the
same picture SCALED into the plot area, so comparing screen screenshots is
much coarser - use the graticule TIFF for pixel work.

**`:MERGe` - the scope writes the picture itself.**  `:MERGe PMEMoryN` copies
the *display* into pixel memory N (the front panel's "Save To: INTERN_n"),
and the scope encodes that copy itself, so the memory can hold much more
than one transfer.  Two uses:

- `write_picture(..., merge=True)` shows the banded picture, merges it into
  PMEM0 and shows only that memory - one overlay, always exact.
- **the accumulation route**: cut the picture into chunks that fit one
  transfer (`pmem.chunk_rows`), write each chunk into PMEM1, show PMEM0 (the
  accumulator) and PMEM1, and `:MERGe PMEMory0` folds the result back into
  PMEM0.  A full-screen **noise picture of 33198 B** was sent that way (26
  chunks, 42 s) and came back **pixel-exact** - PMEM0 then held all 33198 B
  in one memory.  `write_picture` falls back to this route automatically when
  the picture does not fit PMEM0-2; `--accumulate` forces it.  The same route
  restores a *trace memory* of any size (`write_trace` picks it by file size;
  the channels are blanked only while it runs, and the borrowed scratch
  memory is put back - verified 2026-12-06: a 31861 B PMEM2 restore in
  27.8 s left PMEM0/PMEM1 byte-identical), so a `.TRC`/`.tif` from the
  floppy comes back pixel-identical over GPIB too.  Pictures, unlike
  traces, deliberately use PMEM0-2 as their canvas.

**Capacity.**  3 x 2030 B minus the 686 B header/blank-row overhead each
memory pays again = a picture of up to **4718 B** as one native TIFF in the
three memories.  That is a **transfer** limit, not a memory limit: PMEM0 held
33198 B of noise, and the scope's own backup files go up to 31861 B.  A
denser picture needs the chunked route (or RS-232).

Verified on the scope (2026-12-05): a 2-cycle sine (3645 B as one TIFF, too
big for one transfer) was split into three memories of 1672/1672/1673 B and
came back **pixel-exact** - 2064 black pixels on screen, 2064 wanted, 0
missing, 0 extra.

**What does not work:** the manual documents `:DISPlay:DATA TIFF,GRATicule
<block>` to write straight to the display - FW A.02.31 refuses it with
**-103 "Invalid separator"** in every spelling (long form, without the space,
short form).  `:BLANK PMEMoryN` is **-224 "Illegal parameter value"** (the
54622D's `:BLANK` takes only channels, pod and math) - turn a memory off
with `:CDISplay`.  `:CDISplay` clears the *display*, not the memory
*contents* - the picture is still in PMEM0 afterwards.  `:WAVeform:DATA` is
query-only, there is no waveform-data write path.  The screen bitmap
(512x349 8-bit grey) cannot be sent back at all ("This data can not be sent
back to the instrument").

## Procedures

**Analyse a signal**
1. `state save orig.json` (end with `state restore orig.json`).
2. `measure CHAN1 CHAN2 --median 5`, frequency `measure CHAN1 -q COUNter`.
3. Timebase for the purpose: spectrum >= 10 periods; flat-top shape ~1/2
   period; rise time over several divisions (54622D: ~3.5 ns own rise time).
   Vertically use 5-8 divisions (8-bit ADC).
4. `capture CHAN1 CHAN2 --single --out cap` -> `analyze.py cap.csv --tone 50`.
5. For the user: `screen shot.png` (you can view the PNG yourself with Read).

**Catch a rare event** (reset, glitch, brown-out)
```bash
python scope.py state save orig.json
python scope.py trigger --sweep NORMal edge CHAN1 --slope NEG --level 1.5
#   or: trigger --sweep NORMal glitch CHAN1 --less 100n
python scope.py send ':TIM:REF RIGH'      # what led up to it; LEFT = what follows
python scope.py capture CHAN1 CHAN2 --single --wait 600 --out event
#   you cause the event yourself (reset, power step)? start it only once armed:
python scope.py capture CHAN1 --armed-cmd "python reboot_cu.py ..." --wait 60 --out event
python scope.py screen event.png
python scope.py state restore orig.json
```
**After `:SINGle` the scope ignores triggers until its pre-trigger part is
full** - measured 0.14 s at 1 ms/div, 0.86 s at 100 ms/div, 2.9 s at
500 ms/div with the reference at center (LEFT 3.0 s, RIGHT 5.6 s).  A pulse
0.2 s after `:SINGle` at 500 ms/div was missed without any error.
`--armed-cmd CMD` (implies `--single`) stops a running scope first (it
re-arms itself all the time, and a stale latched "armed" fooled the first
version), then runs CMD in a shell the moment the latched `:AER?` reports
armed after `:SINGle`, prints its exit code at the end and warns
when the acquisition had already ended by then (then CMD is not run).  A
trigger condition that is already there fires right at arming and cannot
be detected reliably - check first that a plain `capture --single` does not
trigger without the stimulus.  The sweep must be NORMal (it prints a note
otherwise).  Python: `acquire_single(on_armed=callback)`.  `:OPER?` bit 5
(wait for trigger) is set for only ~0.1 s - poll `:AER?`, not that bit.

**Read a slice of a stopped record** (fast, full sample rate)
```bash
python scope.py capture CHAN1 --single --out whole          # stops the scope
python scope.py send ':TIM:SCAL 10e-6' ':TIM:POS 1.2e-3'    # zoom the stopped record
python scope.py capture CHAN1 --points MAXimum --out slice  # only that slice
```
Verified: 20 k points at 5 ns in 0.56 s over GPIB instead of the whole
record (2 M points, ~50 s; RS-232 minutes).  The User's Guide adds that
measurements are recomputed on the zoomed data.  Restore the timebase (or
`state restore`) afterwards.

**Precise DC level / ripple**
```bash
python scope.py send ':CHAN1:SCAL 0.05' ':CHAN1:OFFS 3.3'   # small V/div + offset
python scope.py send ':ACQ:TYPE AVER' ':ACQ:COUN 64' ':RUN'  # let >= 64 acquisitions run
python scope.py send ':STOP'
python scope.py capture CHAN1 --out dc                       # read as WORD, 12 bits
```
High-res (`:ACQ:COUN 1` under AVER) keeps 12 bits and the full memory;
COUNt > 1 limits the record to 2000 points.

**Power and energy** (CH1 = voltage, CH2 = current probe or shunt)
```bash
python scope.py send ':CHAN2:UNIT AMPeres' ':CHAN2:PROB 10'   # shown = input V x factor: 100 mV/A probe or 0.1 Ohm low-side shunt -> 10
python scope.py send ':FUNC:OPER MULT' ':FUNC:DISP 1'           # 1*2 = instantaneous power (W)
python scope.py measure FUNC -q VAVerage --median 5              # average power over the screen
python scope.py send ':FUNC:OPER INT' ':FUNC:SOUR MULT'          # integral of 1*2 = energy (J)
python scope.py send ':MEAS:VTIM? -2.5e-3,FUNC' ':MEAS:VTIM? 2.5e-3,FUNC'   # E(t2) - E(t1)
```
Verified with DC levels on both DACs and factor 1 (2026-12-06; the probe
factor itself is from the reference: 0.1-1000, an AutoProbe locks it):
MULT average 1.3118 W for 1.5725 V x 0.8345 A (0.04 %); the integral over 5 ms 6.524 mJ for
6.559 mJ (0.5 % low).  **The integral is zero at the centre of the screen**
- not at the trigger or the reference (checked with REF LEFT/CENTer/RIGHt
and the trigger moved), so read energy as a difference of two `VTIMe`
values (VPP for a power that never goes negative).  The unit is `AMPeres`
(`AMPere` -> -224); units are not part of the `FUNC` range readout, the
numbers are W and J when CH1 is volts and CH2 amperes.  Keep both channels
unclipped on screen (the product of a clipped channel is wrong), and mind
the probes' different delays at fast edges.

**Bus / serial line on the digital inputs**
```bash
python scope.py send ':POD1:THR 1.65' ':POD2:THR 1.65'            # 3.3 V logic
python scope.py send ':TIM:SCAL 50e-6' ':TIM:POS 0'                # frame fits the window
python scope.py trigger --sweep NORMal spi --clk D11 --mosi D13 --cs D14 --bytes 0x12
python scope.py capture POD2 --enable-digital --single --points MAXimum --out bus
python decode.py bus.csv spi --clk D11 --mosi D13 --cs D14 --mode 0
python decode.py bus.csv uart --rx D4                 # auto baud
python decode.py bus.csv lin --rx D4 --baud 19200
python decode.py bus.csv i2c --scl D2 --sda D3
python decode.py bus.csv can --rx D10 --bitrate 125000   # dominant low; --invert for CANH
python decode.py cap.csv uart --rx CHAN1 --baud 115200   # analog columns work too
```
Decoders need >= 4 samples per bit and the whole frame in the window
(a trigger that fires after N bits puts the frame start *before* t = 0).
Connect the pod ground (see "Digital probes" above); random glitches on a
digital line are often ground bounce.

## Pitfalls (all verified)

- **Digital records below MAXimum are display-decimated with OR-merging**
  (like peak detect): short low gaps vanish, clock pulses merge, transitions
  show the OR of the old and new state for one bucket. **Timing and decoding
  of digital lines only from `--points MAXimum`** (a 1 MHz SPI clock lost 4
  edges at 2000 points; exact at 100 k points / 5 ns).
- **Never read data the scope cannot deliver** (running NORMal without
  triggers, FFT without a new acquisition): the query hangs, the scope stops
  reading the link, only a power cycle helps (GPIB: `scope.py clear` frees
  it - verified, 0.2 s).  This includes **every `:MEASure` query** (VMIN and
  COUNter verified unanswered over GPIB 2026-12-06).  `scope.py` guards
  this (`check_data_ready`: refuses a CHANn/FUNC source whose `:STATus?` is
  0, and NORMal sweep with no trigger from the call on - a trigger latched
  before, e.g. before a level change, does not count) in `capture`, in
  `measure()` (None + `s.note`, `guard=False` skips it) and in the CLI
  `measure`/`monitor`; `send` is not guarded.  It uses `:SINGle` + `:OPER?`
  polling instead of the blocking `:DIGitize` (`--single --wait`).
- **An interrupted binary block write** (`restore-setup`) leaves the parser
  inside the block - everything sent later is swallowed. Power cycle / I/O
  toggle (GPIB: device clear); never "feed" the block with random bytes.
- **Scope silent:** first `find --scan` (after a power cycle it sat at
  38400). CTS/DSR/CD on the PC read 1 while the scope is on
  (`SerialTransport.modem_lines()`). Then cable, USB replug, toggle I/O.
  Probing at wrong rates fills the error queue with -363 (harmless).
- **The saved settings file decides the link, and `handshake: NONE` there
  silently turns RTS/CTS off.**  `~/.config/agilent-54622d.json`
  (`CONFIG_PATH`, the same path on Windows) is read after the CLI arguments
  and the `AGILENT_SCOPE_PORT` / `AGILENT_SCOPE_BAUD` /
  `AGILENT_SCOPE_HANDSHAKE` variables, and `rtscts` is enabled only for
  `handshake: DTR` with CTS really up - a config written with `NONE` (or a
  `port:` value from another link) makes every run without the environment
  variable use that instead.  Check with `scope.py config`; it prints what is
  in effect and where from.  A run that should use the scope on another link
  needs `AGILENT_SCOPE_PORT=<port>` (`COMx`, `/dev/serial/by-id/...`,
  `gpib:N`) (and
  `AGILENT_SCOPE_HANDSHAKE=DTR` for RS-232) - otherwise it reaches for the
  saved port first (`testbench` scripts hit exactly this: they failed with
  `GPIB adapter: no NI GPIB-USB adapter found` while the scope was on
  RS-232, 2026-12-08).
- **Function data (FFT, SUBT, ...) is quantised into the function's vertical
  window** (8 bits over `:FUNC:RANG`, centre `:FUNC:OFFS`); the range left
  from SUBT (8 dB) clips an FFT completely. `fft` sets 160 dB / -40 dBV and
  reports clipping.
- **Labels cannot be changed while a serial trigger (SPI/I2C/LIN/CAN) owns
  the channels** (-221); `state restore` switches to EDGE first and replays
  the trigger last. Serial triggers also auto-label their sources (e.g. TX).
- **Trigger sub-settings persist across mode changes**: `:TRIGger:PATTern v,m` without the
  optional edge part keeps an old edge qualifier (a pattern trigger then silently waits for
  that edge); `state` cannot restore it because `:TRIG?` only reports the active mode. The
  `trigger_*` helpers always send every part.
- **A plain edge trigger on a UART/SPI line may fire inside a message** (scope armed
  mid-message): use the duration recipe (idle longer than X, fires on the first start bit).
- **IEEE 488.2 mnemonics are max. 12 characters**: `NOTChipselect`,
  `DIFFerentiate` -> -112; use `NOTC`, `DIFF`. Irregular short forms:
  I2C EEPROM type is `READE` (`READEeprom` -> -224), units `AMPeres`.
- **Documented but different on FW A.02.31**: `*TRG` makes ONE acquisition
  (reference: "= :RUN"); `:DISPlay:DATA TIFF,GRATicule <block>` (write to the
  display) is refused (-103 "Invalid separator") in every spelling - write to
  a trace memory and `:VIEW PMEMoryN` it instead (that works); `:SYSTem:DSP?`
  (read the on-screen advisory) is -113 "Undefined header" - only the
  `:SYSTem:DSP "text"` command exists.
- **`:MEASure:DEFine DELay` with a falling edge** returns -221 until a
  `:MEASure:DELay?` query and `:MEASure:CLEar` were done - use
  `Scope.define_delay()`. DEFine has no effect on the front-panel delay.
- **Silent failures**: a disk print without a disk shows "No disk in drive"
  on screen but queues no error (only `*ESR?` bit 4); `*OPC?` returns before
  a floppy write ends and a `:PRINt` sent while a file is still being written
  is dropped without any error. Writes take TIFF ~45 s, CSV ~57 s, BMP ~60 s
  (wait >= 75 s per file); meanwhile the scope does not answer display-data
  queries. CSV refuses GRAYscale ON (-221). Files: PRINT_nn.BMP / .TIF
  (512x349, 8-bit grey) / .CSV (displayed record, 2000 points, header
  `x-axis,1,2` / `second,Volt,Volt`), next free number; `bmp2png.py` converts
  BMP and TIFF. All three verified on the PC; nothing on the SCPI side confirms
  a write - check the disk.
- **Reading an empty record hangs the query** (ROLL just started, trace
  memory empty -> no reply + -250): wait for a full screen / use `read_trace`.
- **AutoProbe locks the probe factor** (`:CHANn:PROBe` -> -222); the CAL
  label is write-protected while the rear CAL switch is PROT (-221).
- **`:ACTivity`** alone does not clear edges collected before - `activity`
  reads once to flush.
- `:MEAS:FREQ?` at a slow timebase is coarse (1176 instead of 1200 Hz); the
  counter counts glitches and crosstalk ("Measuring right"). Analog records are decimated
  without anti-aliasing (1.2 kHz square at fs 5 kHz shows 1.0/1.4/1.6 kHz);
  the scope FFT showed clean harmonics, within 0.5 dB of `analyze.py`.
- `:TRIGger?` returns only the active trigger mode; there is no subsystem
  query per mode (`:TRIG:GLIT?` -> -113). `:WAV?` may return `POIN ;` and
  `:MEAS?` `SOUR CHAN2,NONE` - `state` sanitises both.
- XON + binary, and changing `serial.timeout` after a write (Windows
  SetCommState -> -363 framing error): `scope.py` keeps a fixed port timeout.
- `:DISPlay:DATA? BMP,GRATicule` is invalid (GRATicule = TIFF only).
  `:PRINt? BMP` works under DTR (same 180 kB BMP as `screen`); under XON it
  returned 0 bytes.
- `*RST` and `*SAV` change user data - ask first. `9.9E+37` = invalid
  measurement (`None` in `scope.py`); right after a setup change the record is
  cleared, so `Scope.measure` asks once more after 0.4 s (`retries=`). After
  any error run `errors`.

## Cable and hardware

- Scope connector: DB9 male, standard DTE (1 DCD, 2 RXD, 3 TXD, 4 DTR, 5 GND,
  6 DSR, 7 RTS, 8 CTS). The Programmer's Guide pin numbers are for DB25.
- PC and scope are both DTE -> null-modem; DTR handshake needs RTS/CTS wired.
- Verified adapter: FTDI cable (ASIX UCAB232).  The port name is per machine -
  `scope.py ports` lists them, `scope.py find` prints the one that answers and
  `scope.py find --save` writes it to `~/.config/agilent-54622d.json`.
- Modules (verified 2026-11-23, `*OPT?` = `N2757A A.02.31,0`): the N2757A GPIB
  module is installed and in use over GPIB (see above); no CAN trigger
  (N2758A, second field `0`).
- GPIB adapter: NI GPIB-USB-HS (USB 3923:709B) on WinUSB / libusb.

## Python API

```python
from scope import Scope                     # sys.path: this folder
import analyze, decode, pmem
with Scope.connect() as s:                  # settings from config/env; or Scope.connect("gpib:7")
    orig = s.state()
    s.device_clear()                        # GPIB only: drop pending I/O, reset the parser
    s.trigger_spi("D11", "D13", "D14", data=b"\x12", sweep="NORMal")
    s.acquire_single(timeout=10)            # :SINGle + poll, scope STOPPED
    s.acquire_single(timeout=30, on_armed=lambda sec: start_stimulus())  # once armed
    s.define_thresholds("PERC,80,50,20")    # -> ':MEAS:DEF? THR' reply; "STANdard" resets
    t, v, pre = s.capture("CHAN1")          # BYTE under DTR, ASCii under XON; AVER -> WORD
    tp, vmin, vmax = peak_envelope(t, v)    # PEAK record (pre type 1) -> pairs; from scope import peak_envelope
    t, bits, pre = s.capture("POD2", points="MAXimum")   # {"D8": [...], ...}
    f, dbv, info = s.fft("CHAN1", span=1000, center=500)   # info["peak"] = (Hz, dBV), see fft --peak
    med, vals = s.measure_median("VAVerage", "CHAN1", n=5)  # fresh records; measure_medians([...]) -> dict
    hz = s.measure("COUNter", "CHAN2")      # None + s.note: level not crossed / NORMal w/o triggers
    s.trigger_i2c("D2", "D3", "EEPROM", data=0x42, qualifier="EQUal")
    s.trigger_duration({"D4": 1}, greater=200e-6)     # UART frame start
    s.define_delay("+1", "-1", "CHANnel2,CHANnel2")   # DELay? = +pulse width
    lo, hi = s.find_pulse_width("D10", "POS", longest=False, wait=0.5)  # or None
    tif = s.read_trace(0)                             # None when empty
    s.write_picture(pmem.frame_from_fn(lambda x, y: x < 500))   # -> PMEM0-2, then :VIEW
    tiff = s.screen_image()                           # bmp2png.tiff_to_png(tiff)
    scp = scp_wrap(s.learn(), s.idn())                # from scope import scp_wrap, scp_unwrap
    info, setup = scp_unwrap(scp); s.restore(setup)   # info["model"], ["serial"], ...
    s.restore_state(orig)
words = decode.spi(t, bits["D11"], bits["D13"], None, bits["D14"])
rep = analyze.analyze_channel(t, v, kmax=30, tones=(50.0,))
```

## Test rig (`testbench/`)

Hardware regression tests of this skill with an ESP32 signal generator wired
to the digital lines, analog channels (its DACs) and EXT - not needed for
using the scope.  The wiring is measured by `testbench/map_pins.py` into
`pinmap.json`; the tests take their pins from it and SKIP what the wiring
cannot do.  **After changing scope.py or decode.py run
`testbench/rig_test.py` (digital / protocol triggers and the digital
threshold against an analog channel, ~2 min over GPIB) and
`testbench/scope_test.py` (analog and the rest, ~2 min); both restore the
scope setup.** After changing the CLI also `testbench/cli_check.py`
(`--armed-cmd`, AVER/PEAK, `--thresholds`, `--median`, COUNter, `fft
--peak`; ~30 s).  When a command gets a test or
a quirk is found, edit and run `testbench/make_coverage.py`. Wiring,
generator API, ESP32 quirks and the XY player (`xy_stream.py`, e.g. Bad
Apple!!): `testbench/README.md`.

## Reference

- `python cmds.py <text>` / `--subsystem TRIGger` / `--core Core` / `<command> --doc`
- `python cmds.py --coverage`: 216 of 231 commands verified on this unit, 10
  settable only (CAN-module parameters, 50-ohm protection/overload
  registers), 5 unsupported (USB trigger, probe skew).
- The manuals are not part of the skill (`docs/README.md` says where to get
  them). The Programmer's Guide covers GPIB (ch. 3), RS-232 (ch. 4), syntax
  (ch. 5) and the status model (ch. 6).
