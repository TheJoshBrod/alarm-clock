from __future__ import annotations

import array
import hmac
import json
import math
import os
import re
import secrets
import socket
import subprocess
import threading
import time
import urllib.request
import uuid
import wave
from datetime import datetime, date, timedelta
try:
    from zoneinfo import ZoneInfo
except ImportError:
    pass
from pathlib import Path
from urllib.parse import urlparse

from flask import Flask, jsonify, redirect, render_template, request, send_from_directory, session, url_for
from werkzeug.utils import secure_filename

from aiy.board import Board, Led

import lights

BASE_DIR = Path(__file__).resolve().parent
AUDIO_DIR = BASE_DIR / "audio"
ALARMS_FILE = BASE_DIR / "alarms.json"
SCHEDULES_FILE = BASE_DIR / "light_schedules.json"
AUDIO_META_FILE = BASE_DIR / "audio_meta.json"
LOCATION_CACHE_FILE = BASE_DIR / "location_cache.json"
WEATHER_CACHE_FILE = BASE_DIR / "weather_cache.json"
SECRET_KEY_FILE = BASE_DIR / "secret_key"
AUDIO_DIR.mkdir(exist_ok=True)

ALSA_MIXER = os.environ.get("ALARM_ALSA_MIXER", "Master")
ALARM_PORT = int(os.environ.get("ALARM_PORT", "8080"))
TONE_FREQ = float(os.environ.get("ALARM_TONE_FREQ", "880"))
TONE_DURATION = float(os.environ.get("ALARM_TONE_DURATION", "1.0"))
TONE_SAMPLE_RATE = int(os.environ.get("ALARM_TONE_SAMPLE_RATE", "44100"))
FADE_START_PCT = int(os.environ.get("ALARM_FADE_START_PCT", "10"))
ALARM_PASSWORD = os.environ.get("ALARM_PASSWORD", "")
ALARM_LAT = os.environ.get("ALARM_LAT", "")
ALARM_LON = os.environ.get("ALARM_LON", "")
ALARM_TZ = os.environ.get("ALARM_TZ", "UTC")


def _load_secret_key() -> bytes:
    if not SECRET_KEY_FILE.exists():
        SECRET_KEY_FILE.write_bytes(secrets.token_bytes(32))
        SECRET_KEY_FILE.chmod(0o600)
    return SECRET_KEY_FILE.read_bytes()


app = Flask(__name__)
app.config.update(
    MAX_CONTENT_LENGTH=32 * 1024 * 1024,
    SECRET_KEY=_load_secret_key(),
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    PERMANENT_SESSION_LIFETIME=timedelta(days=365),
)

_state_lock = threading.Lock()
_alarms = []
_last_fired = {}
_schedules = []

_alarm_active = threading.Event()
_active_proc = None
_active_proc_lock = threading.Lock()

_board = None
_led_lock = threading.Lock()

_original_volume = None

# Auto-generated per-alarm tones, deleted with their alarm (unlike uploaded library files).
_TONE_RE = re.compile(r"^[0-9a-f]{8}\.wav$")


_audio_meta: dict = {}


def load_alarms():
    global _alarms
    if ALARMS_FILE.exists():
        with ALARMS_FILE.open() as f:
            _alarms = json.load(f)
        # Migrate old gradual/gradual_minutes fields to fade_in_seconds/volume.
        changed = False
        for a in _alarms:
            if "snooze_minutes" in a:
                del a["snooze_minutes"]
                changed = True
            if "gradual" in a or "gradual_minutes" in a:
                grad_mins = int(a.pop("gradual_minutes", 10)) if a.pop("gradual", False) else 0
                a.setdefault("fade_in_seconds", grad_mins * 60)
                a.setdefault("volume", 80)
                changed = True
        if changed:
            save_alarms()
    else:
        _alarms = []


def save_alarms():
    tmp = ALARMS_FILE.with_suffix(".tmp")
    with tmp.open("w") as f:
        json.dump(_alarms, f, indent=2)
    tmp.replace(ALARMS_FILE)


