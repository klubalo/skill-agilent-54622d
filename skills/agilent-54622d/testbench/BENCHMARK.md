# Benchmark - agilent-54622d

The same workload, run by `testbench/bench.py` on the same scope (54622D,
A.02.31) and the same ESP32 rig, so that links (RS-232 vs GPIB), skill
versions (12-04 vs 12-06) and machines (Windows vs Linux) can be compared
line by line.  Raw results: `bench_results/bench_<label>.json`.

## How to run

```bash
python testbench/bench.py --label windows-rs232                 # ~3.5 min
AGILENT_SCOPE_PORT=gpib:7 python testbench/bench.py --label windows-gpib --max   # ~4 min
python testbench/bench.py --skill OLD_SKILL_DIR --parts A B --label windows-gpib-1204
python testbench/bench.py --table bench_results/bench_A.json bench_results/bench_B.json ...
```

Label convention: `<os>-<link>[-<skill version>]`, no version = current.
Use `--out testbench/bench_results` to drop the JSON next to the others.

| part | what | needs |
|---|---|---|
| A | transfers: `*IDN?` / short query / `:MEAS:VPP?` round trips, `*LRN?`, waveform 1000 pts BYTE and 2000 pts WORD, GRATicule TIFF, screen TIFF, `:PRINt? BMP`; `--max` adds the MAXimum record (2.5 M pts, one channel) | ESP rig (bench square) |
| B | `connect`, `state()` / `restore_state()`, `trigger_edge`, `acquire_single`, `measure`, `errors()`, `capture` analog and POD1, `learn` / `restore` setup, `screen_image()` | ESP rig |
| C | `write_trace` into PMEM2 of three scope-made traces (`bench_data/trace_1370/4473/31861.tif`; not in git - saved from a scope with `scope.py trace save`, skipped when missing) and a 5766 B dither trace, each read back and pixel-checked; `write_picture` of a small sine line, a sparse 180-row picture, full-screen noise and 40 dither rows (each oracle-verified by `write_picture`) | nothing; a skill without `pmem.py` skips C |

PMEM0-2 are saved first (also as `<label>_pmemN_before.tif` in `--out`) and
put back, pixel-checked; the scope setup is restored and compared.  MAXimum
over RS-232 takes ~8.7 min; it is in the 2026-12-07 RS-232 runs, not in
`windows-rs232-1204`.
Times are medians where the row says so, else one run.

Rows whose time depends on what is on the screen (`TIFF GRATicule`,
`TIFF SCReen`, `acquire_single`, `screen_image()`) move with the display
state, not with the code: a run that started with a pixel memory still shown
reads a bigger TIFF (`bench_results/bench_linux-rs232-run1.json` has
`TIFF GRATicule` 1.93 s / 8347 B, because a 5766 B dither trace left on screen
by an earlier chunk-route test was still shown when part A ran; the same run
with a clean screen reads 1.19 s / 4680 B, same as Windows).  Clear the display
(`:CDISplay`) - or let bench.py finish part C, which does it - before comparing
those rows.

## Results - Windows, 2026-12-06/07

`*-1204` = the skill as installed on 2026-12-04 (no `pmem.py`, so no part
C); `windows-rs232-1204` was measured with the pre-release copy of `bench.py`
(same workload, rows renamed to the final names).  `windows-gpib` was
re-run at 21:46 with the final code (round 3 + the `measure()` guard against
NORMal sweep without triggers: one extra `:OPER?;:TRIG:SWE?` message per
`measure()`, FREQuency 24.5 -> 28.4 ms); the 18:02 run is archived next to
the logs.  GPIB `state()` 423 -> 673 ms is the scope's setup, not code
(`state()` is unchanged since 18:02): `:WAVeform?` alone took 306-313 ms in
the setup in effect (SOUR CHAN1, 2000 points, BYTE), the cause was not
pinned down.  `windows-rs232` was re-run on 2026-12-07 01:37 with the
same final code (the 21:03 run, round-3 code before the guard, is archived
next to the logs): `measure` FREQuency 28 -> 36 ms (the guard's extra round
trip costs more at 57600 Bd), `waveform MAXimum` is new (523 s for 2.5 M
points; the 21:03 run has no MAXimum row), the rest within noise of 21:03 - the
two chunk-route rows (the dither trace and the dither picture) keep the new
pacing: 8.72 -> 6.69 s and 8.46 -> 6.43 s.  `state()` read 675 / 722 /
876 ms in three RS-232 runs with unchanged code: like on GPIB it follows
the scope's setup at the time, not the link.  A run at 00:10 with a probe
ground loose (the CH1 square coupled into CH2, see testbench/README.md) had
bigger screen images (TIFF GRATicule 1.30 s) and is not in the table.  The ESP rig was rewired at
18:11 (see testbench/README.md), so rows whose time depends on the signal
on screen (TIFF/screen sizes, `acquire_single`) moved a little between the
two RS-232 columns without a code change: `acquire_single` reads 109 ms in
the full run but 80-81 ms when part B runs alone, with the round-2 and the
round-3 code alike (4 runs, every B row within noise of each other).

