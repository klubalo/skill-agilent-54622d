# Test rig of the agilent-54622d skill

Hardware regression tests and tools for the skill, using an ESP32 as signal
generator wired to the scope. None of this is needed to work with the scope
itself; `../selftest.py` (offline) does not need it either.

## Wiring

ESP32 "D1 Mini32" (MicroPython 1.29).  Which GPIO reaches which scope input
is measured by `map_pins.py` and stored in `pinmap.json`; the tests read it
through `rig.py` and follow a rewired rig without code changes (re-run
`map_pins.py` after rewiring).  Wiring of 2026-12-06 (mapped 18:11):

| D0 | D1 | D2 | D3 | D4 | D5 | D6 | D7 | D8 | D9 | D10 | D11 | D12 | D13 | D14 | D15 |
|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|
| - | IO26 (with CH1) | IO18 | IO19 | IO23 | IO5 | IO13 | flash | IO3 RX0 (PC->ESP) | IO1 TX0 (ESP->PC) | IO22 | IO21 | IO17 | IO16 | IO15 | flash |

- **CH1 = GPIO26 = DAC2, CH2 = GPIO25 = DAC1** (10:1 probes), **EXT =
  GPIO4** at 1x.  scope_test puts the sine on DAC1 (only DAC1's full-scale
  cosine spikes reliably - the analog glitch test needs that spike) and the
  square on the other channel.  **D1 shares GPIO26 with CH1**: rig_test
  `threshold` drives that DAC pad and compares where D1 switches with the
  voltage CH1 measures (`rig.shared_dac()`; skipped when no D line shares a
  DAC pad with an analog channel).  D0 is unmapped.  D7/D15 show flash
  activity, D8/D9 the REPL UART (see `map_pins.py`).
- The port is found automatically (a CH9102/CH340/CP210x bridge), or set it
  explicitly with `--esp /dev/ttyACM0` (Windows `--esp COM3`) or
  `$ESP_TESTBENCH_PORT`.  The scope side needs no setting - `scope.py find`
  locates it.
- With EXT on a GPIO through a probe: EXT has no AutoProbe; the tests detect
  1x or 10x themselves (rig_test `ext_probe_factor`, scope_test
  `_ext_direct`), set `:EXTernal:PROBe` and the setup restore puts it back.
  At 1x the 3.3 V signal exceeds the +-2 V EXT level range, so level checks
  stay below 2 V there.  The XY Z axis needs EXT on GPIO4 at 1x (> 1.4 V at
  the connector; `siggen.xy(blank=...)` drives GPIO4).
- History (for old logs): 2026-12-06 17:40-18:10 the same but D1 on the
  ESP's RST/EN pin (reads HIGH; not confirmable on Windows - no RTS/DTR
  combination resets this board there).  2026-12-04 to 2026-12-06 17:00 CH2 = GPIO25/DAC1
  only (CH1 on the Probe Comp output, EXT unconnected), D1 IO26, rest as
  above.  2026-11-21 to 2026-12-04 CH1 = GPIO25/DAC1,
  CH2 = GPIO26/DAC2, EXT = GPIO4 at 1x; D0 IO3 RX0, D1 IO1 TX0, D2 IO22,
  D3 IO21, D4 IO17, D5 IO16, D6 IO15, D7 flash, D8 EN, D9 IO36, D10 IO13,
  D11 IO18, D12 IO19, D13 IO23, D14 IO5, D15 flash.  Before that CH1/CH2 had
  mains pickup / the Probe Comp output and EXT was unconnected.
- **After moving a probe, check its ground lead.**  2026-12-07, after the
  CH2 probe had been on the rear Trig Out and was put back, the CH1 square
  coupled into CH2: sine Vpp 1.64 -> 1.9 V, square overshoot 3.87 / -0.54 V,
  DAC noise 2.7 -> 5.2 mV rms.  The sine then clipped at the top of the
  0.25 V/div screen, VAVerage came back 9.9E37 and scope_test `trigger`
  failed, while `map` / `analog_src` still passed (they check which GPIO
  moves a channel, not the signal quality).  Fixed at the rig; compare
  `:CHANnel:COUPling` Vpp in scope_test with 1.64-1.67 V.
- Never drive GPIO6-11 (flash). After `PWM.deinit()` set the pin back to a plain
  output, otherwise it keeps following a re-used LEDC channel.
