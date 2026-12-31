# XY test data (bring your own)

Put stereo audio files for the XY player here (left = X, right = Y); git
ignores `*.flac`, `*.wav` and `*.mp3` in this folder. None is included.

Tested with "Bad Apple!!" as an XY vector video (48 kHz stereo, 1600 points
per frame at 30 fps, 219 s) from the releases of
github.com/yeonzi/badappe_oscilloscope - its licence applies to that file.

Play a file through the ESP32 rig (needs ffmpeg/ffprobe on PATH):

    python3 ../xy_stream.py your_file.flac --fps 30 --flip-y --scope --upload

`--fps 30` for a 30 fps video; `--flip-y` when the file's Y points down like
image rows (Bad Apple does). `--esp /dev/ttyUSB0` (or `ESP_TESTBENCH_PORT`) on
Linux; the scope port comes from the skill config.