| operation | windows-rs232-1204 | windows-rs232 | windows-gpib-1204 | windows-gpib |
|---|---|---|---|---|
| A: *IDN? round trip (median 20) | 13 ms | 13 ms | 3 ms | 3 ms |
| A: :TIMebase:SCALe? (median 20) | 6 ms | 6 ms | 3 ms | 3 ms |
| A: :MEASure:VPP? (median 10) | 15 ms | 15 ms | 12 ms | 12 ms |
| A: *LRN? (median 3) | 422 ms (4.6 kB/s) | 422 ms (4.6 kB/s) | 23 ms | 22 ms |
| A: waveform 1000 pts BYTE (median 3) | 232 ms (4.3 kB/s) | 233 ms (4.3 kB/s) | 26 ms | 26 ms |
| A: waveform 2000 pts WORD (median 3) | 855 ms (4.7 kB/s) | 856 ms (4.7 kB/s) | 34 ms | 34 ms |
| A: TIFF GRATicule (1-bit) | 977 ms (3.7 kB/s) | 1.17 s (3.9 kB/s) | 247 ms (14.4 kB/s) | 239 ms (17.6 kB/s) |
| A: TIFF SCReen (8-bit) | 8.01 s (3.2 kB/s) | 8.25 s (3.2 kB/s) | 3.12 s (8.1 kB/s) | 3.14 s (8.5 kB/s) |
| A: BMP (:PRINt? BMP) | 37.54 s (4.8 kB/s) | 37.53 s (4.8 kB/s) | 2.00 s (89.8 kB/s) | 1.98 s (90.9 kB/s) |
| A: waveform MAXimum BYTE (2500000 pts) | - | 522.95 s (4.8 kB/s) | 63.19 s (39.6 kB/s) | 63.16 s (39.6 kB/s) |
| B: connect (open + sync) | 27 ms | 21 ms | 185 ms | 197 ms |
| B: state() snapshot (median 3) | 638 ms | 876 ms | 434 ms | 673 ms |
| B: restore_state() (median 3) | 445 ms | 462 ms | 304 ms | 322 ms |
| B: trigger_edge AUTO (median 5) | 21 ms | 21 ms | 11 ms | 12 ms |
| B: acquire_single 200 us/div (median 5) | 78 ms | 109 ms | 69 ms | 85 ms |
| B: measure FREQuency (median 5) | 29 ms | 36 ms | 25 ms | 28 ms |
| B: errors() empty (median 5) | 6 ms | 7 ms | 3 ms | 3 ms |
| B: capture analog 1000 pts (median 5) | 278 ms | 278 ms | 42 ms | 42 ms |
| B: capture POD1 1000 pts (median 5) | 283 ms | 284 ms | 37 ms | 37 ms |
| B: learn *LRN? (median 5) | 422 ms | 422 ms | 22 ms | 23 ms |
| B: restore :SYSTem:SETup + sync (median 3) | 408 ms | 398 ms | 69 ms | 69 ms |
| B: screen_image() default (median 2) | 8.18 s | 8.53 s | 2.00 s | 2.00 s |
| C: write_trace trace 1370 B (scope-made) | - | 250 ms (5.5 kB/s) | - | 15 ms |
| C: read_trace after trace 1370 B (scope-made) | - | 297 ms (4.6 kB/s) | - | 12 ms |
| C: write_trace trace 4473 B (scope-made) | - | 802 ms (5.6 kB/s) | - | 2.36 s (1.9 kB/s) |
| C: read_trace after trace 4473 B (scope-made) | - | 945 ms (4.7 kB/s) | - | 25 ms |
| C: write_trace trace 31861 B (scope-made) | - | 5.56 s (5.7 kB/s) | - | 17.87 s (1.8 kB/s) |
| C: read_trace after trace 31861 B (scope-made) | - | 6.66 s (4.8 kB/s) | - | 139 ms (229.2 kB/s) |
| C: write_trace trace 5766 B dither (no 0xFF carriers) | - | 6.69 s (0.9 kB/s) | - | 3.04 s (1.9 kB/s) |
| C: read_trace after trace 5766 B dither (no 0xFF carriers) | - | 1.21 s (4.7 kB/s) | - | 30 ms |
| C: write_picture small (sine line) | - | 2.57 s (1.6 kB/s) | - | 1.81 s (2.3 kB/s) memories [0, 1, 2] |
| C: write_picture sparse 180 rows | - | 8.25 s (2.3 kB/s) | - | 11.45 s (1.7 kB/s) |
| C: write_picture noise full screen | - | 13.52 s (2.5 kB/s) | - | 19.20 s (1.7 kB/s) |
| C: write_picture dither 40 rows | - | 6.43 s (0.9 kB/s) | - | 3.82 s (1.5 kB/s) |