def load_schedules():
    global _schedules
    if SCHEDULES_FILE.exists():
        with SCHEDULES_FILE.open() as f:
            _schedules = json.load(f)


def save_schedules():
    tmp = SCHEDULES_FILE.with_suffix(".tmp")
    with tmp.open("w") as f:
        json.dump(_schedules, f, indent=2)
    tmp.replace(SCHEDULES_FILE)


def load_audio_meta():
    global _audio_meta
    if AUDIO_META_FILE.exists():
        with AUDIO_META_FILE.open() as f:
            _audio_meta = json.load(f)
    else:
        _audio_meta = {}


def save_audio_meta():
    tmp = AUDIO_META_FILE.with_suffix(".tmp")
    with tmp.open("w") as f:
        json.dump(_audio_meta, f, indent=2)
    tmp.replace(AUDIO_META_FILE)


def fetch_location() -> dict | None:
    if ALARM_LAT and ALARM_LON:
        return {"lat": float(ALARM_LAT), "lon": float(ALARM_LON), "tz": ALARM_TZ}
    if LOCATION_CACHE_FILE.exists():
        try:
            with LOCATION_CACHE_FILE.open() as f:
                return json.load(f)
        except Exception:
            pass
    try:
        with urllib.request.urlopen("https://ipinfo.io/json", timeout=5) as resp:
            data = json.loads(resp.read())
        lat_str, lon_str = data.get("loc", "0,0").split(",")
        result = {
            "lat": float(lat_str),
            "lon": float(lon_str),
            "tz": data.get("timezone", "UTC"),
        }
        tmp = LOCATION_CACHE_FILE.with_suffix(".tmp")
        with tmp.open("w") as f:
            json.dump(result, f)
        tmp.replace(LOCATION_CACHE_FILE)
        return result
    except Exception as e:
        print(f"Location fetch failed: {e}")
        return None


def compute_astro_data(loc: dict | None) -> dict:
    if loc is None:
        return {}
    
    try:
        from astral import LocationInfo
        from astral.sun import sun
        from astral.moon import moonrise, moonset, phase
        from datetime import datetime, timedelta
        from zoneinfo import ZoneInfo
        import math
        
        tz = ZoneInfo(loc["tz"])
        now = datetime.now(tz)
        location = LocationInfo("here", "", loc["tz"], loc["lat"], loc["lon"])
        
        try:
            s = sun(location.observer, date=now.date(), tzinfo=loc["tz"])
            sunrise = s["sunrise"]
            sunset = s["sunset"]
        except Exception:
            sunrise = sunset = None
            
        next_sunrise = None
        for i in range(2):
            try:
                ns = sun(location.observer, date=now.date() + timedelta(days=i), tzinfo=loc["tz"])["sunrise"]
                if ns > now:
                    next_sunrise = ns
                    break
            except: pass
            
        is_sun_up = False
        if sunrise and sunset and sunrise <= now <= sunset:
            is_sun_up = True
            
        sun_progress = 0
        if is_sun_up:
            total_s = (sunset - sunrise).total_seconds()
            elapsed = (now - sunrise).total_seconds()
            sun_progress = elapsed / total_s if total_s else 0
            
        rises = []
        sets = []
        for i in range(-2, 3):
            d = now.date() + timedelta(days=i)
            try: rises.append(moonrise(location.observer, date=d, tzinfo=loc["tz"]))
            except: pass
            try: sets.append(moonset(location.observer, date=d, tzinfo=loc["tz"]))
            except: pass
            
        rises.sort()
        sets.sort()
        
        passes = []
        for r in rises:
            for s in sets:
                if s > r:
                    passes.append((r, s))
                    break
                    
        current_moon_pass = None
        for p in passes:
            if p[0] <= now <= p[1]:
                current_moon_pass = p
                break
                
        next_moonrise = None
        for r in rises:
            if r > now:
                next_moonrise = r
                break
                
        is_moon_up = current_moon_pass is not None
        moon_progress = 0
        moon_pass_start = None
        moon_pass_end = None
        if is_moon_up:
            moon_pass_start, moon_pass_end = current_moon_pass
            total_m = (moon_pass_end - moon_pass_start).total_seconds()
            elapsed_m = (now - moon_pass_start).total_seconds()
            moon_progress = elapsed_m / total_m if total_m else 0
            
        m_phase_val = phase(now.date())
        val = m_phase_val
        if val < 1.84: 
            moon_emoji, moon_name = "🌑", "New Moon"
        elif val < 5.53: 
            moon_emoji, moon_name = "🌒", "Waxing Crescent"
        elif val < 9.22: 
            moon_emoji, moon_name = "🌓", "First Quarter"
        elif val < 12.91: 
            moon_emoji, moon_name = "🌔", "Waxing Gibbous"
        elif val < 16.61: 
            moon_emoji, moon_name = "🌕", "Full Moon"
        elif val < 20.30: 
            moon_emoji, moon_name = "🌖", "Waning Gibbous"
        elif val < 23.99: 
            moon_emoji, moon_name = "🌗", "Last Quarter"
        elif val < 27.68: 
            moon_emoji, moon_name = "🌘", "Waning Crescent"
        else: 
            moon_emoji, moon_name = "🌑", "New Moon"

        return {
            "is_sun_up": is_sun_up,
            "sun_progress": sun_progress,
            "sunrise_hhmm": sunrise.strftime("%H:%M") if sunrise else "",
            "sunset_hhmm": sunset.strftime("%H:%M") if sunset else "",
            "next_sunrise_hhmm": next_sunrise.strftime("%H:%M") if next_sunrise else "",
            "is_moon_up": is_moon_up,
            "moon_progress": moon_progress,
            "moonrise_hhmm": moon_pass_start.strftime("%H:%M") if moon_pass_start else "",
            "moonset_hhmm": moon_pass_end.strftime("%H:%M") if moon_pass_end else "",
            "next_moonrise_hhmm": next_moonrise.strftime("%H:%M") if next_moonrise else "",
            "moon_emoji": moon_emoji,
            "moon_name": moon_name
        }
    except Exception as e:
        print(f"Astro calculation failed: {e}")
        return {}


