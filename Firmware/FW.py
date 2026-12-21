import hashlib, hmac, json, os, queue, random, secrets, shutil, signal, subprocess, sys
import threading, time, traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy as np
from PIL import Image, ImageDraw

FB_DEV = os.environ.get("FB_DEV", "/dev/fb0")
HERE = os.path.dirname(os.path.abspath(__file__))
SHEET, CAL_FILE, SETTINGS_FILE, TOKEN_FILE = (
    os.path.join(HERE, n) for n in
    ("sprites.png", "touch_cal.json", "settings.json", "token.txt"))
PORT = int(os.environ.get("RETROPET_PORT", "8765"))
BACKLIGHT_PIN = 22
POWER_LED = "/sys/class/leds/PWR/brightness"
POKE_WINDOW = 3 #seconds
SCRIPT = os.path.abspath(__file__)
with open(SCRIPT, "rb") as _f:
    VERSION = hashlib.sha256(_f.read()).hexdigest()[:8]
MOODS = ["neutral", "happy", "wink", "smug", "sad", "angry", "surprised", "sleepy", "love"]

# PC app settings
DEFAULTS = {
    "night_enabled": True, "bedtime": 22, "wake_time": 7,
    "night_brightness": 0.3, "night_timeout": 60,
    "brightness": 1.0, "corner_clock": True, "clock_24h": True,
    "change_min": 6, "change_max": 14,
    "idle_moods": ["neutral", "happy", "wink", "smug", "surprised"],
    "pokes": 5,# angry mode
    "stats_every": 0, "stats_for": 10,#PC stat show thing
}
LIMITS = {
    "bedtime": (0, 23), "wake_time": (0, 23), "night_brightness": (0, 1),
    "night_timeout": (5, 3600), "brightness": (0.1, 1), "change_min": (2, 600),
    "change_max": (2, 600),
    "pokes": (2, 20), "stats_every": (0, 240), "stats_for": (3, 60),
}


def clean_settings(data):
    """Check settings from the PC and return them cleaned up, or raise ValueError."""
    if not isinstance(data, dict):
        raise ValueError("settings must be an object")
    out = {}
    for key, value in data.items():
        if key not in DEFAULTS:
            raise ValueError(f"unknown setting: {key}")
        default = DEFAULTS[key]
        if isinstance(default, bool):
            if not isinstance(value, bool):
                raise ValueError(f"{key} must be true or false")
        elif key == "idle_moods":
            if not isinstance(value, list) or not value or any(m not in MOODS for m in value):
                raise ValueError("idle_moods must be a list with at least one face")
            value = [m for m in MOODS if m in value]
        else:
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise ValueError(f"{key} must be a number")
            lo, hi = LIMITS[key]
            if not lo <= value <= hi:
                raise ValueError(f"{key} must be between {lo} and {hi}")
            value = type(default)(value)
        out[key] = value
    return out


def write_json(path, obj, what):
    try:
        with open(path + ".tmp", "w") as f:
            json.dump(obj, f, indent=1)
        os.replace(path + ".tmp", path)
    except OSError as e:
        print(f"Could not save {what}:", e)
        
def load_settings():
    cfg = dict(DEFAULTS)
    try:
        with open(SETTINGS_FILE) as f:
            for key, value in json.load(f).items():
                try:
                    cfg.update(clean_settings({key: value}))
                except ValueError:
                    pass
    except (OSError, ValueError, AttributeError):
        pass
    return cfg

