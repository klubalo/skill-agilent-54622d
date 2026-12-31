# Changelog

## 0.1.0 - unreleased

First public version.

- `scope.py`: connection over RS-232 (Windows, Linux) or GPIB through an NI GPIB-USB-HS adapter with an own pyusb
  driver (`gpib_usb.py`, no NI-488.2 needed); `find`, `config`, SCPI `send`, error queue.
- Measurements, counter, waveforms of analog and digital channels to CSV, single-shot capture, FFT and math, long-term
  monitoring, screenshots to PNG, setup save/restore (also `.SCP` files), labels and on-screen messages.
- Pixel memories: pictures and saved traces written back to the scope's display (`pmem.py`).
- Offline analysis (`analyze.py`) and decoders for UART, LIN, SPI, I2C and CAN (`decode.py`).
- `gpib488.py` and `compat/`: NI-488.2 and linux-gpib style Python APIs over the same driver.
- `cmds.py`: index of all 260 commands with syntax, own descriptions and how each behaved on real hardware.
- `testbench/`: hardware tests and a benchmark with an ESP32 signal generator; XY player.
