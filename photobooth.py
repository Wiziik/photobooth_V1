#!/usr/bin/env python3
"""
photobooth.py - Raspberry Pi Photobooth (Composite-friendly)

Features
- Fullscreen (pygame/SDL) UI suitable for analog/composite low-res displays
- USB camera preview + capture via OpenCV (cv2.VideoCapture)
- MIDI trigger via Arduino Leonardo: NOTE ON 60 (velocity > 0) => button press
- Debounce: ignores repeats within 250ms; ignores Note Off
- Countdown overlay (3..2..1) while playing countdown.wav (non-blocking)
- Saves captured photos with timestamp, and updates latest.jpg
- Robust: retries camera and MIDI reconnect, graceful shutdown, logging

Tested assumptions
- Raspberry Pi OS (Bullseye/Bookworm), Python 3
- Composite video configured at OS level (DRM/KMS / framebuffer)
"""

from __future__ import annotations

import argparse
import configparser
import dataclasses
import datetime as _dt
import logging
import queue
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

import cv2
import numpy as np
import pygame
import mido


# -----------------------------
# Logging
# -----------------------------

LOG_PATH = "/tmp/photobooth.log"


def setup_logging() -> None:
    logger = logging.getLogger()
    logger.setLevel(logging.INFO)

    fmt = logging.Formatter("%(asctime)s %(levelname)s: %(message)s")

    fh = logging.FileHandler(LOG_PATH, mode="a", encoding="utf-8")
    fh.setFormatter(fmt)
    fh.setLevel(logging.INFO)

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    sh.setLevel(logging.INFO)

    logger.addHandler(fh)
    logger.addHandler(sh)

    logging.info("Logging to %s", LOG_PATH)


# -----------------------------
# Config (optional INI)
# -----------------------------

def load_ini_config(path: Optional[str]) -> dict:
    """Optional INI parser. CLI flags always override."""
    if not path:
        return {}

    p = Path(path)
    if not p.exists():
        logging.warning("Config file not found: %s", p)
        return {}

    cfg = configparser.ConfigParser()
    cfg.read(p, encoding="utf-8")

    out = {}
    if cfg.has_section("photobooth"):
        sec = cfg["photobooth"]
        out["midi_port"] = sec.get("midi_port", fallback=None)
        out["camera_index"] = sec.getint("camera_index", fallback=-1)
        out["width"] = sec.getint("width", fallback=0)
        out["height"] = sec.getint("height", fallback=0)
        out["fullscreen"] = sec.getboolean("fullscreen", fallback=True)
        out["countdown_seconds"] = sec.getint("countdown_seconds", fallback=3)
        out["output_dir"] = sec.get("output_dir", fallback=None)
        out["countdown_wav"] = sec.get("countdown_wav", fallback="countdown.wav")
        out["pal_safe_mode"] = sec.getboolean("pal_safe_mode", fallback=False)
        out["preview_fit"] = sec.get("preview_fit", fallback="letterbox")
    return out


# -----------------------------
# Utility: scaling / cropping
# -----------------------------

def letterbox_fit(src_w: int, src_h: int, dst_w: int, dst_h: int) -> Tuple[int, int, int, int]:
    """Return a rect (x,y,w,h) that fits src into dst without distortion (letterbox)."""
    if src_w <= 0 or src_h <= 0 or dst_w <= 0 or dst_h <= 0:
        return (0, 0, dst_w, dst_h)
    src_aspect = src_w / src_h
    dst_aspect = dst_w / dst_h
    if src_aspect > dst_aspect:
        w = dst_w
        h = int(dst_w / src_aspect)
    else:
        h = dst_h
        w = int(dst_h * src_aspect)
    x = (dst_w - w) // 2
    y = (dst_h - h) // 2
    return (x, y, w, h)