| run | when | os | python | link | skill |
|---|---|---|---|---|---|
| windows-rs232-1204 | 2026-12-06 13:17 | Windows-10-10.0.26200-SP0 | 3.10.11 | SerialTransport COM5 57600 Bd, fast_lf True | 1895692550 |
| windows-rs232 | 2026-12-07 01:37 | Windows-10-10.0.26200-SP0 | 3.10.11 | SerialTransport COM5 57600 Bd, fast_lf True | d59c9965b3 |
| windows-gpib-1204 | 2026-12-06 13:29 | Windows-10-10.0.26200-SP0 | 3.10.11 | GpibTransport gpib:7 | 1895692550 |
| windows-gpib | 2026-12-06 21:46 | Windows-10-10.0.26200-SP0 | 3.10.11 | GpibTransport gpib:7 | d59c9965b3 |

## Reading the numbers

- **12-04 vs 12-06: no difference** on either link (A and B within run-to-run
  noise), so the 12-06 changes cost nothing outside the pixel-memory writes.
- **RS-232 is line-bound**: reads 4.6-4.8 kB/s, writes 5.5-5.7 kB/s of the
  5.76 kB/s that 57600 Bd allows.  Short replies take 6 ms thanks to the
  Windows LF event character (`fast_lf`, see SKILL.md); Linux has no
  `fast_lf`, so expect the FTDI latency timer there (16 ms default, 1 ms with
  `latency_timer` = 1 / `setserial low_latency`) - record which one was used.
