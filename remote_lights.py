"""Bluetooth TV remote -> Tuya lamp.

Guide toggles "lights mode". In lights mode the remote is grabbed so the TV
doesn't see the keys: Up/Down change brightness, OK switches between colour and
white light, Left/Right step the colour (or warmth in white mode), Power turns
the lamp off and on, Mute turns the plug off and on.
Uses the lamp and plug entries from lights.json (shared with the alarm clock).
"""
import fcntl
import json
import math
import os
import select
import struct
import subprocess
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import tinytuya

import lights

CONFIG_FILE = Path(__file__).resolve().parent / "lights.json"
REMOTE_NAME = os.environ["REMOTE_NAME"]  # Bluetooth input device name prefix, set in alarm-clock.env
LAMP_ID = "lamp"
PLUG_ID = "plug"
FEEDBACK_WAV = Path(__file__).resolve().parent / "lights_mode_beep.wav"

EV_KEY = 1
KEY_UP, KEY_LEFT, KEY_RIGHT, KEY_DOWN = 103, 105, 106, 108
KEY_MUTE = 113
KEY_ENTER = 28  # the remote's OK button (remapped by udev hwdb)
KEY_F24 = 194  # the remote's Power button, remapped by udev hwdb so it can't shut down the Pi
KEY_PROGRAM = 362  # the remote's Guide button
EVIOCGRAB = 0x40044590
INPUT_EVENT = struct.Struct("llHHi")

BRIGHT_MIN, BRIGHT_MAX, BRIGHT_STEP = 10, 1000, 100  # Tuya brightness scale
HUE_STEP = 30
WARMTH_STEP = 100  # Tuya colour temperature: 0 = warmest, 1000 = coldest
TUYA_VERSIONS = (3.5, 3.4, 3.3, 3.1)


class Lamp:
    def __init__(self, cfg):
        self.cfg = cfg
        self.version = cfg.get("version")
        self.on = False
        self.brightness = BRIGHT_MAX
        self.hue = 0
        self.temperature = 500
        self.colour_mode = False

    def _call(self, action):
        versions = [self.version] if self.version else TUYA_VERSIONS
        result = None
        for v in versions:
            d = tinytuya.BulbDevice(self.cfg["device_id"], self.cfg["ip"], self.cfg["local_key"],
                                    version=v, connection_timeout=3)
            d.set_socketRetryLimit(1)
            try:
                result = action(d)
            finally:
                d.close()
            if not (result and "Error" in result):
                self.version = v
                return result
        raise RuntimeError(f"lamp: {result.get('Error')}")

    def sync(self):
        dps = self._call(lambda d: d.status())["dps"]
        self.on = bool(dps.get("20"))
        self.temperature = dps.get("23", self.temperature)
        self.colour_mode = dps.get("21") == "colour"
        if self.colour_mode and len(dps.get("24", "")) == 12:
            self.hue = int(dps["24"][0:4], 16)
            self.brightness = int(dps["24"][8:12], 16)
        else:
            self.brightness = dps.get("22", self.brightness)

    def _colour_hex(self):
        return f"{self.hue:04x}{1000:04x}{self.brightness:04x}"

    def _apply(self):
        self.on = True
        if self.colour_mode:
            dps = {"20": True, "21": "colour", "24": self._colour_hex()}
        else:
            dps = {"20": True, "21": "white", "22": self.brightness, "23": self.temperature}
        self._call(lambda d: d.set_multiple_values(dps))

    def toggle_power(self):
        if self.on:
            self.on = False
            self._call(lambda d: d.set_multiple_values({"20": False}))
        else:
            self._apply()

    def toggle_colour_mode(self):
        self.colour_mode = not self.colour_mode
        self._apply()

    def change_brightness(self, step):
        self.brightness = max(BRIGHT_MIN, min(BRIGHT_MAX, self.brightness + step))
        self._apply()

    def change_shade(self, direction):
        """Right/Left: next/previous colour in colour mode, colder/warmer in white mode."""
        if self.colour_mode:
            self.hue = (self.hue + direction * HUE_STEP) % 360
        else:
            self.temperature = max(0, min(1000, self.temperature + direction * WARMTH_STEP))
        self._apply()