def center_crop_to_aspect(frame_bgr: np.ndarray, target_w: int, target_h: int) -> np.ndarray:
    """Center-crop frame to match target aspect ratio (for 'fill' preview)."""
    if frame_bgr is None or frame_bgr.size == 0:
        return frame_bgr
    h, w = frame_bgr.shape[:2]
    if target_w <= 0 or target_h <= 0:
        return frame_bgr
    target_aspect = target_w / target_h
    src_aspect = w / h
    if abs(src_aspect - target_aspect) < 1e-3:
        return frame_bgr

    if src_aspect > target_aspect:
        new_w = int(h * target_aspect)
        x0 = max(0, (w - new_w) // 2)
        return frame_bgr[:, x0:x0 + new_w]
    else:
        new_h = int(w / target_aspect)
        y0 = max(0, (h - new_h) // 2)
        return frame_bgr[y0:y0 + new_h, :]


# -----------------------------
# MIDI input thread with auto-reconnect
# -----------------------------

@dataclasses.dataclass
class MidiConfig:
    port_name: Optional[str] = None
    auto_match_substring: str = "Leonardo"
    note: int = 60
    debounce_ms: int = 250
    reconnect_seconds: float = 3.0


class MidiListener(threading.Thread):
    """Reads MIDI messages and emits 'PRESS' events into a queue. Auto-reconnects."""

    def __init__(self, cfg: MidiConfig, event_q: "queue.Queue[str]", stop_evt: threading.Event):
        super().__init__(daemon=True)
        self.cfg = cfg
        self.event_q = event_q
        self.stop_evt = stop_evt
        self._last_press_ts = 0.0
        self._inport = None
        self.connected_name: Optional[str] = None

    @staticmethod
    def list_ports() -> list[str]:
        try:
            return mido.get_input_names()
        except Exception:
            return []

    def _pick_port(self) -> Optional[str]:
        names = self.list_ports()
        if not names:
            return None

        if self.cfg.port_name:
            for n in names:
                if n == self.cfg.port_name:
                    return n
            for n in names:
                if self.cfg.port_name.lower() in n.lower():
                    return n
            return None

        for n in names:
            if self.cfg.auto_match_substring.lower() in n.lower():
                return n
        return names[0] if names else None

    def _close(self) -> None:
        if self._inport is not None:
            try:
                self._inport.close()
            except Exception:
                pass
        self._inport = None
        self.connected_name = None

    def _connect(self) -> bool:
        name = self._pick_port()
        if not name:
            self._close()
            return False
        try:
            self._inport = mido.open_input(name)
            self.connected_name = name
            logging.info("MIDI connected: %s", name)
            return True
        except Exception as e:
            logging.warning("Failed to open MIDI input '%s': %s", name, e)
            self._close()
            return False

    def run(self) -> None:
        logging.info("MIDI listener starting. Desired port: %s", self.cfg.port_name or f"(auto: {self.cfg.auto_match_substring})")
        while not self.stop_evt.is_set():
            if self._inport is None:
                self._connect()
                if self._inport is None:
                    time.sleep(self.cfg.reconnect_seconds)
                    continue

            try:
                for msg in self._inport.iter_pending():
                    self._handle_msg(msg)
                time.sleep(0.01)
            except (IOError, OSError) as e:
                logging.warning("MIDI disconnected (%s). Reconnecting...", e)
                self._close()
                time.sleep(self.cfg.reconnect_seconds)
            except Exception as e:
                logging.exception("MIDI error: %s", e)
                self._close()
                time.sleep(self.cfg.reconnect_seconds)

        self._close()
        logging.info("MIDI listener stopped.")

    def _handle_msg(self, msg) -> None:
        if msg.type != "note_on":
            return
        if getattr(msg, "note", None) != self.cfg.note:
            return
        vel = int(getattr(msg, "velocity", 0) or 0)
        if vel <= 0:
            return  # ignore note_off / vel=0
        now = time.monotonic()
        if (now - self._last_press_ts) * 1000.0 < self.cfg.debounce_ms:
            return
        self._last_press_ts = now
        try:
            self.event_q.put_nowait("PRESS")
        except queue.Full:
            pass


# -----------------------------
# Camera wrapper with retry + frame cache
# -----------------------------

@dataclasses.dataclass
class CameraConfig:
    index: int = -1
    width: int = 1280
    height: int = 720
    fps: int = 30
    retry_seconds: float = 2.0
    backend: int = cv2.CAP_V4L2


class Camera:
    def __init__(self, cfg: CameraConfig):
        self.cfg = cfg
        self.cap: Optional[cv2.VideoCapture] = None
        self.last_good_frame: Optional[np.ndarray] = None
        self.last_frame_ts: float = 0.0
        self.current_index: Optional[int] = None
        self._last_retry_ts = 0.0

    def _candidate_indices(self) -> list[int]:
        if self.cfg.index >= 0:
            return [self.cfg.index]
        return list(range(0, 6))

    def open(self) -> bool:
        self.release()
        for idx in self._candidate_indices():
            cap = cv2.VideoCapture(idx, self.cfg.backend)
            if not cap.isOpened():
                cap.release()
                continue

            cap.set(cv2.CAP_PROP_FRAME_WIDTH, float(self.cfg.width))
            cap.set(cv2.CAP_PROP_FRAME_HEIGHT, float(self.cfg.height))
            cap.set(cv2.CAP_PROP_FPS, float(self.cfg.fps))
            cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)

            ok, frame = cap.read()
            if ok and frame is not None and frame.size > 0:
                self.cap = cap
                self.current_index = idx
                self.last_good_frame = frame
                self.last_frame_ts = time.monotonic()
                logging.info("Camera opened on index %s (requested %sx%s @%sfps)", idx, self.cfg.width, self.cfg.height, self.cfg.fps)
                return True

            cap.release()

        self.cap = None
        self.current_index = None
        logging.warning("Camera open failed.")
        return False

    def release(self) -> None:
        if self.cap is not None:
            try:
                self.cap.release()
            except Exception:
                pass
        self.cap = None
        self.current_index = None

    def read(self) -> Tuple[bool, Optional[np.ndarray]]:
        if self.cap is None:
            return False, None
        ok, frame = self.cap.read()
        if ok and frame is not None and frame.size > 0:
            self.last_good_frame = frame
            self.last_frame_ts = time.monotonic()
            return True, frame
        return False, None

    def flush_frames(self, n: int = 5) -> None:
        if self.cap is None:
            return
        for _ in range(max(0, n)):
            self.cap.grab()

    def is_stale(self, max_age_s: float = 2.0) -> bool:
        if self.last_good_frame is None:
            return True
        return (time.monotonic() - self.last_frame_ts) > max_age_s

    def maybe_retry_open(self) -> bool:
        now = time.monotonic()
        if (now - self._last_retry_ts) < self.cfg.retry_seconds:
            return False
        self._last_retry_ts = now
        return self.open()


# -----------------------------
# App state machine
# -----------------------------

class State:
    IDLE = "IDLE"
    COUNTDOWN = "COUNTDOWN"
    CAPTURE = "CAPTURE"
    REVIEW = "REVIEW"
    ERROR = "ERROR"


@dataclasses.dataclass
class AppConfig:
    width: int = 640
    height: int = 480
    fullscreen: bool = True
    countdown_seconds: int = 3
    output_dir: str = "./photos"
    latest_filename: str = "latest.jpg"
    countdown_wav: str = "countdown.wav"
    midi_port: Optional[str] = None
    camera_index: int = -1
    preview_fit: str = "letterbox"  # or "crop"
    pal_safe_mode: bool = False


class PhotoboothApp:
    def __init__(self, cfg: AppConfig):
        self.cfg = cfg
        self.stop_evt = threading.Event()
        self.midi_q: "queue.Queue[str]" = queue.Queue(maxsize=50)

        self.midi = MidiListener(MidiConfig(port_name=cfg.midi_port), self.midi_q, self.stop_evt)
        self.camera = Camera(CameraConfig(index=cfg.camera_index))

        self.state = State.IDLE
        self.state_enter_ts = time.monotonic()
        self.countdown_start_ts = 0.0
        self.captured_frame_bgr: Optional[np.ndarray] = None
        self.saved_path: Optional[Path] = None
        self.last_error_text: Optional[str] = None

        self.screen = None
        self.clock = None
        self.font_big = None
        self.font_small = None

        self._init_pygame()
        self._init_audio()

        self.out_dir = Path(self.cfg.output_dir).expanduser().resolve()
        self.out_dir.mkdir(parents=True, exist_ok=True)

    def _init_pygame(self) -> None:
        pygame.init()
        pygame.display.init()
        pygame.font.init()

        flags = pygame.FULLSCREEN if self.cfg.fullscreen else 0
        self.screen = pygame.display.set_mode((self.cfg.width, self.cfg.height), flags)
        pygame.mouse.set_visible(False)
        pygame.display.set_caption("Photobooth")
        self.clock = pygame.time.Clock()

        big_size = max(48, int(self.cfg.height * 0.35))
        small_size = max(22, int(self.cfg.height * 0.07))
        self.font_big = pygame.font.Font(None, big_size)
        self.font_small = pygame.font.Font(None, small_size)

        logging.info("Pygame initialized: %sx%s fullscreen=%s", self.cfg.width, self.cfg.height, self.cfg.fullscreen)

    def _init_audio(self) -> None:
        try:
            pygame.mixer.init(frequency=44100, size=-16, channels=2, buffer=1024)
            logging.info("Audio mixer initialized.")
        except Exception as e:
            logging.warning("Audio mixer init failed: %s", e)

    def shutdown(self) -> None:
        self.stop_evt.set()
        try:
            if self.midi.is_alive():
                self.midi.join(timeout=1.0)
        except Exception:
            pass
        try:
            self.camera.release()
        except Exception:
            pass
        try:
            pygame.mixer.quit()
        except Exception:
            pass
        try:
            pygame.quit()
        except Exception:
            pass
        logging.info("Shutdown complete.")

    # -------- lifecycle --------

    def run(self) -> int:
        self.midi.start()

        if not self.camera.open():
            self._set_error("Camera not found. Retrying...")

        logging.info("Entering main loop.")
        while not self.stop_evt.is_set():
            self._pump_events()
            self._tick_state_machine()
            self._render()
            pygame.display.flip()
            self.clock.tick(30)
        return 0

    def _pump_events(self) -> None:
        for ev in pygame.event.get():
            if ev.type == pygame.QUIT:
                self.stop_evt.set()
            elif ev.type == pygame.KEYDOWN and ev.key == pygame.K_ESCAPE:
                self.stop_evt.set()

    def _consume_midi_press(self) -> bool:
        pressed = False
        try:
            while True:
                msg = self.midi_q.get_nowait()
                if msg == "PRESS":
                    pressed = True
        except queue.Empty:
            pass
        return pressed

    def _set_state(self, new_state: str) -> None:
        self.state = new_state
        self.state_enter_ts = time.monotonic()
        logging.info("STATE -> %s", new_state)

    def _set_error(self, text: str) -> None:
        self.last_error_text = text
        self._set_state(State.ERROR)

    # -------- state machine --------

    def _tick_state_machine(self) -> None:
        now = time.monotonic()

        # Camera retry if missing
        if self.camera.cap is None:
            if self.camera.maybe_retry_open():
                if self.state == State.ERROR and (self.last_error_text or "").lower().startswith("camera"):
                    self._set_state(State.IDLE)
            else:
                if self.state != State.ERROR:
                    self.last_error_text = "Camera not found. Retrying..."

        if self.state == State.IDLE:
            if self._consume_midi_press():
                if self.camera.last_good_frame is None:
                    self._set_error("Camera not ready.")
                else:
                    self.countdown_start_ts = now
                    self._play_countdown()
                    self._set_state(State.COUNTDOWN)

        elif self.state == State.COUNTDOWN:
            if (now - self.countdown_start_ts) >= max(0.1, float(self.cfg.countdown_seconds)):
                self._set_state(State.CAPTURE)

        elif self.state == State.CAPTURE:
            if self.camera.cap is None:
                self._set_error("Camera lost.")
                return
            try:
                self.camera.flush_frames(5)
                ok, frame = self.camera.read()
                if not ok or frame is None:
                    self._set_error("Capture failed. Retrying...")
                    return
                self.captured_frame_bgr = frame.copy()
                self.saved_path = self._save_photo(self.captured_frame_bgr)
                self._set_state(State.REVIEW)
            except Exception as e:
                logging.exception("Capture error: %s", e)
                self._set_error("Capture error.")

        elif self.state == State.REVIEW:
            if (now - self.state_enter_ts) >= 3.0:
                self.captured_frame_bgr = None
                self.saved_path = None
                self._set_state(State.IDLE)

        elif self.state == State.ERROR:
            # allow press to dismiss
            if self._consume_midi_press():
                self._set_state(State.IDLE)
        else:
            self._set_state(State.IDLE)

    # -------- actions --------

    def _play_countdown(self) -> None:
        wav = Path(self.cfg.countdown_wav)
        if not wav.exists():
            logging.warning("Countdown wav not found: %s", wav)
            return
        try:
            if pygame.mixer.get_init():
                pygame.mixer.Sound(str(wav)).play()
        except Exception as e:
            logging.warning("Failed to play countdown wav: %s", e)

    def _save_photo(self, frame_bgr: np.ndarray) -> Path:
        ts = _dt.datetime.now().strftime("%Y%m%d_%H%M%S_%f")
        filename = f"photo_{ts}.jpg"
        out_path = (self.out_dir / filename)

        ok = cv2.imwrite(str(out_path), frame_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
        if not ok:
            raise RuntimeError("cv2.imwrite failed")

        latest = self.out_dir / self.cfg.latest_filename
        try:
            tmp = self.out_dir / (self.cfg.latest_filename + ".tmp")
            cv2.imwrite(str(tmp), frame_bgr, [int(cv2.IMWRITE_JPEG_QUALITY), 92])
            tmp.replace(latest)
        except Exception as e:
            logging.warning("Failed to update latest.jpg: %s", e)

        logging.info("Saved %s", out_path)
        return out_path

    # -------- render --------

    def _render(self) -> None:
        self.screen.fill((0, 0, 0))

        frame_bgr = None
        if self.state in (State.REVIEW, State.CAPTURE) and self.captured_frame_bgr is not None:
            frame_bgr = self.captured_frame_bgr
        else:
            ok, f = self.camera.read()
            if ok and f is not None:
                frame_bgr = f
            elif self.camera.last_good_frame is not None:
                frame_bgr = self.camera.last_good_frame

        if frame_bgr is not None:
            self._blit_camera_frame(frame_bgr)
        else:
            self._draw_center_text("NO CAMERA", self.font_big, (255, 255, 255), y_offset=-20)

        if self.state == State.IDLE:
            self._draw_bottom_bar("Press Button (MIDI Note 60)", good=True)
        elif self.state == State.COUNTDOWN:
            remaining = self._countdown_remaining()
            self._draw_countdown(remaining)
        elif self.state == State.REVIEW:
            self._draw_bottom_bar("Saved!", good=True)
        elif self.state == State.ERROR:
            self._draw_bottom_bar(self.last_error_text or "Error", good=False)

        self._draw_status_corner()

    def _countdown_remaining(self) -> int:
        elapsed = time.monotonic() - self.countdown_start_ts
        remaining = int(np.ceil(max(0.0, float(self.cfg.countdown_seconds) - elapsed)))
        return max(0, remaining)

    def _blit_camera_frame(self, frame_bgr: np.ndarray) -> None:
        target_w, target_h = self.cfg.width, self.cfg.height
        if self.cfg.preview_fit == "crop":
            frame_bgr = center_crop_to_aspect(frame_bgr, target_w, target_h)

        h, w = frame_bgr.shape[:2]
        frame_rgb = cv2.cvtColor(frame_bgr, cv2.COLOR_BGR2RGB)
        surf = pygame.surfarray.make_surface(np.transpose(frame_rgb, (1, 0, 2)))

        if self.cfg.preview_fit == "letterbox":
            x, y, dw, dh = letterbox_fit(w, h, target_w, target_h)
            surf = pygame.transform.smoothscale(surf, (dw, dh))
            self.screen.blit(surf, (x, y))
        else:
            surf = pygame.transform.smoothscale(surf, (target_w, target_h))
            self.screen.blit(surf, (0, 0))

    def _draw_countdown(self, remaining: int) -> None:
        overlay = pygame.Surface((self.cfg.width, self.cfg.height), pygame.SRCALPHA)
        overlay.fill((0, 0, 0, 140))
        self.screen.blit(overlay, (0, 0))

        digit = str(max(1, remaining)) if remaining > 0 else "1"
        self._draw_center_text(digit, self.font_big, (255, 255, 255), y_offset=-10)

    def _draw_bottom_bar(self, text: str, good: bool = True) -> None:
        bar_h = max(40, int(self.cfg.height * 0.14))
        bar = pygame.Surface((self.cfg.width, bar_h), pygame.SRCALPHA)
        bar.fill((0, 0, 0, 170))
        self.screen.blit(bar, (0, self.cfg.height - bar_h))

        color = (240, 240, 240) if good else (255, 200, 200)
        rendered = self.font_small.render(text, True, color)
        rect = rendered.get_rect(center=(self.cfg.width // 2, self.cfg.height - bar_h // 2))
        self.screen.blit(rendered, rect)

    def _draw_center_text(self, text: str, font, color, y_offset: int = 0) -> None:
        rendered = font.render(text, True, color)
        rect = rendered.get_rect(center=(self.cfg.width // 2, self.cfg.height // 2 + y_offset))
        self.screen.blit(rendered, rect)

    def _draw_status_corner(self) -> None:
        cam = "CAM:OK" if self.camera.cap is not None else "CAM:--"
        ports = MidiListener.list_ports()
        midi = "MIDI:OK" if ports else "MIDI:--"
        txt = f"{cam}  {midi}"
        rendered = self.font_small.render(txt, True, (200, 200, 200))
        rect = rendered.get_rect(topleft=(8, 6))
        bg = pygame.Surface((rect.width + 10, rect.height + 6), pygame.SRCALPHA)
        bg.fill((0, 0, 0, 120))
        self.screen.blit(bg, (rect.x - 5, rect.y - 3))
        self.screen.blit(rendered, rect)


# -----------------------------
# CLI + main
# -----------------------------

def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Raspberry Pi Photobooth (Composite-friendly)")
    p.add_argument("--config", help="Optional INI config file", default=None)

    p.add_argument("--midi-port", default=None,
                   help="MIDI input name (exact or substring). If omitted, auto-picks first containing 'Leonardo'.")
    p.add_argument("--camera-index", type=int, default=-1,
                   help="OpenCV camera index. Default: auto (tries 0..5)")
    p.add_argument("--width", type=int, default=0, help="Display width (pixels). Default: 640 (or 720 if PAL safe).")
    p.add_argument("--height", type=int, default=0, help="Display height (pixels). Default: 480 (or 576 if PAL safe).")
    p.add_argument("--fullscreen", action=argparse.BooleanOptionalAction, default=True,
                   help="Fullscreen mode (default: true)")
    p.add_argument("--countdown-seconds", type=int, default=3, help="Countdown seconds (default: 3)")
    p.add_argument("--output-dir", default="./photos", help="Photo output directory (default: ./photos)")
    p.add_argument("--countdown-wav", default="countdown.wav", help="Countdown wav file (default: countdown.wav)")
    p.add_argument("--preview-fit", choices=["letterbox", "crop"], default="letterbox",
                   help="Preview fit: letterbox (no crop) or crop (fill screen).")
    p.add_argument("--pal-safe-mode", action="store_true",
                   help="If width/height not provided, default to 720x576 (PAL-ish).")
    p.add_argument("--list-midi", action="store_true", help="Print available MIDI input ports and exit.")
    return p


def merge_config(cli: argparse.Namespace, ini: dict) -> AppConfig:
    pal = bool(cli.pal_safe_mode or ini.get("pal_safe_mode", False))
    width = int(cli.width) if int(cli.width) > 0 else int(ini.get("width") or (720 if pal else 640))
    height = int(cli.height) if int(cli.height) > 0 else int(ini.get("height") or (576 if pal else 480))

    midi_port = cli.midi_port if cli.midi_port is not None else ini.get("midi_port")
    cam_index = int(cli.camera_index) if cli.camera_index is not None else int(ini.get("camera_index", -1))
    output_dir = cli.output_dir if cli.output_dir else (ini.get("output_dir") or "./photos")
    countdown_wav = cli.countdown_wav if cli.countdown_wav else ini.get("countdown_wav", "countdown.wav")

    preview_fit = str(cli.preview_fit or ini.get("preview_fit") or "letterbox")

    return AppConfig(
        width=width,
        height=height,
        fullscreen=bool(cli.fullscreen) if cli.fullscreen is not None else bool(ini.get("fullscreen", True)),
        countdown_seconds=int(cli.countdown_seconds) if cli.countdown_seconds else int(ini.get("countdown_seconds", 3)),
        output_dir=output_dir,
        countdown_wav=countdown_wav,
        midi_port=midi_port,
        camera_index=cam_index,
        preview_fit=preview_fit,
        pal_safe_mode=pal,
    )


def install_signal_handlers(stop_evt: threading.Event):
    def _handler(signum, frame):
        logging.info("Signal %s received, shutting down...", signum)
        stop_evt.set()
    signal.signal(signal.SIGINT, _handler)
    signal.signal(signal.SIGTERM, _handler)


def main() -> int:
    setup_logging()
    parser = build_arg_parser()
    args = parser.parse_args()

    if args.list_midi:
        ports = MidiListener.list_ports()
        print("Available MIDI input ports:")
        if not ports:
            print("  (none found)")
        else:
            for p in ports:
                print(f"  - {p}")
        return 0

    ini = load_ini_config(args.config)
    cfg = merge_config(args, ini)

    logging.info("Config: %s", cfg)

    app = PhotoboothApp(cfg)
    install_signal_handlers(app.stop_evt)

    try:
        rc = app.run()
    except Exception as e:
        logging.exception("Fatal error: %s", e)
        rc = 2
    finally:
        app.shutdown()
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