- **GPIB reads are 10-50x faster** (BMP 90 kB/s, WORD 119 kB/s, MAXimum
  40 kB/s = the scope's pace).
- **Big trace writes are the other way round**: RS-232 sends a trace of any
  size in one message (31861 B in 5.6 s - the 0xFF re-encoding costs nothing
  measurable), GPIB can only send 2030 B at a time and has to go the chunk
  route + `:MERGe` at ~1.8 kB/s (31861 B in 17.9 s; 25 chunks, ~0.7 s
  each: ~0.48 s the scope's own work + 0.3 s after showing the target + 0.1 s
  after `:MERGe`).  Before the pacing was measured (same day, 13:28) it was
  2 x 0.4 s + 0.25 s per chunk: 27.9 s.  On 12-04 the same file over GPIB
  stalled 49 s in a USB timeout, and over RS-232 it was stored corrupt.
- The dither trace goes the chunk route on both links (RS-232: its rows
  cannot carry the 0xFF bytes RS-232 needs; GPIB: > 2030 B).  RS-232 stays
  the slower one there with the new pacing too (6.75 s in 4 chunks vs
  3.06 s over GPIB).
- `write_picture` includes the oracle check (a GRATicule TIFF read - ~1 s
  for a sparse screen, ~6 s for full noise over RS-232).  The 4196 B sine
  picture fits one memory on RS-232 but is banded over PMEM0-2 on GPIB.
- **The scope, not the Windows FTDI driver, inserts the 0x00.**  Linux
  re-measured the 0xFF rule on the same scope (Linux-side script
  `ff-threshold-20261207.py`, not in this package):
  194-1995 B of 0xFF-free run arrive intact, 2097 B and up are broken - the
  stored raster comes back 462 B short of 32768 and the scope itself answers
  `+107 Invalid trace file`.  The threshold matches the Windows reading (1999
  intact / 2000 corrupt) to within one sample, so `BLOCK_RUN_LIMIT = 2000` and
  `pmem.RS232_MAX_RUN = 1800` need no change.  An early Linux reading that
  looked "intact" was one lucky sample: the scope had split a PackBits repeat
  token `c6 00` (59 zeros) into `ff 00 c8 00` (2 + 57), which decodes to the
  same pixels, so the byte comparison passed while the file was corrupt.
- **A command burst overflowed the scope's input buffer on RS-232** (Linux,
  2026-12-07 only - that host's config then said handshake `NONE`, so RTS/CTS
  may have been off; the same A/B on Windows gave 0 of 8 without the pause -
  see the Windows re-check below).  ~47 commands sent back to back (~1.8 kB,
  counted on Windows) cut a
  line in half; the remainder parses as a new, unknown header (`-113 Undefined
  header`) or a bad separator (`-103`).  This is what put a stray `-113` into
  otherwise-exact state restores: measured on a 40-command restore over
  RS-232 as 3 of 8 runs with errors, 0 of 8 with a 10 ms pause after each
  command.  `Scope.RESTORE_PACE` adds that pause (serial only - GPIB
  frames every message with EOI and cannot overflow).  Cost: 0.4 s per state
  restore on Linux, ~0.1 s on Windows (there a write returns before its
  bytes are on the line, so the sleep overlaps the transmission), only over
  RS-232.
  **2026-12-08 re-measurement (Linux, RS-232): the overflow does not
  reproduce**, so `RESTORE_PACE` is **0 (off) by default** since then.  8
  unpaced restores with handshake `DTR` (`rtscts True` after connect,
  exactly as on Windows), 8 with `NONE` (`rtscts False`) and 20 back-to-back
  restores gave **0 errors**.  Setting `Scope.RESTORE_PACE = 0.01` brings the pause back
  (0.63 -> 1.07 s per restore); `selftest.py` verifies both states.
  **First live round with the pause off** (2026-12-08, scope on RS-232):
  cli_check 10/10, scope_test 119/119, rig_test 71/71, and this benchmark
  A/B/C green - part C `pixels OK` / `screen OK` on all 8 memory writes,
  `PMEM0-2 put back: True`, `setup restored: exact | errors []`;
  `restore_state()` 0.88 s against 1.05 s in the otherwise identical round
  with the pause on (`bench_results/bench_linux-rs232-nopace.json` vs
  `bench_linux-rs232-win7.json`), the rest of part C within noise - the
  chunk route does not use the pause any more.
- **Windows re-check of the Linux round (2026-12-07 12:03 GPIB, 12:26
  RS-232, same scope, skill
  with `RESTORE_PACE`; `bench_results/bench_windows-rs232-l3.json` and
  `bench_windows-gpib-l3.json`, not table columns):** part C pixel-exact on
  both links.  RS-232 against the `windows-rs232` column: `restore_state()`
  462 -> 537 ms, dither trace 6.69 -> 6.83 s, dither picture 6.43 -> 6.65 s
  (the pause), the rest within noise.  GPIB: identical to `windows-gpib`
  (31861 B 17.86 s, dither 3.04 s) - the pause does not apply there.  A/B of
  `*RST` + `restore_state()` over RS-232, 8 rounds each, interleaved: 0 of 8
  with errors without the pause (0.44 s), 0 of 8 with it (0.54 s).