- Original ESP32 flash backup: `flash_backup_4MB.bin` (kept with the rig notes,
  not in the skill - see the project's `esp32/` directory).

### Roles (`rig.py`)

The tests ask for roles, not GPIOs.  A role keeps its preferred lines while
the ESP drives all of them, otherwise it takes the first suitable driven lines
(one pod; `group` = 4 consecutive lines); a role the wiring cannot fill is
missing and its checks print `SKIP` (not counted).  `--pinmap FILE` or
`$ESP_TESTBENCH_PINMAP` selects another map; both tests print the roles first.

| Role | Preferred | Used for |
|---|---|---|
| `ser` | D4 | UART, LIN |
| `pulse` | D10 | glitch, CAN, holdoff, pulse-width search, digital measurements |
| `idle` | D6 | a line held low (pattern negative case) |
| `i2c` | D2 D3 | SCL, SDA |
| `spi` | D11 D13 D14 | SCK, MOSI, CS (MISO = an unwired GPIO: 33/32/27/14) |
| `group` | D2-D5 | 4-bit pattern / duration values |

Analog: the scope_test **sine channel** is an analog channel on a DAC pad
(GPIO25 = DAC1, GPIO26 = DAC2), the **square channel** another ESP-driven
channel - or the same one, then the signals take turns and MULT is skipped.
Phase and XY need both channels on the DACs.  With today's wiring both
signals sit on both DACs and EXT is wired: nothing is skipped.

## Files

- `esp_repl.py` - raw-REPL client: `exec`, `put`, `soft_reset`, `hard_reset`
  (EN via RTS).  On Windows opening the port does not reset the board; on
  Linux (a CH9102 as `/dev/ttyACM*`) it does, so `enter_raw` retries Ctrl-A for
  up to 15 s while the board boots.
- `siggen.py` (on the board) - background generators:
  - digital: `uart`, `lin`, `spi`, `spi_bitbang` (full duplex), `i2c`
    (hardware, NACK), `i2c_bitbang` (ACK emulated), `i2c_frames` (any sequence
    incl. repeated start, 10-bit), `pulses` (RMT, 12.5 ns), `can` (RMT
    bitstream with stuffing and CRC), `pattern` (atomic GPIO_OUT writes,
    per-step durations), `quiet()`;
  - analog: `dac(ch, 0..255)` (0.094-3.20 V, 12.2 mV/code); `cw(freq, chans,
    scale, half, invert)` = the ESP32's hardware cosine generator (no CPU,
    137.97 Hz steps on this board, both channels same frequency, 0/180 deg);
    `wave(x, y)` / `xy(a, b, phase_deg)` = arbitrary 8-bit waveforms written by
    the CPU (~1 us/sample, a 128-point circle = 7.7 kHz); `tv(pin,
    "PAL"|"NTSC")` = interlaced sync-only video from the RMT (blank 3.3 V, sync
    0 V); `xy(..., blank=(from_deg, to_deg))` / `wave(..., z=[0/1, ...])`
    switch GPIO4 (EXT = Z axis) per sample; `bench(sine_dac, square_pin)` =
    scope_test defaults (140 Hz sine 0.08-1.65 V on a DAC, 1.2 kHz 0/3.3 V
    square on a GPIO; None leaves one out).
- `map_pins.py` - re-measures the GPIO -> Dn / CH1 / CH2 / EXT map into
  `pinmap.json` (UART lines only show REPL traffic; their direction is found
  by decoding it).
