#!/usr/bin/env python3
"""Regenerate ../coverage.json (shown by `cmds.py --coverage` and `cmds.py <cmd> --doc`).

Edit the table below when a command gets a hardware test or a new quirk is
found, then run:  python make_coverage.py
Status: hw = verified on this 54622D, cfg = settable + read back only,
na = not supported here.  Every non-obsolete command of commands.json must
match an entry (exact name or prefix), otherwise it is listed as "todo".
"""
import json
import os
import sys

SKILL = sys.argv[1] if len(sys.argv) > 1 else os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
cmds = json.load(open(f"{SKILL}/commands.json", encoding="utf-8"))

# key = command name prefix (as in commands.json, before " <" / " ("), value = (status, test, note)
H = "hw"
NA = "na"
C = {
    # ACQuire
    ":ACQuire:COMPlete": (H, "scope_test:acquire", ""),
    ":ACQuire:COUNt": (H, "scope_test:acquire", "AVERage 64 lowers sample-to-sample noise 2.2 -> 0.8 mV rms; COUNt > 1 caps any record (also MAXimum) at 2000 points, COUNt 1 = high-res (12 bits, full memory: 1 M points measured)"),
    ":ACQuire:MODE": (H, "scope_test:acquire", "RTIMe = 100 MSa/s interpolated, ETIMe fills 5 ns/div"),
    ":ACQuire:POINts": (H, "scope_test:acquire", "rate x 10 div x s/div; running: 1 M points per channel, 2 M with one channel (interleaved); after :SINGle about 3x more at slow timebases (200 ms/div: 630 k -> 2 M with 2 ch, 1.23 M -> 4 M with 1 ch or POD1) - table in SKILL.md"),
    ":ACQuire:SRATe": (H, "scope_test:acquire", "100 MSa/s with both channels, 200 MSa/s with one, lower once the memory is full; a stopped scope reports its last record"),
    ":ACQuire:TYPE": (H, "scope_test:acquire", "NORMal / AVERage (12-bit data, read as WORD) / PEAK (preamble type 1: (min, max) pairs over the correct span; MAXimum works, 2 M points)"),
    # CALibrate
    ":CALibrate:DATE": (H, "scope_test:calibrate", ""),
    ":CALibrate:LABel": (H, "scope_test:calibrate", "write refused (-221) while the CAL switch is PROT"),
    ":CALibrate:SWITch": (H, "scope_test:calibrate", ""),
    ":CALibrate:TIME": (H, "scope_test:calibrate", ""),
    # CHANnel
    ":CHANnel<n>:BWLimit": (H, "scope_test:channel", "20 MHz limit: rise 14.8 -> 24.6 ns"),
    ":CHANnel<n>:COUPling": (H, "scope_test:channel", "AC removes the 0.86 V mean of a 140 Hz sine (Vpp kept), GND flattens the trace"),
    ":CHANnel<n>:DISPlay": (H, "scope_test:display / state", ""),
    ":CHANnel<n>:IMPedance": (H, "scope_test:channel", "ONEMeg only on the 54622D"),
    ":CHANnel<n>:INVert": (H, "scope_test:channel", ""),
    ":CHANnel<n>:LABel": (H, "label / state", "-221 while a serial trigger owns the channel"),
    ":CHANnel<n>:OFFSet": (H, "many", ""),
    ":CHANnel<n>:PROBe": (H, "scope_test:channel", "locked by a sensed AutoProbe (-222)"),
    ":CHANnel<n>:PROBe:SKEW": (NA, "scope_test:channel", "54640-series only (-222 here)"),
    ":CHANnel<n>:PROTection[:CLEar]": ("cfg", "scope_test:config", "answers NORM; no 50-ohm input to trip on the 54622D"),
    ":CHANnel<n>:RANGe": (H, "scope_test:channel", "= 8 x SCALe"),
    ":CHANnel<n>:SCALe": (H, "many", ""),
    ":CHANnel<n>:UNITs": (H, "scope_test:channel / power", "VOLTs / AMPeres (not AMPere: -224); with CH2 in AMPeres MULT reads W and INT of MULT J"),
    # common
    "*CLS": (H, "many", ""), "*DMC": (H, "scope_test:macros", ""), "*EMC": (H, "scope_test:macros", ""),
    "*ESE": (H, "scope_test:status", ""), "*ESR": (H, "scope_test:status", "bit 4 EXE also flags a failed disk print"),
    "*GMC": (H, "scope_test:macros", ""), "*IDN": (H, "many", ""), "*LMC": (H, "scope_test:macros", ""),
    "*LRN": (H, "save-setup / scope_test:setup", "also wrapped as .SCP (floppy/IntuiLink format); a PC-made .SCP recalled by the scope from floppy matched the saved setup (40/40 subsystems), also under a free name (PCTEST.SCP)"), "*OPC": (H, "many", "returns before a floppy write ends"),
    "*OPT": (H, "scope_test:system", "module + firmware fields: 0,0 = none; N2757A A.02.31,0 = GPIB module (this unit); 0,N2758A A.XX.XX = CAN (ID/DATA trigger)"), "*PMC": (H, "scope_test:macros", ""),
    "*RCL": (H, "scope_test:setup", "slot backed up and restored"), "*RST": (H, "scope_test:setup", ""),
    "*SAV": (H, "scope_test:setup", "slot 2, restored; DEVIATION: *SAV n also overwrites trace memory PMEMn with the current display (one INTERN_n file holds setup + trace) - scope_test backs PMEM2 up and writes it back"), "*SRE": (H, "scope_test:status", ""),
    "*STB": (H, "scope_test:status", ""), "*TRG": (H, "scope_test:status",
                                                  "DEVIATION: one acquisition, not :RUN as documented"),
    "*TST": (H, "scope_test:selftest (--slow)", "~60 s"), "*WAI": (H, "scope_test:status", "no-op"),
    # DIGital / POD
    ":DIGital<n>:DISPlay": (H, "display / capture", ""), ":DIGital<n>:LABel": (H, "label", ""),
    ":DIGital<n>:POSition": (H, "scope_test:display", ""), ":DIGital<n>:THReshold": (H, "scope_test:display", "sets the whole pod"),
    ":POD<n>:DISPlay": (H, "rig_test", ""), ":POD<n>:THReshold": (H, "rig_test / rig_test:threshold", "D1 switches +38..+57 mV above the setting over 0.5-3.0 V (CH1 on the same DAC as reference; spec +-(100 mV + 3 %)), hysteresis < 13 mV, no chatter"),
    # DISPlay
    ":DISPlay:CLEar": (H, "scope_test:trace", ""),
    ":DISPlay:DATA": (H, "screen / trace / scope_test:display", "read SCReen TIFF (default, 7-14 s) / BMP (38 s) + GRATicule TIFF + trace memories; trace write OK; "
                      "DEVIATION: direct write <format>,GRATicule <block> refused (-103); "
                      "a trace/picture over 2030 B is written in chunks merged with :MERGe (GPIB); RS-232 sends any size in one message, but after 2000 block bytes without 0xFF the scope inserts 0x00 (1999 B intact, each 0xFF resets the count), so pmem re-encodes with FF v repeat tokens and rows that cannot carry 0xFF go the chunk route; RS-232 also appends 1 byte to a stored trace"),
    ":DISPlay:LABel": (H, "label", ""), ":DISPlay:LABList": (H, "scope_test:display", ""),
    ":DISPlay:PERSistence": (H, "scope_test:display", ""), ":DISPlay:SOURce": (H, "scope_test:trace", ""),
    ":DISPlay:VECTors": (H, "scope_test:display", ""),
    # FUNCtion
    ":FUNCtion:CENTer": (H, "fft", ""), ":FUNCtion:DISPlay": (H, "fft / math", ""),
    ":FUNCtion:OFFSet": (H, "fft / math", ""), ":FUNCtion:OPERation": (H, "scope_test:math / fft / power",
                                                                    "use DIFF: DIFFerentiate exceeds 12 chars (-112); INTegrate is zero at the screen centre (not at the trigger or the reference: REF LEFT/CENTer/RIGHt and a moved trigger checked)"),
    ":FUNCtion:RANGe": (H, "fft / math", "data clipped to this window"), ":FUNCtion:REFerence": (H, "scope_test:math", ""),
    ":FUNCtion:SCALe": (H, "scope_test:math", ""), ":FUNCtion:SOURce": (H, "fft / math / scope_test:power", "MULT as the INT source: integral of V x I = energy within 0.5 %"),
    ":FUNCtion:SPAN": (H, "fft", ""), ":FUNCtion:WINDow": (H, "fft", ""),
    # HARDcopy
    ":HARDcopy:DESTination": (H, "scope_test:print --floppy", "FLOPpy verified; CENTronics needs a printer"),
    ":HARDcopy:FACTors": (H, "scope_test:print --floppy", ""), ":HARDcopy:FFEed": (H, "scope_test:print --floppy", ""),
    ":HARDcopy:FORMat": (H, "scope_test:print --floppy", "BMP, TIFF (512x349 8-bit grey) and CSV verified on the PC; one file at a time (45-60 s each); printer formats need a printer"),
    ":HARDcopy:GRAYscale": (H, "scope_test:print --floppy", "CSV refuses GRAYscale ON (-221)"),
    # MARKer
    ":MARKer:MODE": (H, "scope_test:markers", ""), ":MARKer:X1Position": (H, "scope_test:markers", "switches the cursors to MANual itself; positions snap to display pixels (4 us at 200 us/div)"),
    ":MARKer:X1Y1source": (H, "scope_test:markers", ""), ":MARKer:X2Position": (H, "scope_test:markers", ""),
    ":MARKer:X2Y2source": (H, "scope_test:markers", ""), ":MARKer:XDELta": (H, "scope_test:markers", "cursors on the TEDGe rising/falling edge -> XDELta = PWIDth within a pixel"),
    ":MARKer:Y1Position": (H, "scope_test:markers", ""), ":MARKer:Y2Position": (H, "scope_test:markers", ""),
    ":MARKer:YDELta": (H, "scope_test:markers", ""),
    # MEASure
    ":MEASure:DEFine": (H, "scope_test:measure / cli_check", "DELay with a falling edge needs DELay? + CLEar first (define_delay); THResholds STANdard / PERCent / ABSolute set and read back (define_thresholds, measure --thresholds)"),
    ":MEASure:DELay": (H, "scope_test:measure", ""), ":MEASure:PHASe": (H, "scope_test:measure", "DAC cosine generator on both channels: 0 / 180 deg (inverted) within 5 deg"),
    ":MEASure:SHOW": (H, "scope_test:measure", ""), ":MEASure:SOURce": (H, "scope_test:measure", ""),
    ":MEASure:CLEar": (H, "scope_test:measure", ""), ":MEASure:XMIN": (H, "scope_test:measure", ""),
    ":MEASure:COUNter": (H, "rig_test:digital_meas / scope_test:counter", "works on Dn too; counts crossings of the source's own trigger level (EDGE:LEVel? <src>) - every one: crosstalk from a square next to it raised a 138 Hz sine to 666-817 Hz, HFReject gives 138.13 Hz; a level outside the signal answers 9.9E37 within 0.5 s, no hang (GPIB 2026-12-06; the hang is NORMal sweep without triggers, refused by check_data_ready) - measure says why (counter_check) and warns when COUNter and FREQuency disagree"),
    ":MEASure:XMAX": (H, "scope_test:measure / fft --peak", "on an FFT: frequency of the strongest point (display grid); :MEASure:VMAX? FUNCtion = its level, within 0.1 dB of the time-domain rms of DAC sines (finer than the 8-bit trace)"),
    ":MEASure:VAVerage": (H, "scope_test:channel / measure", "QUIRK: on a periodic signal 1-13 % of the records give a value over a wrong interval (DAC sine 0.86 V mean -> 0.48 V), whatever the trigger, sweep or coupling; the data are right and a re-query repeats it - take the median of several records (measure --median N / measure_median)"),
    ":MEASure:VRMS": (H, "scope_test:measure", "RMS(dc), DC included; same wrong-interval quirk as VAVerage (0.54 instead of 1.03 V in the same records)"),
    # root
    ":ACTivity": (H, "rig_test:map", "read once to flush old edges"), ":AER": (H, "scope_test:status / acquire_single", "event latch = the reliable armed signal (:OPER? bit 5 lasts ~0.1 s); a running scope re-arms all the time - :STOP before clearing it; :TER? read at the arming instant sometimes says +1 with nothing triggered (alone or compound)"),
    ":AUToscale": (H, "scope_test:setup", ""), ":BLANk": (H, "scope_test:display", ""),
    ":CDISplay": (H, "scope_test:trace", ""), ":DIGitize": (H, "scope_test:setup", "blocks the link without a trigger"),
    ":MERGe": (H, "scope_test:trace", "copies the DISPLAY into the pixel memory; the scope encodes the copy itself, so the memory can hold more than one transfer "
                 "(33198 B measured) and repeated merges accumulate - the route for a picture or a trace too big for one 2048-byte transfer"),
    ":OPEE": (H, "scope_test:status", ""), ":OPER": (H, "acquire_single", ""),
    ":OVLenable": ("cfg", "scope_test:config", "answers; 50-ohm overload exists only on the 54640"),
    ":OVLRegister": ("cfg", "scope_test:config", "always 0 here"),
    ":PRINt": (H, "scope_test:print", "PRINt? BMP 180 kB/38 s; :PRINt to floppy"),
    ":RUN": (H, "many", ""), ":SERial": (H, "scope_test:system", ""), ":SINGle": (H, "acquire_single", ""),
    ":STATus": (H, "scope_test:display", "used by check_data_ready: undisplayed CHANn/FUNC is refused before a data read"), ":STOP": (H, "many", ""), ":TER": (H, "acquire_single / scope_test:counter", "check_data_ready reads it once to drop a stale latch, then needs a fresh trigger before a data or :MEASure query in NORMal sweep"),
    ":VIEW": (H, "scope_test:display / trace", ""),
    # SYSTem
    ":SYSTem:DATE": (H, "clock", ""), ":SYSTem:DSP": (H, "message / scope_test:system", "the command only; DEVIATION: the query (last on-screen advisory per the Programmer's Guide) is -113 on A.02.31"), ":SYSTem:ERRor": (H, "errors", ""),
    ":SYSTem:LOCK": (H, "scope_test:system", ""), ":SYSTem:SETup": (H, "scope_test:setup", "restores raw and .SCP setups; setups the scope saved to floppy loaded without errors"),
    ":SYSTem:TIME": (H, "clock", ""),
    # TIMebase
    ":TIMebase:MODE": (H, "scope_test:timebase", "MAIN/WINDow/ROLL (>= 500 ms/div); DEVIATION: waveform preamble/data also answer outside MAIN (WINDow returns the zoom window's data, XY and ROLL the main record); XY verified with DAC circle (cos/sin), 0/180 deg diagonals and a streamed vector video; timebase off in XY (SCALe -> -222), display keeps only ~20-60 ms; Z axis = EXT > 1.4 V blanks the trace (whole / half circle in step with the DACs); WINDow measurements: VMAX/VMIN/VPP/X at Max from the window, VAVerage/VRMS/FREQuency without a full period in it from the main record (scope_test:zoom)"),
    # WAVeform
    ":WAVeform:FORMat": (H, "scope_test:waveform / capture", "WORD keeps the 12 bits of averaged/high-res data (BYTE truncates; capture switches by itself); the preamble y scaling differs between BYTE and WORD - re-read it after switching"),
    ":WAVeform:PREamble": (H, "scope_test:waveform / capture", "type 0 NORMal / 1 PEAK (min, max pairs) / 2 AVERage; a mixed channel + pod MAXimum record has equal points, xinc and xorigin"),
    # TRIGger misc
    ":TRIGger: HFReject": (H, "scope_test:trigger", "50 kHz low-pass: removes wrong-slope triggers on DAC code steps (20 -> 0 of 20); also keeps the counter from counting crosstalk and DAC steps (scope_test:counter)"), ":TRIGger:HOLDoff": (H, "rig_test:holdoff", "first pulse of a burst"),
    ":TRIGger: NREJect": (H, "scope_test:trigger", "hysteresis: wrong-slope triggers on DAC steps 6-8 -> 0-1 of 20 on a quiet rig, 13 -> 9 with more noise; trigger point moves 10-40 mV"), ":TRIGger: SWEep": (H, "many", "AUTO / NORMal; AUTLevel accepted and read back"),
    ":TRIGger:MODE": (H, "rig_test", "USB not supported by FW A.02.31"),
    ":TRIGger:[EDGE:]COUPling": (H, "scope_test:trigger", "AC: level counts from the mean; LFReject = same filter as REJect LFReject (REJ OFF afterwards switches it off)"),
    ":TRIGger:[EDGE:]REJect": (H, "scope_test:trigger / rig_test:ext", "sine 140 Hz/20 kHz/300 kHz: HFR fires 1/1/0, LFR (50 kHz high-pass, level from the mean) 0/0/1; HFR blocks a 300 kHz square on EXT"),
    ":TRIGger:[EDGE:]LEVel": (H, "scope_test:trigger / rig_test:ext / analog_src", "accuracy within 60 mV on CH1; `<level>,CHANn` sets another channel's level without changing the source - the thresholds of serial/pattern triggers on CH1/CH2; the query takes a source too (CHANnel2, DIGital0 = pod threshold, EXTernal)"),
    ":TRIGger:GLITch:LEVel": (H, "scope_test:trigger", "analog source; catches the ~200 ns DAC spike on CH1"),
    ":TRIGger:IIC:TRIGger:QUALifier": (H, "rig_test:i2c_ext", "EEPROM: every read byte compared"),
    ":TRIGger:IIC:TRIGger[:TYPE]": (H, "rig_test:i2c / i2c_ext", "EEPROM type must be READE (-224 for READEeprom)"),
    ":TRIGger:SPI:CLOCk:TIMeout": (H, "rig_test:spi_timeout", ""),
    ":TRIGger:SPI:FRAMing": (H, "rig_test", "NOTChipselect exceeds 12 chars - use NOTC"),
    ":TRIGger:SPI:PATTern:DATA": (H, "rig_test:spi", "first N bits after CS, first bit = pattern LSB"),
}
PREFIX = [
    (":MEASure:", (H, "measure / manual / rig_test", "")),
    (":TIMebase:", (H, "many / manual", "")),
    (":WAVeform:", (H, "scope_test:waveform / capture", "")),
    (":EXTernal:PROTection", ("cfg", "scope_test:config", "answers NORM; nothing to trip")),
    (":EXTernal:BWLimit", (H, "scope_test:external", "compatibility only: 1 -> -220, always reads 0; use HF reject to limit EXT")),
    (":EXTernal:", (H, "rig_test:ext / scope_test:external", "EXT = GPIO4 (1x or 10x, detected by the tests): level, HF reject, AC coupling, both slopes and the XY Z axis (> 1.4 V at the connector blanks) verified; no AutoProbe - set :EXTernal:PROBe; level range +-2 V x probe, clamped beyond (reads back unchanged)")),
    (":TRIGger:CAN:ACKNowledge", ("cfg", "scope_test:config", "accepted; only used by the N2758A module")),
    (":TRIGger:CAN:PATTern", ("cfg", "scope_test:config", "accepted; ID/DATA triggering needs the N2758A (-220)")),
    (":TRIGger:CAN:SAMPlepoint", ("cfg", "scope_test:config", "accepted; only used by the N2758A module")),
    (":TRIGger:CAN:TRIGger", (H, "rig_test:can", "SOF only; IDData/DATA/ERRor -220 without N2758A")),
    (":TRIGger:CAN:", (H, "rig_test:can", "")),
    (":TRIGger:DURation:", (H, "rig_test:duration / analog_src", "also with CHAN1 in the pattern")),
    (":TRIGger:[EDGE:]", (H, "rig_test / scope_test", "")),
    (":TRIGger:GLITch:", (H, "rig_test:glitch / pulse_width", "fires at the end of the pulse; LESS/GREater bisection measures 25 ns pulses within 1 ns")),
    (":TRIGger:IIC:", (H, "rig_test:i2c / i2c_ext / analog_src", "also with SCL/SDA on CH1/CH2")),
    (":TRIGger:LIN:", (H, "rig_test:lin / analog_src", "sync break only; also on CH1")),
    (":TRIGger:SEQuence:", (H, "rig_test:sequence", "edge count restarts on every FIND")),
    (":TRIGger:SPI:", (H, "rig_test:spi / analog_src", "also clock/MOSI on CH1/CH2 with CS on D14")),
    (":TRIGger:PATTern", (H, "rig_test:pattern / analog_src", "always send the edge part; analog bits (CHAN1/CHAN2 vs their trigger levels) verified")),
    (":TRIGger:TV:", (H, "scope_test:tv", "PAL + NTSC sync from RMT: FIELD1/2 pick the right field, LINEField1/2 line N exact to 0.02 line, ALLLines on every sync pulse")),
    (":TRIGger:USB:", (NA, "", "not supported by FW A.02.31 (-310)")),
    (":MARKer:", (H, "markers", "")),
]

out = []
for c in cmds:
    if c["core"] == "Obsolete":
        continue
    name = c["name"].split(" <")[0].split(" (")[0]
    st = C.get(name)
    if st is None:
        st = next((v for p, v in PREFIX if name.startswith(p)), None)
    if st is None:
        st = ("todo", "", "")
    out.append({"name": name, "core": c["core"], "status": st[0], "test": st[1], "note": st[2]})

json.dump(out, open(f"{SKILL}/coverage.json", "w", encoding="utf-8", newline="\n"), indent=1, ensure_ascii=False)
from collections import Counter
print(Counter(x["status"] for x in out))
for x in out:
    if x["status"] != "hw":
        print(f"  {x['status']:4s} {x['name']:36s} {x['note']}")