def toggle_plug():
    print("plug:", lights.toggle(PLUG_ID), flush=True)


LIGHTS_MODE_ACTIONS = {
    KEY_MUTE: lambda lamp: toggle_plug(),
    KEY_ENTER: lambda lamp: lamp.toggle_colour_mode(),
    KEY_F24: lambda lamp: lamp.toggle_power(),
    KEY_UP: lambda lamp: lamp.change_brightness(BRIGHT_STEP),
    KEY_DOWN: lambda lamp: lamp.change_brightness(-BRIGHT_STEP),
    KEY_RIGHT: lambda lamp: lamp.change_shade(1),
    KEY_LEFT: lambda lamp: lamp.change_shade(-1),
}


def write_beep(path, freq=880, seconds=0.12, rate=22050):
    frames = b"".join(
        struct.pack("<h", int(12000 * math.sin(2 * math.pi * freq * i / rate)))
        for i in range(int(rate * seconds))
    )
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(frames)


def find_remote_nodes():
    nodes = []
    for d in Path("/sys/class/input").glob("event*"):
        try:
            if (d / "device/name").read_text().startswith(REMOTE_NAME):
                nodes.append(f"/dev/input/{d.name}")
        except OSError:
            pass
    return nodes


def set_grab(fds, grab):
    for fd in fds:
        try:
            fcntl.ioctl(fd, EVIOCGRAB, 1 if grab else 0)
        except OSError:
            pass


def close_all(fds):
    for fd in fds:
        os.close(fd)
    fds.clear()


def key_presses(data):
    for offset in range(0, len(data) - INPUT_EVENT.size + 1, INPUT_EVENT.size):
        _, _, ev_type, code, value = INPUT_EVENT.unpack_from(data, offset)
        if ev_type == EV_KEY and value == 1:
            yield code


def run_lamp_action(lamp, action):
    try:
        action(lamp)
        print(f"on={lamp.on} colour={lamp.colour_mode} brightness={lamp.brightness} "
              f"hue={lamp.hue} temperature={lamp.temperature}", flush=True)
    except Exception as e:
        print("error:", e, flush=True)


def main():
    cfg = next(l for l in json.loads(CONFIG_FILE.read_text())["lights"] if l["id"] == LAMP_ID)
    lamp = Lamp(cfg)
    lights.load()
    if not FEEDBACK_WAV.exists():
        write_beep(FEEDBACK_WAV)
    lights_mode = False
    fds = []
    # Lamp calls can take ~12 s when the lamp is offline; run them off the key
    # loop so Guide always responds, and drop presses while a call is running.
    lamp_worker = ThreadPoolExecutor(max_workers=1)
    lamp_call = None

    while True:
        if not fds:
            # The remote drops its Bluetooth link when idle, so its input nodes come and go.
            for node in find_remote_nodes():
                try:
                    fds.append(os.open(node, os.O_RDONLY | os.O_NONBLOCK))
                except OSError:
                    pass
            if not fds:
                time.sleep(2)
                continue
            set_grab(fds, lights_mode)

        ready, _, _ = select.select(fds, [], [], 5)
        for fd in ready:
            try:
                data = os.read(fd, INPUT_EVENT.size * 64)
            except BlockingIOError:
                continue
            except OSError:
                close_all(fds)
                break
            for code in key_presses(data):
                if code == KEY_PROGRAM:
                    lights_mode = not lights_mode
                    set_grab(fds, lights_mode)
                    subprocess.Popen(["aplay", "-q", str(FEEDBACK_WAV)])
                    print("lights mode", "on" if lights_mode else "off", flush=True)
                    action = Lamp.sync if lights_mode else None
                else:
                    action = LIGHTS_MODE_ACTIONS.get(code) if lights_mode else None
                if action is None:
                    continue
                if lamp_call and not lamp_call.done():
                    print("lamp busy, press ignored", flush=True)
                    continue
                lamp_call = lamp_worker.submit(run_lamp_action, lamp, action)


if __name__ == "__main__":
    main()
