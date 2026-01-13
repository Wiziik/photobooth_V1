# Raspberry Pi Composite Photobooth (Python 3)

A composite/analog-friendly photobooth app for **Raspberry Pi 4B** that:
- shows a fullscreen live preview on the Pi’s composite display (PAL/NTSC)
- triggers from an **Arduino Leonardo** sending **MIDI Note 60 (Middle C)** (`note_on` with velocity > 0)
- plays `countdown.wav` during a 3–2–1 countdown
- captures a frame and saves it to disk

## Files
- `photobooth.py` — main app
- `requirements.txt` — Python deps
- `config.sample.ini` — optional config example
- `countdown.wav` — you provide this file (put next to `photobooth.py` or point via `--countdown-wav`)

---

## Install (Raspberry Pi OS)

### System packages (recommended)
```bash
sudo apt update
sudo apt install -y python3 python3-venv python3-pip \
  libsdl2-dev libsdl2-image-dev libsdl2-mixer-dev libsdl2-ttf-dev \
  libatlas-base-dev libjpeg-dev libtiff5-dev libopenjp2-7
```

> If `opencv-python` wheels are heavy on your Pi, consider using Debian packages:
> `sudo apt install -y python3-opencv` and remove `opencv-python` from `requirements.txt`.

### Python venv
```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -U pip wheel
pip install -r requirements.txt
```

---

## Verify composite display is active

```bash
ls -1 /sys/class/drm
cat /sys/class/drm/*/status
# Look for "connected" on the composite connector (often card*-Composite-1)
```

---

## Running under X11 (DISPLAY=:0)

```bash
cd /path/to/photobooth_app
source .venv/bin/activate
DISPLAY=:0 XAUTHORITY=/home/pi/.Xauthority python3 photobooth.py
```

Common flags:
```bash
python3 photobooth.py --fullscreen --width 640 --height 480
python3 photobooth.py --pal-safe-mode
python3 photobooth.py --preview-fit crop
```

### MIDI ports
List:
```bash
python3 photobooth.py --list-midi
```

Select explicitly:
```bash
python3 photobooth.py --midi-port "Leonardo"
```

If you don’t pass `--midi-port`, the app auto-picks the first input containing `"Leonardo"` (case-insensitive),
otherwise it falls back to the first available port.

---

## Running without a desktop (SDL on KMS/DRM)

Depending on your OS image, SDL can render directly via KMS/DRM.

Examples (set in shell; don’t hardcode in the app):
```bash
export SDL_VIDEODRIVER=kmsdrm
export SDL_AUDIODRIVER=alsa
# optional if you have multiple DRM devices
export SDL_VIDEO_KMSDRM_DEVICE=/dev/dri/card1

python3 photobooth.py --fullscreen --width 720 --height 576
```

If you see a black screen, try:
- running under X11
- `SDL_VIDEODRIVER=fbcon` (older setups)
- confirming the composite connector is actually connected

---

## Tips to force a safe low resolution

```bash
python3 photobooth.py --width 640 --height 480
# or:
python3 photobooth.py --pal-safe-mode   # defaults to 720x576 if width/height not provided
```

> This sets the app surface size. The real composite mode (PAL/NTSC) is configured in boot/DRM settings.

---

## Output
Photos are saved to `./photos` by default:
- `photo_YYYYMMDD_HHMMSS_micro.jpg`
- `latest.jpg` is updated each capture

```bash
python3 photobooth.py --output-dir /home/pi/photos
```

---

## Troubleshooting quick checks

Camera:
```bash
ls -l /dev/video*
v4l2-ctl --list-devices  # install v4l-utils if needed
```

MIDI:
```bash
python3 photobooth.py --list-midi
```

Logs:
```bash
tail -n 200 /tmp/photobooth.log
```