def fetch_weather(loc: dict | None) -> str | None:
    if loc is None:
        return None
    
    now_ts = time.time()
    if WEATHER_CACHE_FILE.exists():
        try:
            with WEATHER_CACHE_FILE.open() as f:
                data = json.load(f)
                if now_ts - data.get("timestamp", 0) < 600:
                    return data.get("forecast")
        except Exception:
            pass
            
    try:
        url = f"https://api.open-meteo.com/v1/forecast?latitude={loc['lat']}&longitude={loc['lon']}&daily=weathercode,temperature_2m_max,temperature_2m_min&current_weather=true&timezone=auto&forecast_days=1&temperature_unit=fahrenheit"
        req = urllib.request.Request(url, headers={'User-Agent': 'AlarmClockApp/1.0'})
        with urllib.request.urlopen(req, timeout=5) as resp:
            data = json.loads(resp.read())
            daily = data.get("daily", {})
            current = data.get("current_weather", {})
            tmax = daily.get("temperature_2m_max", [None])[0]
            tmin = daily.get("temperature_2m_min", [None])[0]
            code = daily.get("weathercode", [0])[0]
            temp = current.get("temperature", tmax)
            
            # WMO weather codes
            if code == 0: desc = "Clear"
            elif code in (1, 2, 3): desc = "Partly Cloudy"
            elif code in (45, 48): desc = "Fog"
            elif code in (51, 53, 55, 56, 57): desc = "Drizzle"
            elif code in (61, 63, 65, 66, 67): desc = "Rain"
            elif code in (71, 73, 75, 77, 85, 86): desc = "Snow"
            elif code in (80, 81, 82): desc = "Showers"
            elif code in (95, 96, 99): desc = "Thunderstorm"
            else: desc = "Variable"
            
            forecast = {
                "desc": desc,
                "tmax": round(tmax) if tmax is not None else None,
                "tmin": round(tmin) if tmin is not None else None,
                "temp": round(temp) if temp is not None else None
            }
                
            tmp = WEATHER_CACHE_FILE.with_suffix(".tmp")
            with tmp.open("w") as f:
                json.dump({"timestamp": now_ts, "forecast": forecast}, f)
            tmp.replace(WEATHER_CACHE_FILE)
            return forecast
    except Exception as e:
        print(f"Weather fetch failed: {e}")
        return None