def load_token():
    try:
        with open(TOKEN_FILE) as f:
            if token := f.read().strip():
                return token
    except OSError:
        pass
    token = secrets.token_hex(6)
    try:
        fd = os.open(TOKEN_FILE, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(token + "\n")
    except OSError as e:
        print("Could not save token:", e)
    return token

def clean_stats(data):
    """Check PC stats from the PC app and return them cleaned up."""
    tops = dict(cpu=100, ram=100, gpu=100, disk=100, cpu_temp=150, gpu_temp=150,
                down=1e12, up=1e12)
    out = {k: None if data.get(k) is None else max(0.0, min(float(top), float(data[k])))
           for k, top in tops.items()}
    out["name"] = str(data.get("name", ""))[:16]
    return out

class Link:
    """Everything shared between the screen loop and the network thread."""

    def __init__(self):
        self.cfg, self.token = load_settings(), load_token()
        self.commands = queue.Queue()
        self.stats, self.stats_time, self.stats_version = None, 0.0, 0
        self.info = {}
        self.restart = False

def number(lo, hi, cast):
    return lambda v: cast(v) if isinstance(v, (int, float)) and lo <= v <= hi else None


COMMANDS = {
    "mood": lambda v: v if v in MOODS else None,
    "screen": lambda v: v if v in ("on", "off") else None,
    "clock": number(1, 120, float),
    "stats": number(1, 120, float),
}

def install_update(code):
    """Check a new version of this script, back up the old one and swap it in."""
    if not isinstance(code, str) or "def start_server(" not in code:
        raise ValueError("that file is not the pet program")
    new = SCRIPT + ".new"
    try:
        with open(new, "wb") as f:
            f.write(code.encode())
        # Load it without running main(), to catch syntax errors and missing modules.
        check = "import runpy, sys; runpy.run_path(sys.argv[1], run_name='check')"
        result = subprocess.run([sys.executable, "-c", check, new],
                                capture_output=True, text=True, timeout=45)
        if result.returncode:
            raise ValueError("update rejected: " + result.stderr.strip().splitlines()[-1])
        shutil.copy2(SCRIPT, SCRIPT + ".bak")
        shutil.copymode(SCRIPT, new)
        os.replace(new, SCRIPT)
    except (OSError, subprocess.SubprocessError) as e:
        raise ValueError(f"update failed: {e}")


def restart():
    args = [a for a in sys.argv[1:] if a != "--calibrate"]
    os.execv(sys.executable, [sys.executable, SCRIPT, *args])


def start_server(link):
    class Handler(BaseHTTPRequestHandler):
        timeout = 5

        def log_message(self, *args):
            pass

        def send(self, code, obj):
            body = json.dumps(obj).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def allowed(self):
            if hmac.compare_digest(self.headers.get("X-Token", ""), link.token):
                return True
            self.send(401, {"error": "wrong token"})
            return False

        def do_GET(self):
            if not self.allowed():
                return
            if self.path == "/api/state":
                self.send(200, {"settings": link.cfg, "moods": MOODS, "version": VERSION, **link.info})
            else:
                self.send(404, {"error": "not found"})

        def do_POST(self):
            if not self.allowed():
                return
            try:
                length = int(self.headers.get("Content-Length") or 0)
                if length > (200_000 if self.path == "/api/update" else 8192):
                    raise ValueError("body too large")
                data = json.loads(self.rfile.read(length) or b"{}")
                if not isinstance(data, dict):
                    raise ValueError("body must be an object")
                if self.path == "/api/settings":
                    link.cfg.update(clean_settings(data))
                    write_json(SETTINGS_FILE, link.cfg, "settings")
                    self.send(200, {"settings": link.cfg})
                elif self.path == "/api/stats":
                    link.stats, link.stats_time = clean_stats(data), time.monotonic()
                    link.stats_version += 1
                    self.send(200, {"ok": True})
                elif self.path == "/api/command":
                    check = COMMANDS.get(data.get("cmd"))
                    value = check(data.get("value")) if check else None
                    if value is None:
                        raise ValueError("bad command")
                    link.commands.put((data["cmd"], value))
                    self.send(200, {"ok": True})
                elif self.path == "/api/update":
                    install_update(data.get("code"))
                    self.send(200, {"ok": True})
                    link.restart = True
                else:
                    self.send(404, {"error": "not found"})
            except (ValueError, TypeError, KeyError) as e:
                self.send(400, {"error": str(e)})

    try:
        server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    except OSError as e:
        print(f"Control server not started on port {PORT}:", e)
        return None
    server.daemon_threads = True
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print(f"Control server on port {PORT}, token: {link.token}")
    return server


def fb_attr(name):
    with open(f"/sys/class/graphics/{os.path.basename(FB_DEV)}/{name}") as f:
        return f.read().strip()


def to_rgb565(img):
    r, g, b = np.moveaxis(np.asarray(img.convert("RGB"), dtype=np.uint16), 2, 0)
    return ((r >> 3) << 11 | (g >> 2) << 5 | b >> 3).tobytes()


def scaled(img, size):
    return to_rgb565(img.resize(size, Image.NEAREST))


def pen(img):
    d = ImageDraw.Draw(img)
    d.fontmode = "1"    # no anti-aliasing, so scaled-up text stays sharp
    return d


def center_text(d, width, y, text, fill="white"):
    d.text(((width - d.textlength(text)) / 2, y), text, fill=fill)


def load_faces(size):
    """Cut sprites.png into {mood: [frames]}, ready to write to the screen."""
    sheet = Image.open(SHEET).convert("RGBA")
    faces = {}
    for row, mood in enumerate(MOODS[:sheet.height // 60]):
        cells = (sheet.crop((x, row * 60, x + 80, row * 60 + 60))
                 for x in range(0, sheet.width // 80 * 80, 80))
        frames = [scaled(Image.alpha_composite(Image.new("RGBA", c.size, "black"), c), size)
                  for c in cells if c.getchannel("A").getbbox()]
        if frames:
            faces[mood] = frames
    return faces


class Touch:
    def __init__(self):
        self.dev = self.start = None
        self.x = self.y = 0
        self.samples, self.points = [], []
        try:
            import evdev
            for path in evdev.list_devices():
                dev = evdev.InputDevice(path)
                if any(k in dev.name.lower() for k in ("ads7846", "xpt2046", "touch")):
                    dev.grab()
                    self.dev, self.ec = dev, evdev.ecodes
                    break
        except (ImportError, OSError) as e:
            print("Touch unavailable:", e)

    def poll(self):
        """When a touch ends, return (seconds_held, raw_x, raw_y, sample_count)."""
        while self.dev and (ev := self.dev.read_one()):
            if ev.type == self.ec.EV_ABS and ev.code == self.ec.ABS_X:
                self.x = ev.value
            elif ev.type == self.ec.EV_ABS and ev.code == self.ec.ABS_Y:
                self.y = ev.value
            elif ev.type == self.ec.EV_SYN and self.start:
                self.samples.append((self.x, self.y))
            elif ev.type == self.ec.EV_KEY and ev.code == self.ec.BTN_TOUCH:
                if ev.value:
                    self.start, self.samples = time.monotonic(), []
                elif self.start:
                    held, self.start = time.monotonic() - self.start, None
                    self.points = self.samples or [(self.x, self.y)]
                    x, y = (sorted(v)[len(v) // 2] for v in zip(*self.points))   # median
                    return held, x, y, len(self.samples)
        return None


def calibrate(touch, size, show):
    """Tap three crosshairs (top-left, top-right, bottom-left) and save the result."""
    W, H = size
    m = 20
    while True:
        raw = []
        for i, (x, y) in enumerate([(m, m), (W - m, m), (m, H - m)]):
            img = Image.new("RGB", size, "black")
            d = pen(img)
            center_text(d, W, H // 2 - 5, f"Tap the cross ({i + 1}/3)")
            d.line((x - 12, y, x + 12, y), fill="magenta", width=2)
            d.line((x, y - 12, x, y + 12), fill="magenta", width=2)
            show(to_rgb565(img))
            while touch.poll():   # throw away leftover taps
                pass
            tap = None
            while not tap or tap[3] < 1:
                tap = touch.poll()
                time.sleep(0.03)
            raw.append(tap[1:3])
        tl, tr, bl = raw
        ax = 0 if abs(tr[0] - tl[0]) >= abs(tr[1] - tl[1]) else 1
        ay = 1 if abs(bl[1] - tl[1]) >= abs(bl[0] - tl[0]) else 0
        if ax != ay:
            break
        print("Calibration failed, try again.")
    cal = {"xaxis": "xy"[ax], "yaxis": "xy"[ay],
           "xr": [tl[ax], tr[ax]], "yr": [tl[ay], bl[ay]],
           "px": [m, W - m], "py": [m, H - m]}
    write_json(CAL_FILE, cal, "calibration")
    return cal


def to_screen(cal, axis, raw_x, raw_y):
    """Convert a raw touch reading to a screen x (axis "x") or y (axis "y")."""
    raw = raw_x if cal[axis + "axis"] == "x" else raw_y
    (r0, r1), (p0, p1) = cal[axis + "r"], cal["p" + axis]
    return p0 + (raw - r0) * (p1 - p0) / ((r1 - r0) or 1)


def is_swipe(cal, points, size):
    if len(points) < 5:
        return False
    for axis, length in zip("xy", size):   # first and last readings are often noisy
        values = [to_screen(cal, axis, x, y) for x, y in points[1:-1]]
        if max(values) - min(values) > length * 0.3:
            return True
    return False


def is_night(cfg):
    if not cfg["night_enabled"]:
        return False
    hour = time.localtime().tm_hour
    bed, wake = cfg["bedtime"], cfg["wake_time"]
    return (hour >= bed or hour < wake) if bed > wake else bed <= hour < wake


def fmt_time(cfg):
    t = time.localtime()
    if cfg["clock_24h"]:
        return f"{t.tm_hour:02d}:{t.tm_min:02d}"
    return f"{t.tm_hour % 12 or 12}:{t.tm_min:02d}{'am' if t.tm_hour < 12 else 'pm'}"


def clock_face(size, cfg):
    img = Image.new("RGB", (80, 60), "black")
    d = pen(img)
    center_text(d, 80, 18, time.strftime("%a %d %b"))
    center_text(d, 80, 32, fmt_time(cfg))
    return scaled(img, size)


def add_clock(frame, size, text):
    """Draw the time at the top middle of a ready-made screen frame."""
    W, H = size
    img = Image.new("RGB", (48, 14), "black")
    center_text(pen(img), 48, 1, text)
    screen = np.frombuffer(frame, dtype=np.uint16).reshape(H, W).copy()
    left = (W - 96) // 2
    clock = np.frombuffer(scaled(img, (96, 28)), dtype=np.uint16)
    screen[2:30, left:left + 96] = clock.reshape(28, 96)
    return screen.tobytes()


def add_stats(frame, size, lines):
    """Draw a few PC stats in the bottom right corner of a screen frame."""
    W, H = size
    w, h = 48, 11 * len(lines) + 2
    img = Image.new("RGB", (w, h), "black")
    d = pen(img)
    for i, line in enumerate(lines):
        d.text((w - 2 - d.textlength(line), 1 + 11 * i), line, fill="white")
    screen = np.frombuffer(frame, dtype=np.uint16).reshape(H, W).copy()
    small = np.frombuffer(scaled(img, (w * 2, h * 2)), dtype=np.uint16)
    screen[H - h * 2:, W - w * 2:] = small.reshape(h * 2, w * 2)
    return screen.tobytes()


def human_rate(rate):
    for unit in "BKMG":
        if rate < 1000 or unit == "G":
            return f"{rate:.{0 if unit == 'B' else 1}f}{unit}"
        rate /= 1000


def stats_screen(size, stats, fresh):
    """Draw the PC stats. Drawn small and scaled up for a chunky retro look."""
    w, h = size[0] // 2, size[1] // 2
    img = Image.new("RGB", (w, h), "black")
    d = pen(img)
    if not (fresh and stats):
        center_text(d, w, 38, "PC OFFLINE", fill="red")
        center_text(d, w, 54, "Open RetroPet Control")
        center_text(d, w, 66, "on your PC")
        return scaled(img, size)
    center_text(d, w, 2, f"{stats['name']} STATS".strip() if stats["name"] else "PC STATS")
    y = 16
    for label, key in (("CPU", "cpu"), ("RAM", "ram"), ("GPU", "gpu"), ("DSK", "disk")):
        if (value := stats[key]) is None:
            continue
        color = "lime" if value < 60 else "yellow" if value < 85 else "red"
        d.text((2, y), label, fill="white")
        d.rectangle((30, y + 1, 110, y + 9), outline="white")
        d.rectangle((31, y + 2, 31 + 78 * value / 100, y + 8), fill=color)
        d.text((114, y), f"{value:.0f}%", fill="white")
        y += 14
    temps = [f"{n} {stats[k]:.0f}C" for n, k in (("CPU", "cpu_temp"), ("GPU", "gpu_temp"))
             if stats[k] is not None]
    if temps:
        center_text(d, w, y + 2, "  ".join(temps))
        y += 14
    center_text(d, w, y + 2, f"DL {human_rate(stats['down'])}/s  UL {human_rate(stats['up'])}/s")
    return scaled(img, size)


def set_power_led(lit):
    try:
        with open(POWER_LED, "w") as f:
            f.write("1" if lit else "0")
    except OSError as e:
        print("Could not change the red light:", e)


def startup(faces, show):
    for mood, seconds in [("sleepy", 1.5), ("surprised", 0.8), ("wink", 0.8), ("happy", 1.2)]:
        if mood in faces:
            for i in range(int(seconds * 8)):
                show(faces[mood][i % len(faces[mood])])
                time.sleep(0.125)


def main():
    W, H = map(int, fb_attr("virtual_size").split(","))
    if fb_attr("bits_per_pixel") != "16":
        sys.exit(f"{FB_DEV} is not a 16-bit screen. Set FB_DEV to the TFT.")
    fb = open(FB_DEV, "r+b", buffering=0)

    def show(data):
        fb.seek(0)
        fb.write(data)

    faces = load_faces((W, H))
    moods = list(faces)
    black = bytes(W * H * 2)
    touch, link = Touch(), Link()
    cfg = link.cfg
    server = start_server(link)

    backlight = None
    try:
        from gpiozero import PWMLED
        backlight = PWMLED(BACKLIGHT_PIN)
        backlight.on()
    except Exception as e:
        print("No backlight control:", e)

    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    link.info = {"face": "happy", "night": is_night(cfg),
                 "screen_on": True, "pc_connected": False}

    try:
        startup(faces, show)
        cal = None
        if touch.dev:
            if "--calibrate" not in sys.argv:
                try:
                    with open(CAL_FILE) as f:
                        cal = json.load(f)
                except (OSError, ValueError):
                    pass
            cal = cal or calibrate(touch, (W, H), show)

        start = last_touch = next_stats = time.monotonic()
        face, shown = "happy", None
        next_change = start + 8
        switched_off = False      # turned off by holding the screen
        was_on = True
        led_lit = None
        clock_until = stats_until = 0
        taps = []

        def react(mood, seconds=4):
            nonlocal face, shown, start, next_change
            face, shown, start = mood, None, time.monotonic()
            next_change = start + seconds

        while not link.restart:
            now = time.monotonic()
            night = is_night(cfg)
            tap = touch.poll()
            fresh = link.stats is not None and now - link.stats_time < 8

            while not link.commands.empty():   # commands sent from the PC
                cmd, value = link.commands.get()
                last_touch = now
                if cmd == "screen":
                    switched_off = value == "off"
                    continue
                switched_off = False
                clock_until = stats_until = 0
                if cmd == "mood":
                    react(value, 10)
                elif cmd == "clock":
                    clock_until, shown = now + value, None
                else:
                    stats_until, shown = now + value, None

            if tap:
                held, raw_x, raw_y, _ = tap
                last_touch = now
                showing_clock, showing_stats = now < clock_until, now < stats_until
                clock_until = stats_until = 0
                if switched_off or not was_on:    # first touch only wakes it
                    switched_off = False
                    react("surprised", 2)
                elif is_swipe(cal, touch.points, (W, H)):
                    react("love")
                elif held >= 1:
                    switched_off = True
                else:
                    x, y = (to_screen(cal, a, raw_x, raw_y) for a in "xy")
                    taps = [t for t in taps if now - t < POKE_WINDOW] + [now]
                    if len(taps) >= cfg["pokes"]:
                        taps = []
                        react("angry", 5)
                    elif y < H / 4:               # top: clock, then PC stats, then back
                        if showing_clock:
                            stats_until = now + cfg["stats_for"]
                        elif not showing_stats:
                            clock_until = now + 4
                        shown = None
                    elif y >= H * 3 / 4:          # bottom: happy face
                        react("happy")
                    else:                         # left: previous, right: next, middle: random
                        i = moods.index(face)
                        if x < W / 3:
                            react(moods[(i - 1) % len(moods)])
                        elif x >= W * 2 / 3:
                            react(moods[(i + 1) % len(moods)])
                        else:
                            react(random.choice([m for m in moods if m != face] or moods))

            on = not switched_off and not (night and now - last_touch > cfg["night_timeout"])
            if on != was_on:
                if not on:
                    show(black)
                    clock_until = stats_until = 0
                elif not tap:                     # morning
                    react("happy")
                shown, was_on = None, on
            if backlight:
                backlight.value = (0 if not on else
                                   cfg["night_brightness"] if night else cfg["brightness"])
            if (lit := on and not night) != led_lit:   # red light off while the pet sleeps
                set_power_led(lit)
                led_lit = lit

            if cfg["stats_every"] and now >= next_stats:   # periodic PC stats pop-up
                next_stats = now + cfg["stats_every"] * 60
                if on and not night and fresh and now >= clock_until:
                    stats_until = now + cfg["stats_for"]

            if on:
                if now >= next_change:
                    if night:
                        mood = "sleepy"
                    else:
                        mood = random.choice([m for m in cfg["idle_moods"] if m in faces] or moods)
                    react(mood, random.uniform(cfg["change_min"],
                                               max(cfg["change_min"], cfg["change_max"])))
                if now < stats_until:
                    key = ("stats", link.stats_version, fresh)
                    if key != shown:
                        show(stats_screen((W, H), link.stats, fresh))
                elif now < clock_until:
                    key = ("clock", fmt_time(cfg))
                    if key != shown:
                        show(clock_face((W, H), cfg))
                else:
                    frame = int((now - start) * 4) % len(faces[face])
                    text = fmt_time(cfg) if cfg["corner_clock"] else ""
                    corner = tuple(f"{k.upper()} {link.stats[k]:.0f}%" for k in ("cpu", "ram", "gpu")
                                   if link.stats[k] is not None) if fresh else ()
                    key = (frame, text, corner)
                    if key != shown:
                        data = faces[face][frame]
                        if text:
                            data = add_clock(data, (W, H), text)
                        if corner:
                            data = add_stats(data, (W, H), corner)
                        show(data)
                shown = key

            link.info = {"face": face, "night": night,
                         "screen_on": on, "pc_connected": fresh}
            time.sleep(0.05)
    except KeyboardInterrupt:
        pass
    finally:
        set_power_led(True)
        show(black)
        if backlight:
            backlight.off()
            backlight.close()
        if server:
            server.shutdown()
            server.server_close()
    if link.restart:
        os.environ["RETROPET_UPDATED"] = str(time.time())
        restart()


if __name__ == "__main__":
    try:
        main()
    except Exception:
        # A new version that crashes in its first minute is swapped back for the old one.
        updated = float(os.environ.pop("RETROPET_UPDATED", 0))
        if time.time() - updated > 60 or not os.path.exists(SCRIPT + ".bak"):
            raise
        traceback.print_exc()
        shutil.copy2(SCRIPT + ".bak", SCRIPT)
        restart()