- `rig.py` - reads `pinmap.json`, picks the roles (above).
- `rig_test.py [--upload] [--pinmap FILE] [--only spi i2c ...]` - checks of the
  triggers and decoders: map, UART, SPI (+clock-timeout framing), I2C
  (+RESTART, EEPROM qualifiers, WRITE10), glitch, pattern, duration, sequence,
  holdoff, pulse-width search, LIN, CAN, digital measurements; EXT (level at
  1x or 10x, HF reject, AC coupling, both slopes against an analog channel);
  serial and pattern triggers with the ESP's analog channels as sources (UART,
  LIN, SPI, I2C, analog pattern bits) incl. decoding the analog records;
  the digital threshold against an analog channel (`threshold`: thresholds
  1.4 / 1.65 / 2.5 V, pass within the spec +-(100 mV + 3 %), hysteresis
  reported); negative trigger cases throughout.  2026-12-04 wiring: 61/61 in
  84 s over GPIB, EXT skipped; 2026-12-06 wiring: 67/67 in 92 s over GPIB;
  2026-12-07: 71/71 in 250 s over RS-232.  Intermittent (cause open): `i2c
  WRITE 0x50/0x12` decoded nothing with the trigger fired, and `duration >
  700us never` fired - each once in the 5 full RS-232 runs after the ground
  fix above, never in shorter runs (i2c 10x, duration 5x); `duration >
  700us never` had fired once before, in an RS-232 run on 2026-12-06 (see
  SKILL.md).  Every failure so far was over RS-232, none in 6 full GPIB runs.
  Both print the record when they fail (SCL edges and the longest gap; the
  0xA intervals) - an ESP32 pause would show there.  **The records since
  then point at the rig, not the scope** (2026-12-08): the Linux i2c failure
  held 37 SCL edges = exactly the two data bytes + STOP (18 edges a byte),
  the START and the address byte were more than ~0.9 ms before the first
  data bit, i.e. outside the record - the generator stalled between the
  address byte and the data loop (normal gap: one bit, ~13 us).  The Windows
  duration failure held a 0xA interval from the record start (-1000 us) to
  the trigger (+1 us), i.e. > 1 ms, while the generator only makes 50/200/
  500 us ones - the scope triggered correctly on a stretched pattern.  A
  MicroPython pause (GC, or the REPL thread holding the GIL) in the
  generator thread is the likely cause; not yet proven by an A/B.
- `scope_test.py [--upload] [--pinmap FILE] [--only ...] [--floppy] [--slow]` -
  checks of the analog side and the rest: status/event registers, macros,
  *RST/autoscale/setup memories, .SCP, trace memories, display, acquisition
  (AVER on a DAC level, PEAK, RTIM/ETIM), channel options, math + FFT, cursors,
  measurements incl. phase 0/180 deg, power and energy (`power`: DC levels on
  both DACs, CH2 in amperes, MULT = V x I, INT of MULT = energy, zero at the
  screen centre), measurements in the zoom window (`zoom`), the counter
  (`counter`: square, sine with HF reject, a level outside the signal = n/a
  at once with the reason, `measure` refusing NORMal sweep without triggers
  before sending anything), `:SYSTem:DSP?` = -113, XY (circle and diagonals from the
  GRATicule image; Z-axis blanking through EXT = GPIO4 in step with the DACs,
  skipped when EXT is behind a 10:1 probe), ROLL, trigger level / slope / AC
  coupling, HF/LF reject frequency matrix, noise reject, analog glitch on a
  real DAC spike, TV trigger
  (PAL + NTSC fields and lines), holdoff, EXT, CAL, lock, waveform formats,
  :PRINt?, CAN-module configuration; `--floppy` prints TIFF/CSV/BMP to the
  disk, `--slow` adds *TST?. Setup slot 2 and PMEM2 are backed up to
  `backups/` and restored (pixel-compared) - PMEM2 already before the
  setup test, because `*SAV 2` overwrites PMEM2 with the display (until
  2026-12-06 every run left a screenshot of the test there).  2026-12-04 wiring (one ESP
  channel): 101/101 in 131 s over GPIB; MULT, phase and XY/Z skipped;
  2026-12-06: 102/102 in 140 s over GPIB; 2026-12-06 wiring (both DACs +
  EXT): 109/109 in 156 s over GPIB, nothing skipped; 2026-12-07: 119/119
  in 276 s over RS-232.
- Both tests restore the scope setup. **Run them after changing scope.py or
  decode.py.**  They use the configured link - RS-232 or `gpib:N` (set
  `AGILENT_SCOPE_PORT=gpib:7` to run them over GPIB).
- `cli_check.py [--esp PORT] [--pinmap FILE] [--out DIR]` - the CLI paths
  through `scope.py` itself (subprocess), on either link: `capture
  --armed-cmd` (pulse started once armed, found in the record), AVER read as
  WORD and capped at 2000 points, PEAK `_min`/`_max` columns, `measure
  --thresholds` (and a wrong order refused), `measure --median 5`, `measure
  -q COUNter` on the square without a counter note, `fft --peak` on a DAC
  sine.  Needs both analog channels on ESP pins, one on DAC1; restores the
  setup.  10/10 in 33 s over RS-232 (2026-12-06).