_location: dict | None = None


def generate_tone_wav(dest_wav, frequency=TONE_FREQ, duration=TONE_DURATION, sample_rate=TONE_SAMPLE_RATE):
    n_samples = int(sample_rate * duration)
    samples = array.array("h", [
        int(32767 * math.sin(2 * math.pi * frequency * i / sample_rate))
        for i in range(n_samples)
    ])
    with wave.open(str(dest_wav), "w") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())


def play_loop_until_stopped(wav_path):
    global _active_proc
    ext = Path(wav_path).suffix.lower()
    if ext == ".mp3":
        cmd = ["mpg123", "-q", str(wav_path)]
    else:
        cmd = ["aplay", "-q", str(wav_path)]
    while _alarm_active.is_set():
        with _active_proc_lock:
            _active_proc = subprocess.Popen(
                cmd,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        proc = _active_proc
        proc.wait()
        with _active_proc_lock:
            _active_proc = None


def stop_active_audio():
    with _active_proc_lock:
        if _active_proc is not None and _active_proc.poll() is None:
            _active_proc.terminate()


def _get_alsa_volume():
    try:
        out = subprocess.check_output(
            ["amixer", "get", ALSA_MIXER], stderr=subprocess.DEVNULL, timeout=2, text=True
        )
        m = re.search(r'\[(\d+)%\]', out)
        return int(m.group(1)) if m else None
    except Exception:
        return None


def _set_alsa_volume(pct: int):
    try:
        subprocess.run(
            ["amixer", "sset", ALSA_MIXER, f"{max(0, min(100, pct))}%", "unmute"],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=2,
        )
    except Exception:
        pass


def _volume_ramp_loop(start_pct: int, end_pct: int, duration_sec: int):
    steps = max(10, duration_sec // 10)
    interval = duration_sec / steps
    _set_alsa_volume(start_pct)
    for i in range(1, steps + 1):
        for _ in range(int(interval * 10)):
            if not _alarm_active.is_set():
                return
            time.sleep(0.1)
        pct = start_pct + (end_pct - start_pct) * i // steps
        _set_alsa_volume(pct)


def trigger_alarm(alarm):
    if _alarm_active.is_set():
        return
    wav_path = AUDIO_DIR / alarm["audio_file"]
    if not wav_path.exists():
        print(f"Audio file missing for alarm {alarm['id']}: {wav_path}")
        return

    _alarm_active.set()
    with _led_lock:
        if _board is not None:
            _board.led.state = Led.BLINK
    print(f"ALARM: {alarm.get('label') or alarm['id']}")
    vol = max(0, min(100, int(alarm.get("volume", 80))))
    fade_in = max(0, int(alarm.get("fade_in_seconds", 0)))
    if fade_in > 0:
        global _original_volume
        _original_volume = _get_alsa_volume()
        threading.Thread(
            target=_volume_ramp_loop, args=(FADE_START_PCT, vol, fade_in), daemon=True
        ).start()
    else:
        _set_alsa_volume(vol)
    threading.Thread(
        target=play_loop_until_stopped, args=(wav_path,), daemon=True
    ).start()


def silence_alarm():
    if not _alarm_active.is_set():
        return
    _alarm_active.clear()
    stop_active_audio()
    global _original_volume
    if _original_volume is not None:
        _set_alsa_volume(_original_volume)
        _original_volume = None
    with _led_lock:
        if _board is not None:
            _board.led.state = Led.ON
    print("Alarm silenced.")


def run_light_schedule(sched):
    try:
        result = lights.set_state(sched["light_id"], sched["action"] == "on")
    except KeyError:
        result = "unknown light"
    print(f"Light schedule {sched['id']} ({sched['time']} {sched['light_id']} {sched['action']}): {result}")


def scheduler_loop():
    while True:
        try:
            now = datetime.now()
            day_idx = now.weekday()
            hhmm = now.strftime("%H:%M")
            minute_key = now.strftime("%Y-%m-%dT%H:%M")

            with _state_lock:
                snapshot = list(_alarms)

            for alarm in snapshot:
                if not alarm.get("enabled", True):
                    continue
                if alarm["time"] != hhmm:
                    continue
                days = alarm.get("days") or list(range(7))
                if day_idx not in days:
                    continue
                if _last_fired.get(alarm["id"]) == minute_key:
                    continue
                _last_fired[alarm["id"]] = minute_key
                trigger_alarm(alarm)

            with _state_lock:
                schedules = list(_schedules)

            for sched in schedules:
                if not sched.get("enabled", True) or sched["time"] != hhmm or day_idx not in sched["days"]:
                    continue
                key = "schedule-" + sched["id"]
                if _last_fired.get(key) == minute_key:
                    continue
                _last_fired[key] = minute_key
                threading.Thread(target=run_light_schedule, args=(sched,), daemon=True).start()
        except Exception as e:
            print(f"Scheduler error: {e}")
        time.sleep(1)


def button_loop():
    while True:
        try:
            _board.button.wait_for_press()
            if _alarm_active.is_set():
                silence_alarm()
            else:
                print("Button pressed (no alarm active).")
            time.sleep(0.3)
        except Exception as e:
            print(f"Button error: {e}")
            time.sleep(1)


def _is_mobile():
    ua = request.headers.get("User-Agent", "")
    return any(token in ua for token in ("Mobi", "Android", "iPhone", "iPad"))


def _library_audio_files():
    names = sorted(
        p.name for p in AUDIO_DIR.iterdir()
        if p.is_file() and not _TONE_RE.match(p.name) and p.suffix.lower() in (".wav", ".mp3")
    )
    files = [
        {"name": n, "stem": Path(n).stem, "ext": Path(n).suffix,
         "favorite": bool(_audio_meta.get(n, {}).get("favorite"))}
        for n in names
    ]
    files.sort(key=lambda f: (not f["favorite"], f["name"].lower()))
    return files


def _validate_audio_bytes(data: bytes, ext: str) -> bool:
    if ext == ".wav":
        return data[:4] == b"RIFF" and data[8:12] == b"WAVE"
    if ext == ".mp3":
        # ID3 tag header OR MPEG sync frame
        return data[:3] == b"ID3" or (len(data) >= 2 and data[0] == 0xFF and data[1] in (0xFB, 0xFA, 0xF3, 0xF2))
    return False


def _audio_choice(name: str) -> str | None:
    safe = secure_filename(name)
    return safe if safe and (AUDIO_DIR / safe).is_file() else None


def _parse_days(values) -> list[int]:
    days = sorted({int(d) for d in values if d.isdigit() and int(d) < 7})
    return days or list(range(7))


def _hhmm_minutes(hhmm: str) -> int:
    h, m = hhmm.split(":")
    return int(h) * 60 + int(m)


def _time_of_day(now: datetime, sunrise_hhmm: str | None, sunset_hhmm: str | None) -> str:
    if not (sunrise_hhmm and sunset_hhmm):
        h = now.hour
        return "dawn" if 5 <= h < 8 else "day" if 8 <= h < 17 else "dusk" if 17 <= h < 20 else "night"
    minute = now.hour * 60 + now.minute
    sunrise, sunset = _hhmm_minutes(sunrise_hhmm), _hhmm_minutes(sunset_hhmm)
    if sunrise - 30 <= minute < sunrise + 60:
        return "dawn"
    if sunrise + 60 <= minute < sunset - 60:
        return "day"
    if sunset - 60 <= minute < sunset + 30:
        return "dusk"
    return "night"


def _same_origin() -> bool:
    # No Origin or Referer means the request didn't come from a web page.
    source = request.headers.get("Origin") or request.headers.get("Referer")
    return source is None or urlparse(source).netloc == request.host


@app.before_request
def _guard():
    if request.method not in ("GET", "HEAD", "OPTIONS") and not _same_origin():
        return "Cross-site request blocked", 403
    if ALARM_PASSWORD and not session.get("authed") and request.endpoint != "login":
        if request.method == "GET":
            return redirect(url_for("login"))
        return "Login required", 401


@app.route("/login", methods=["GET", "POST"])
def login():
    if not ALARM_PASSWORD:
        return redirect(url_for("index"))
    error = None
    if request.method == "POST":
        if hmac.compare_digest(request.form.get("password", "").encode(), ALARM_PASSWORD.encode()):
            session.permanent = True
            session["authed"] = True
            return redirect(url_for("index"))
        time.sleep(1)
        error = "Wrong password"
    return render_template("login.html", error=error)


@app.route("/")
def index():
    view = request.args.get("view", "")
    use_mobile = (view == "mobile") or (view != "desktop" and _is_mobile())

    with _state_lock:
        alarms = sorted(_alarms, key=lambda a: a["time"])

    now = datetime.now()
    h = now.hour
    astro = compute_astro_data(_location)
    tod = _time_of_day(now, astro.get("sunrise_hhmm"), astro.get("sunset_hhmm"))
    weather_forecast = fetch_weather(_location)
    
    sun_x, sun_y = 20, 23
    if astro.get("is_sun_up"):
        angle = math.pi * (1 - astro["sun_progress"])
        sun_x = 50 + 45 * math.cos(angle)
        sun_y = 50 - 45 * math.sin(angle)
        
    moon_x, moon_y = 20, 23
    if astro.get("is_moon_up"):
        angle = math.pi * (1 - astro["moon_progress"])
        moon_x = 50 + 45 * math.cos(angle)
        moon_y = 50 - 45 * math.sin(angle)

    ctx = dict(
        alarms=alarms,
        active=_alarm_active.is_set(),
        audio_files=_library_audio_files(),
        current_hour=h,
        current_minute=now.minute,
        weekday_name=now.strftime("%A"),
        date_str=now.strftime("%b %-d"),
        tod=tod,
        today_weekday=now.weekday(),
        current_hhmm=now.strftime("%H:%M"),
        weather_forecast=weather_forecast,
        sun_x=sun_x,
        sun_y=sun_y,
        moon_x=moon_x,
        moon_y=moon_y,
        light_names=lights.names(),
        **astro
    )

    if use_mobile:
        return render_template("mobile.html", **ctx)
    return render_template("desktop.html", **ctx, audio_meta=_audio_meta)


@app.route("/audio/<filename>")
def serve_audio(filename):
    safe = secure_filename(filename)
    return send_from_directory(AUDIO_DIR, safe)


@app.route("/audio/upload", methods=["POST"])
def upload_audio():
    f = request.files.get("audio")
    if not f or not f.filename:
        return "No file provided", 400

    ext = Path(f.filename).suffix.lower()
    if ext not in (".wav", ".mp3"):
        return "Only .wav and .mp3 files are accepted", 400

    raw = f.read()
    if not _validate_audio_bytes(raw, ext):
        return f"File does not look like a valid {ext[1:].upper()}", 400

    safe_name = secure_filename(f.filename).lower()
    dest = AUDIO_DIR / safe_name
    if dest.exists() or _TONE_RE.match(safe_name):
        return f'A file named "{safe_name}" already exists', 409
    dest.write_bytes(raw)
    return redirect(url_for("index"))


@app.route("/audio/<filename>/rename", methods=["POST"])
def rename_audio(filename):
    new_stem = request.form.get("new_name", "").strip()
    if not new_stem:
        return jsonify({"error": "Name cannot be empty"}), 400
    src = AUDIO_DIR / secure_filename(filename)
    if not src.exists() or _TONE_RE.match(src.name):
        return jsonify({"error": "File not found"}), 404
    new_name = secure_filename(new_stem + src.suffix).lower()
    dst = AUDIO_DIR / new_name
    if dst.exists() and dst != src:
        return jsonify({"error": f'A file named "{new_name}" already exists'}), 409
    src.rename(dst)
    with _state_lock:
        for a in _alarms:
            if a["audio_file"] == filename:
                a["audio_file"] = new_name
        save_alarms()
    if filename in _audio_meta:
        _audio_meta[new_name] = _audio_meta.pop(filename)
        save_audio_meta()
    return jsonify({"ok": True})


@app.route("/audio/<filename>/favorite", methods=["POST"])
def favorite_audio(filename):
    target = AUDIO_DIR / secure_filename(filename)
    if not target.exists():
        return "File not found", 404
    meta = _audio_meta.setdefault(filename, {})
    meta["favorite"] = not meta.get("favorite", False)
    save_audio_meta()
    return redirect(url_for("index"))


@app.route("/audio/<filename>/delete", methods=["POST"])
def delete_audio(filename):
    with _state_lock:
        in_use = any(a["audio_file"] == filename for a in _alarms)
    if in_use:
        return "File is referenced by an alarm — remove or reassign the alarm first", 409
    target = AUDIO_DIR / secure_filename(filename)
    if target.exists() and not _TONE_RE.match(target.name):
        target.unlink()
    return redirect(url_for("index"))


@app.route("/alarms", methods=["POST"])
def create_alarm():
    label = request.form.get("label", "").strip()
    time_str = request.form.get("time", "").strip()
    days = request.form.getlist("days")
    audio_file_choice = request.form.get("audio_file", "").strip()
    try:
        fade_in_seconds = max(0, int(request.form.get("fade_in_seconds", 0)))
    except ValueError:
        fade_in_seconds = 0
    try:
        volume = max(0, min(100, int(request.form.get("volume", 80))))
    except ValueError:
        volume = 80
    days_int = _parse_days(days)

    if not time_str:
        return "time is required", 400
    try:
        datetime.strptime(time_str, "%H:%M")
    except ValueError:
        return "time must be HH:MM", 400

    alarm_id = uuid.uuid4().hex[:8]

    audio_filename = _audio_choice(audio_file_choice)
    if not audio_filename:
        wav_path = AUDIO_DIR / f"{alarm_id}.wav"
        generate_tone_wav(wav_path)
        audio_filename = wav_path.name

    alarm = {
        "id": alarm_id,
        "label": label,
        "time": time_str,
        "days": days_int,
        "audio_file": audio_filename,
        "enabled": True,
        "fade_in_seconds": fade_in_seconds,
        "volume": volume,
    }
    with _state_lock:
        _alarms.append(alarm)
        save_alarms()
    return redirect(url_for("index"))


@app.route("/alarms/<alarm_id>/delete", methods=["POST"])
def delete_alarm(alarm_id):
    with _state_lock:
        keep = []
        for a in _alarms:
            if a["id"] == alarm_id:
                if _TONE_RE.match(a["audio_file"]):
                    wav = AUDIO_DIR / a["audio_file"]
                    if wav.exists():
                        wav.unlink()
            else:
                keep.append(a)
        _alarms[:] = keep
        save_alarms()
    return redirect(url_for("index"))


@app.route("/alarms/<alarm_id>/edit", methods=["POST"])
def edit_alarm(alarm_id):
    label = request.form.get("label", "").strip()
    time_str = request.form.get("time", "").strip()
    days = request.form.getlist("days")
    audio_file_choice = request.form.get("audio_file", "").strip()
    try:
        fade_in_seconds = max(0, int(request.form.get("fade_in_seconds", 0)))
    except ValueError:
        fade_in_seconds = 0
    try:
        volume = max(0, min(100, int(request.form.get("volume", 80))))
    except ValueError:
        volume = 80
    enabled = request.form.get("enabled") == "1"
    days_int = _parse_days(days)

    if not time_str:
        return "time is required", 400
    try:
        datetime.strptime(time_str, "%H:%M")
    except ValueError:
        return "time must be HH:MM", 400

    with _state_lock:
        for a in _alarms:
            if a["id"] == alarm_id:
                a["label"] = label
                a["time"] = time_str
                a["days"] = days_int
                a["fade_in_seconds"] = fade_in_seconds
                a["volume"] = volume
                a["enabled"] = enabled
                if choice := _audio_choice(audio_file_choice):
                    a["audio_file"] = choice
                elif not audio_file_choice and not _TONE_RE.match(a["audio_file"]):
                    wav_path = AUDIO_DIR / f"{a['id']}.wav"
                    if not wav_path.exists():
                        generate_tone_wav(wav_path)
                    a["audio_file"] = wav_path.name
                break
        save_alarms()
    return redirect(url_for("index"))


@app.route("/alarms/<alarm_id>/toggle", methods=["POST"])
def toggle_alarm(alarm_id):
    with _state_lock:
        for a in _alarms:
            if a["id"] == alarm_id:
                a["enabled"] = not a.get("enabled", True)
                break
        save_alarms()
    return redirect(url_for("index"))


@app.route("/status")
def status():
    return jsonify({"alarm_active": _alarm_active.is_set()})


@app.route("/lights")
def lights_list():
    return jsonify(lights.all_states())


@app.route("/lights/<light_id>/toggle", methods=["POST"])
def lights_toggle(light_id):
    try:
        return jsonify(lights.toggle(light_id))
    except KeyError:
        return jsonify({"error": "Unknown light"}), 404


def _schedules_response():
    with _state_lock:
        schedules = sorted(_schedules, key=lambda s: s["time"])
    return jsonify({"lights": lights.names(), "schedules": schedules})


def _schedule_from_form() -> dict:
    light_id = request.form.get("light_id", "")
    action = request.form.get("action", "")
    time_str = request.form.get("time", "").strip()
    if light_id not in lights.names():
        raise ValueError("Unknown light")
    if action not in ("on", "off"):
        raise ValueError("Action must be on or off")
    try:
        datetime.strptime(time_str, "%H:%M")
    except ValueError:
        raise ValueError("Time must be HH:MM")
    return {"light_id": light_id, "action": action, "time": time_str,
            "days": _parse_days(request.form.getlist("days"))}


@app.route("/schedules")
def schedules_list():
    return _schedules_response()


@app.route("/schedules", methods=["POST"])
def create_schedule():
    try:
        sched = _schedule_from_form()
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    sched.update(id=uuid.uuid4().hex[:8], enabled=True)
    with _state_lock:
        _schedules.append(sched)
        save_schedules()
    return _schedules_response()


@app.route("/schedules/<sched_id>/edit", methods=["POST"])
def edit_schedule(sched_id):
    try:
        fields = _schedule_from_form()
    except ValueError as e:
        return jsonify({"error": str(e)}), 400
    with _state_lock:
        for s in _schedules:
            if s["id"] == sched_id:
                s.update(fields)
        save_schedules()
    return _schedules_response()


@app.route("/schedules/<sched_id>/toggle", methods=["POST"])
def toggle_schedule(sched_id):
    with _state_lock:
        for s in _schedules:
            if s["id"] == sched_id:
                s["enabled"] = not s.get("enabled", True)
        save_schedules()
    return _schedules_response()


@app.route("/schedules/<sched_id>/delete", methods=["POST"])
def delete_schedule(sched_id):
    with _state_lock:
        _schedules[:] = [s for s in _schedules if s["id"] != sched_id]
        save_schedules()
    return _schedules_response()


def get_local_ip():
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect(("8.8.8.8", 80))
        return s.getsockname()[0]
    finally:
        s.close()


def main():
    global _board, _location
    load_alarms()
    load_audio_meta()
    lights.load()
    load_schedules()
    _location = fetch_location()
    if not ALARM_PASSWORD:
        print("WARNING: ALARM_PASSWORD is not set, so anyone on your network can use the web UI.")
    with Board() as board:
        _board = board
        board.led.state = Led.ON

        threading.Thread(target=scheduler_loop, daemon=True).start()
        threading.Thread(target=button_loop, daemon=True).start()

        try:
            ip = get_local_ip()
            print(f"Web UI: http://{ip}:{ALARM_PORT}")
        except Exception:
            pass

        app.run(host="0.0.0.0", port=ALARM_PORT, debug=False, use_reloader=False, threaded=True)


if __name__ == "__main__":
    main()