- **The chunk route (`write_trace` of a dither trace, `write_picture` of a
  dither picture) is where a lost command costs pixels.**  A lost `:MERGe`
  loses that band's pixels: the first RS-232 bench run died there with
  `trace memory 2 came back with 15360 pixels missing` (3 of 4 bands), and
  3 of 6 traced rounds still posted `-113` right after the ~2 kB binary block
  that precedes the `:VIEW` burst in the restore-the-scratch tail.  The command
  bursts of the chunk route now go through the same paced sender, and
  `attempts` in `_write_trace_accumulated` is no longer a dead parameter (it
  used to be accepted and never used, while the error told the caller to "try
  the restore again").  6 of 6 rounds since then are pixel-exact with an empty
  error queue; one chunk-route round over RS-232 costs 7.0 s, i.e. the pause
  (7 commands x 4 bands x 10 ms) was 4 % of that.
  **2026-12-08: the same part C ran clean with the pause off** (`bench.py`
  on the win7 skill, RS-232: dither trace, dither picture and the two
  chunked trace restores all `pixels OK`, `setup restored: exact`,
  `errors []`) - see `agilent-54622d-predavaci-protokol-20261207-linux4.md`.
- `:BLANk PMEMoryN` is not valid on this scope (`-224 Illegal parameter
  value`) - `:CDISplay` is the way to un-show a pixel memory.

## Results - Linux, 2026-12-07 (GPIB and RS-232)

Machine: Raspberry Pi 5, Debian, kernel 6.18.65+rpt-rpi-v8 aarch64,
Python 3.13.5, pyserial 3.5.  Two pyusb installs: **1.3.1 in the user
site-packages** (what `python3` picks, and what the numbers below used) and
**1.2.1-2 in the distro packages** (`python3 -I` ignores the user site and
gets that one; `bench_results/bench_linux-gpib-isolated.json` is a full run
with it).  Both use the same `libusb-1.0.so.0`.  An A/B of both versions
back to back (40 round trips each, repeated 3x) showed no systematic
difference for short queries (median 3-5 ms, min 2.9 ms for both), so the
8.6 ms `*IDN?` row in `linux-gpib-isolated` vs 3.5 ms in the second
`linux-gpib` run is system noise on a loaded RPi, not the pyusb version.
Three full runs exist: `bench_linux-gpib-run1.json` (03:04, 9 ms `*IDN?`),
`bench_linux-gpib.json` (03:40, 3.5 ms - the column below) and
`bench_linux-gpib-isolated.json` (03:04, 8.6 ms, pyusb 1.2.1-2); the long
rows (MAXimum 63.16-63.17 s, chunk trace 18.07-18.13 s, BMP 89 kB/s) repeat
to within 0.3 % across all three.  GPIB: NI GPIB-USB-HS
3923:709b, address 7.  RS-232: FTDI FT232 (serial ABCD1234) on `/dev/ttyUSB1`,
`latency_timer` 16 (the default, root-owned) and **no `fast_lf`**, so short
replies cost ~16 ms there - that column is filled in below.  Rig: ESP32 on `/dev/ttyACM0` (1a86:55d4), the same
`pinmap.json` from 2026-12-06 18:11.  Skill `d59c9965b3` for the three GPIB
runs - the same one as `windows-gpib`.  The two RS-232 runs use
`3d585c89e1` (adds `Scope.RESTORE_PACE` and the chunk-route fix, see
`agilent-54622d-predavaci-protokol-20261207-linux.md` kap. 4b/4d; both are
serial-only, GPIB rows are unaffected).  Only the serial port the scope is
on was used.

Regenerate with all columns in this order:
`windows-rs232-1204 windows-rs232 linux-rs232 windows-gpib-1204
windows-gpib linux-gpib`.  Both `linux-rs232` runs are kept:
`bench_linux-rs232.json` (the clean screen, the column below) and
`bench_linux-rs232-run1.json` (started with a pixel memory still shown - same
bytes except the four screen-size rows).  A later round,
`bench_linux-rs232-nopace.json` (2026-12-08, scope on RS-232 again, skill
`92c2a0297c` with `RESTORE_PACE` off), agrees with the column on every
bulk-transfer row to within a percent and on part C to within noise; the
differences are `B: restore_state()` (0.88 s against 1.12 s - exactly the
pause it dropped) and the three signal-dependent B rows, which move with the
ESP rig anyway.  Not a separate column for that reason alone.
The Windows counterpart, `bench_windows-rs232-l4.json` (2026-12-08 20:26,
pause off), matches the `windows-rs232` column: `restore_state()` 458 ms
(462 ms there, 537 ms with the pause in `-l3`), dither trace 6.65 s (6.69 s),
dither picture 6.42 s (6.43 s), part C all `pixels OK` / `screen OK`.
Its GPIB run, `bench_windows-gpib-l4.json` (20:42), matches `windows-gpib`
(31861 B 17.84 s, dither 3.04 s, `restore_state()` 320 ms) - the pause never
applied on GPIB.

| operation | windows-rs232-1204 | windows-rs232 | linux-rs232 | windows-gpib-1204 | windows-gpib | linux-gpib |
|---|---|---|---|---|---|---|
| A: *IDN? round trip (median 20) | 13 ms | 13 ms | 16 ms | 3 ms | 3 ms | 3 ms |
| A: :TIMebase:SCALe? (median 20) | 6 ms | 6 ms | 16 ms | 3 ms | 3 ms | 4 ms |
| A: :MEASure:VPP? (median 10) | 15 ms | 15 ms | 16 ms | 12 ms | 12 ms | 14 ms |
| A: *LRN? (median 3) | 422 ms (4.6 kB/s) | 422 ms (4.6 kB/s) | 432 ms (4.5 kB/s) | 23 ms | 22 ms | 23 ms |
| A: waveform 1000 pts BYTE (median 3) | 232 ms (4.3 kB/s) | 233 ms (4.3 kB/s) | 242 ms (4.1 kB/s) | 26 ms | 26 ms | 27 ms |
| A: waveform 2000 pts WORD (median 3) | 855 ms (4.7 kB/s) | 856 ms (4.7 kB/s) | 864 ms (4.6 kB/s) | 34 ms | 34 ms | 37 ms |
| A: TIFF GRATicule (1-bit) | 977 ms (3.7 kB/s) | 1.17 s (3.9 kB/s) | 1.19 s (3.9 kB/s) | 247 ms (14.4 kB/s) | 239 ms (17.6 kB/s) | 259 ms (16.8 kB/s) |
| A: TIFF SCReen (8-bit) | 8.01 s (3.2 kB/s) | 8.25 s (3.2 kB/s) | 8.47 s (3.3 kB/s) | 3.12 s (8.1 kB/s) | 3.14 s (8.5 kB/s) | 3.15 s (8.7 kB/s) |
| A: BMP (:PRINt? BMP) | 37.54 s (4.8 kB/s) | 37.53 s (4.8 kB/s) | 37.53 s (4.8 kB/s) | 2.00 s (89.8 kB/s) | 1.98 s (90.9 kB/s) | 2.02 s (88.9 kB/s) |
| A: waveform MAXimum BYTE (2500000 pts) | - | 522.95 s (4.8 kB/s) | 522.62 s (4.8 kB/s) | 63.19 s (39.6 kB/s) | 63.16 s (39.6 kB/s) | 63.16 s (39.6 kB/s) |
| B: connect (open + sync) | 27 ms | 21 ms | 49 ms | 185 ms | 197 ms | 154 ms |
| B: state() snapshot (median 3) | 638 ms | 876 ms | 1.05 s | 434 ms | 673 ms | 650 ms |
| B: restore_state() (median 3) | 445 ms | 462 ms | 1.12 s | 304 ms | 322 ms | 319 ms |
| B: trigger_edge AUTO (median 5) | 21 ms | 21 ms | 69 ms | 11 ms | 12 ms | 10 ms |
| B: acquire_single 200 us/div (median 5) | 78 ms | 109 ms | 93 ms | 69 ms | 85 ms | 85 ms |
| B: measure FREQuency (median 5) | 29 ms | 36 ms | 48 ms | 25 ms | 28 ms | 28 ms |
| B: errors() empty (median 5) | 6 ms | 7 ms | 16 ms | 3 ms | 3 ms | 3 ms |
| B: capture analog 1000 pts (median 5) | 278 ms | 278 ms | 317 ms | 42 ms | 42 ms | 42 ms |
| B: capture POD1 1000 pts (median 5) | 283 ms | 284 ms | 321 ms | 37 ms | 37 ms | 39 ms |
| B: learn *LRN? (median 5) | 422 ms | 422 ms | 432 ms | 22 ms | 23 ms | 25 ms |
| B: restore :SYSTem:SETup + sync (median 3) | 408 ms | 398 ms | 414 ms | 69 ms | 69 ms | 69 ms |
| B: screen_image() default (median 2) | 8.18 s | 8.53 s | 8.50 s | 2.00 s | 2.00 s | 2.05 s |
| C: write_trace trace 1370 B (scope-made) | - | 250 ms (5.5 kB/s) | 280 ms (4.9 kB/s) | - | 15 ms | 15 ms |
| C: read_trace after trace 1370 B (scope-made) | - | 297 ms (4.6 kB/s) | 316 ms (4.3 kB/s) | - | 12 ms | 11 ms |
| C: write_trace trace 4473 B (scope-made) | - | 802 ms (5.6 kB/s) | 877 ms (5.1 kB/s) | - | 2.36 s (1.9 kB/s) | 2.44 s (1.8 kB/s) |
| C: read_trace after trace 4473 B (scope-made) | - | 945 ms (4.7 kB/s) | 967 ms (4.6 kB/s) | - | 25 ms | 25 ms |
| C: write_trace trace 31861 B (scope-made) | - | 5.56 s (5.7 kB/s) | 5.61 s (5.7 kB/s) | - | 17.87 s (1.8 kB/s) | 18.07 s (1.8 kB/s) |
| C: read_trace after trace 31861 B (scope-made) | - | 6.66 s (4.8 kB/s) | 6.68 s (4.8 kB/s) | - | 139 ms (229.2 kB/s) | 148 ms (214.6 kB/s) |
| C: write_trace trace 5766 B dither (no 0xFF carriers) | - | 6.69 s (0.9 kB/s) | 7.26 s (0.8 kB/s) | - | 3.04 s (1.9 kB/s) | 3.16 s (1.8 kB/s) |
| C: read_trace after trace 5766 B dither (no 0xFF carriers) | - | 1.21 s (4.7 kB/s) | 1.23 s (4.7 kB/s) | - | 30 ms | 30 ms |
| C: write_picture small (sine line) | - | 2.57 s (1.6 kB/s) | 2.80 s (1.5 kB/s) | - | 1.81 s (2.3 kB/s) memories [0, 1, 2] | 1.92 s (2.2 kB/s) memories [0, 1, 2] |
| C: write_picture sparse 180 rows | - | 8.25 s (2.3 kB/s) | 8.47 s (2.3 kB/s) | - | 11.45 s (1.7 kB/s) | 11.63 s (1.7 kB/s) |
| C: write_picture noise full screen | - | 13.52 s (2.5 kB/s) | 13.67 s (2.4 kB/s) | - | 19.20 s (1.7 kB/s) | 19.46 s (1.7 kB/s) |
| C: write_picture dither 40 rows | - | 6.43 s (0.9 kB/s) | 7.12 s (0.8 kB/s) | - | 3.82 s (1.5 kB/s) | 3.92 s (1.5 kB/s) |

| run | when | os | python | link | skill |
|---|---|---|---|---|---|
| windows-rs232-1204 | 2026-12-06 13:17 | Windows-10-10.0.26200-SP0 | 3.10.11 | SerialTransport COM5 57600 Bd, fast_lf True | 1895692550 |
| windows-rs232 | 2026-12-07 01:37 | Windows-10-10.0.26200-SP0 | 3.10.11 | SerialTransport COM5 57600 Bd, fast_lf True | d59c9965b3 |
| linux-rs232 | 2026-12-07 06:48 | Linux-6.18.65+rpt-rpi-v8-aarch64-with-glibc2.41 | 3.13.5 | SerialTransport /dev/serial/by-id/usb-ASIX_ASIX_UCAB232_-_RS232_USB_Cable_ABCD1234-if00-port0 57600 Bd, fast_lf False | 3d585c89e1 |
| windows-gpib-1204 | 2026-12-06 13:29 | Windows-10-10.0.26200-SP0 | 3.10.11 | GpibTransport gpib:7 | 1895692550 |
| windows-gpib | 2026-12-06 21:46 | Windows-10-10.0.26200-SP0 | 3.10.11 | GpibTransport gpib:7 | d59c9965b3 |
| linux-gpib | 2026-12-07 03:40 | Linux-6.18.65+rpt-rpi-v8-aarch64-with-glibc2.41 | 3.13.5 | GpibTransport gpib:7 | d59c9965b3 |

`bench_results/bench_linux-rs232-run1.json` is the other RS-232 run (2026-12-07
05:41, same link, same skill) - identical to the column above on every row that
does not depend on the display state; it is not a separate column because it was
not a clean comparison (see the note above the table).

Reading the Linux column:

* **GPIB is not the slow link on Linux.**  With the same skill hash the
  Linux column tracks the two Windows GPIB columns row by row: bulk reads
  identical to the scope's own pace (MAXimum 63.16 s in all three GPIB
  runs, BMP 89 kB/s), round trips within a few ms, `state()` 650 ms inside
  the 434-673 ms Windows spread (which is the scope's setup, not the OS).
  Nothing in the 12-06/12-07 rework needed a Linux change.
* **Short round trips read 3-5 ms on Linux** (measured directly, both pyusb
  installs), so the 9 ms in the first `linux-gpib` run (03:04) and the 3 ms
  in the second (03:40) are a loaded-RPi effect on the medians, not a link
  difference - re-measure before quoting either number.  For anything
  slower than a few hundred ms a single Linux run is enough.
* **The chunk route is unchanged**: 31861 B in 18.07 s (Windows 17.87 s),
  the dither trace 3.16 s (3.04 s), every `pixels OK` / `screen OK`
  oracle check passed, PMEM0-2 put back, setup restored exact.
* **RS-232 on Linux matches Windows where the link matters.**  Bulk
  transfers are baud-bound, not OS-bound: writes 4.9-5.7 kB/s, reads
  4.3-4.8 kB/s of the 5.76 kB/s that 57600 Bd allows - the same as the two
  Windows columns (4.6-4.8 / 5.5-5.7 kB/s), and `waveform MAXimum`
  522.62 s vs Windows' 522.95 s.  No `fast_lf` on Linux (that is a Windows
  FTDI event character; `_reply_on_lf()` returns False on Linux), and
  `latency_timer` is **16, root-owned** (`/sys/bus/usb-serial/devices/
  ttyUSB1/latency_timer`, write = EPERM without sudo), so the short replies
  sit at 15.9-19.3 ms against Windows' 6-15 ms.  That is the FTDI latency
  timer, exactly as predicted, not a link difference: every row above 100 ms
  repeats Windows to within a few percent.
* **Part C over RS-232 is now clean on both links.**  The dither trace
  (5766 B) takes 7.26 s over RS-232 against 6.69 s on Windows and 3.16 s over
  GPIB - the chunk route, and the slowest of the three, but every band lands:
  `pixels OK`, and the first run's 15360 missing pixels are gone.  The
  one-message 31861 B trace is the other way round, 5.61 s on Linux (5.65 s
  in `run1`) against
  5.56 s on Windows (GPIB has to go through the chunk route, 18.07 s).
* `bench_results/bench_linux-gpib-isolated.json` is a whole second run with
  the distro pyusb 1.2.1-2 (via `python3 -I`); it agrees with the 1.3.1 run
  everywhere except the noisy short-query rows noted above.  Both RS-232 runs
  used `python3 -I` too; pyserial 3.5 is the only relevant package there.