- `gpib_test.py [--pad N] [--pyvisa <python with pyvisa-py>]` - GPIB-only
  checks of `gpib488.py`, the GPIB transport of `scope.py` and pyvisa-py
  through `compat/` (no ESP needed): IDN, EOS/XEOS, serial poll (MAV), SRQ
  via `*OPC`, GET, device clear inside an open binary block, LLO/GTL
  accepted (the scope ignores LLO - lock with `:SYSTem:LOCK`), listener
  check, timeout, transfer speed.
- `bench.py [--label NAME] [--max] [--parts A B C] [--skill DIR] [--out DIR]`
  / `bench.py --table JSON...` - benchmark of transfers (A), operations (B)
  and pixel-memory writes (C, traces from `bench_data/`); saves and puts back
  PMEM0-2 and the setup.  Results and how to compare runs (RS-232 vs GPIB,
  versions, Windows vs Linux): `BENCHMARK.md`, raw JSON in `bench_results/`.
- `make_coverage.py` - regenerates `../coverage.json`; edit its table when a
  command gets a test or a quirk is found, then run it.
- `xy_stream.py file.flac|wav [--fps 30] [--scope] [--flip-y] [--start s --seconds s]`
  with `xyplay.py` on the board - plays "oscilloscope music" / XY vector videos
  (see below).

## XY player

Left channel = X, right = Y. Bring your own file (none is included; put it in
`xy-data/`, which git ignores for audio). Example used here: the Bad Apple!! XY
rendering from the releases of github.com/yeonzi/badappe_oscilloscope - needs
`--fps 30 --flip-y` (its Y points down like image rows). ffmpeg decodes to 8-bit; the PC streams at 2 Mbaud to
`xyplay.py`.

- `--fps` = frame mode: the PC sends one frame per 1/fps s and the board redraws
  the newest frame at full speed (~3 ms per 1600 points, ~11x per frame). This
  is needed on this digital scope: its XY display only shows the last ~20 ms,
  so a frame drawn at its real 33 ms rate appears 60-75 % complete.
- Without `--fps` the samples are paced at the file's rate (busy loop
  calibrated by three test runs).
- Samples are 0..254; 255 is a frame/block marker (two = end). A damaged frame
  is dropped instead of swapping X/Y for the rest of the video (the picture
  turned by 90 deg before); the board reports frames shown/dropped. Full Bad
  Apple: 6570 of 6570 frames shown, 0 dropped.
- `xyplay.py` takes over UART0, which belongs to the REPL (`machine.UART(0)` ->
  ESP_ERR_INVALID_STATE): RX interrupt off, clock source REF_TICK (1 MHz, REPL
  115200 Bd) -> APB 80 MHz, divider 40 = 2 Mbaud, RX FIFO read in the viper
  loop. The board resets itself at the end; `Repl.hard_reset()` pulses EN via
  RTS if it hangs.

## ESP32 quirks found here

- **Bus choice** (byte-exact 960 kB tests at 2 Mbaud, 0 errors with the final
  choice):
  - RX FIFO reads through the AHB alias 0x60000000 at some point fall one byte
    behind for good - read via DPORT 0x3FF40000;
  - with DPORT reads `rxfifo_cnt` misses the last byte and the MEM_RX_STATUS
    read pointer lags behind the reads - count write-pointer advances (mod 128)
    minus own reads;
  - DAC writes via AHB 0x60008484/88 - DPORT accesses between them mixed X
    into Y.
- **DAC:** `machine.DAC` works once per hard reset (soft reset ->
  ESP_ERR_INVALID_STATE, no deinit), so `siggen` drives the DAC registers.
  - A scaled `cw` (1/2 ... 1/8) wraps at the mid code, so it must sit in one
    half (`half=-1/+1`); inverting a scaled wave is not a clean 180 deg.
  - The full-scale `cw` spikes to 3.3 V (0 V on falling) for ~200 ns at the mid
    crossing - a real glitch for trigger tests.
  - Every DAC sine also carries small code-step glitches: a plain edge trigger
    lands on the wrong slope 30-65 % of the time. HF reject fixes it; noise
    reject only partly once the EXT probe is attached (more noise on the rig).
- **REPL sniffing** (115200 Bd) works: trigger `edge D0 --slope NEG` for the
  PC's command or `edge D1` for the ESP's answer, window <= 2.5 ms (2000 points
  = >= 7 samples/bit). The ESP answers 1-5 ms after the command, so one record
  covering both needs `--points MAXimum` (2 M points at 1 ms/div, ~6 min).
